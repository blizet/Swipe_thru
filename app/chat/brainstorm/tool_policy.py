"""Brainstorm tool policy: enabled families, gates, allowlist, and the planner.

Merged from the former ``tool_config.py`` + ``tool_planner.py`` per cleanup.md
Phase 3. This module owns the whole policy surface:

- Enabled families, and the allowlist derived from the tool registry
- Configuration and credential-presence gates
- Tool-to-family mapping
- The bounded planner prompt, planner call, validation, and call limit

Execution stages stay in their own modules: parsing
(``discussion_query``), deterministic selection (``discussion_router``),
provider dispatch (``provider_adapters``), and runtime execution /
result formatting (``discussion_tools``).
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Callable, Final

from chat.brainstorm.discussion_query import DiscussionTurn, split_opennews_topics
from chat.brainstorm.search_terms import SearchSource, search_keywords
from chat.brainstorm.tool_registry import BRAINSTORM_TOOLS, brainstorm_tool_catalog
from core.config import Settings
from formatting.json import parse_json_object
from core.llm import FAST_REASONING_MAX_COMPLETION_TOKENS, generate_reply

if TYPE_CHECKING:
    from chat.brainstorm.discussion_router import DiscussionTool

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Credential-presence gates
# ---------------------------------------------------------------------------

# Credential *presence* checks only — the values are never read here. The
# tools run through ``clients.vendor_tools``, in this process, so the key must
# be here. Web research is also gated by a non-secret flag.
_SIX551_TOKEN_ENVS: Final[tuple[str, ...]] = (
    "SIX551_TOKEN",
    "OPENNEWS_TOKEN",
    "OPENTWITTER_TOKEN",
    "TWITTER_TOKEN",
)


def six551_token() -> str:
    """Bearer token for 6551 OpenNews and OpenTwitter (same key for both)."""
    for name in _SIX551_TOKEN_ENVS:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def web_research_enabled() -> bool:
    """Brainstorm-only gate for the web-research family.

    This is not an MCP kill switch and does not affect orchestrator
    ``websearch``. Unset or any truthy value enables the family. Explicit
    ``0`` / ``false`` / ``off`` / ``no`` disables Brainstorm web research.
    """
    raw = os.getenv("WEB_RESEARCH_ENABLED", "").strip().lower()
    if not raw:
        return True
    return raw not in {"0", "false", "off", "no"}


# ---------------------------------------------------------------------------
# Enabled families and the tool allowlist
# ---------------------------------------------------------------------------

# Discussion-layer tool ids (router, <live_data> labels, agent prompts).
BRAINSTORM_ENABLED_TOOLS: Final[tuple[str, ...]] = (
    "opennews",
    "opentwitter",
    "web",
    "markets",
    "smart_money",
)

# Every tool Brainstorm may invoke, derived from the registry
# (``tool_registry.BRAINSTORM_TOOLS``) so the two cannot drift.
BRAINSTORM_TOOL_ALLOWLIST: Final[frozenset[str]] = frozenset(
    tool.name for tool in BRAINSTORM_TOOLS
)

# Tool → display family for envelopes / UI.
TOOL_TO_FAMILY: Final[dict[str, str]] = {
    tool.name: tool.family for tool in BRAINSTORM_TOOLS
}


_withheld_tools: ContextVar[frozenset[str]] = ContextVar(
    "brainstorm_withheld_tools", default=frozenset()
)


def withheld_tools() -> frozenset[str]:
    """Registry tools this turn may not use."""
    return _withheld_tools.get()


@contextmanager
def withhold_tools(names: frozenset[str]) -> Iterator[None]:
    """Run a turn without these tools: never selected, planned or dispatched.

    A family with no tool left is not offered at all, so the reply does not
    report it as a source that failed.
    """
    token = _withheld_tools.set(names)
    try:
        yield
    finally:
        _withheld_tools.reset(token)


def brainstorm_tool_enabled(name: str) -> bool:
    if name not in BRAINSTORM_ENABLED_TOOLS:
        return False
    withheld = withheld_tools()
    return not withheld or any(
        tool.family == name and tool.name not in withheld for tool in BRAINSTORM_TOOLS
    )


def opennews_configured() -> bool:
    return bool(six551_token())


def opentwitter_configured() -> bool:
    return bool(six551_token())


def web_configured() -> bool:
    if not web_research_enabled():
        return False
    return bool(os.getenv("EXA_API_KEY", "").strip())


def markets_configured() -> bool:
    return bool(os.getenv("PREDEXON_API_KEY", "").strip())


def smart_money_configured() -> bool:
    return bool(os.getenv("PREDEXON_API_KEY", "").strip())


_CONFIGURED_CHECKS: dict[str, Callable[[], bool]] = {
    "opennews": opennews_configured,
    "opentwitter": opentwitter_configured,
    "web": web_configured,
    "markets": markets_configured,
    "smart_money": smart_money_configured,
    # Registry-only families: same upstream keys as the tools they sit beside.
    "companies": opennews_configured,
    "holdings": opennews_configured,
    "wallets": smart_money_configured,
}


def brainstorm_tool_configured(name: str) -> bool:
    if not brainstorm_tool_enabled(name):
        return False
    check = _CONFIGURED_CHECKS.get(name)
    return check() if check else True


def configured_brainstorm_tools() -> tuple[str, ...]:
    """Every registry tool whose upstream credentials are present."""
    names: list[str] = []
    withheld = withheld_tools()
    for tool in BRAINSTORM_TOOLS:
        if tool.name in withheld:
            continue
        check = _CONFIGURED_CHECKS.get(tool.family)
        if check is None or check():
            names.append(tool.name)
    return tuple(names)


# ---------------------------------------------------------------------------
# Bounded one-shot planner
# ---------------------------------------------------------------------------

MAX_PLANNER_CALLS = 3

_PLANNER_SYSTEM = """\
You pick live-data tools for one Brainstorm turn: a trader's question about
prediction markets and the events that move them.
Output EXACTLY one JSON object, no prose:
{{"calls":[{{"tool":"<name>","arguments":{{...}}}}]}}

- Use any tools from the catalog below, called with their exact parameter
  names.
- At most {max_calls} calls. They all run at once, so no call can use another
  call's result: never plan a call that needs an id you do not already have.
- A search term names the core subject in a few words, never a
  paraphrase of the question; longer terms return less, often nothing.
- Call a tool once. Call it again only for a separate subject the question
  names, never to retry it with a different window, sort, or wording.
- If nothing in the catalog can answer the question, return {{"calls":[]}}.
"""

_QUERY_TERM_RE = re.compile(r"[a-z0-9$#-]+", re.I)
_OPENNEWS_SPLIT_RESULT_BUDGET = 8


def _query_terms(value: str) -> set[str]:
    return {
        term.casefold()
        for term in _QUERY_TERM_RE.findall(value or "")
        if len(term) >= 2
    }


def _query_covers_topic(query: str, topic: str) -> bool:
    terms = _query_terms(topic)
    return bool(terms) and terms.issubset(_query_terms(query))


def _split_result_limit(arguments: dict[str, Any], topic_count: int) -> int:
    try:
        requested = max(1, int(arguments.get("limit") or _OPENNEWS_SPLIT_RESULT_BUDGET))
    except (TypeError, ValueError):
        requested = _OPENNEWS_SPLIT_RESULT_BUDGET
    return min(requested, max(1, _OPENNEWS_SPLIT_RESULT_BUDGET // topic_count))


def _balance_opennews_result_limits(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reserve the eight visible News slots across multiple topic searches."""
    search_indexes = [
        index for index, call in enumerate(calls) if call.get("tool") == "search_news_advanced"
    ]
    if len(search_indexes) < 2:
        return calls

    balanced = list(calls)
    for index in search_indexes:
        call = calls[index]
        arguments = call.get("arguments")
        if not isinstance(arguments, dict):
            continue
        adjusted = dict(arguments)
        adjusted["limit"] = _split_result_limit(adjusted, len(search_indexes))
        balanced[index] = {"tool": call["tool"], "arguments": adjusted}
    return balanced


def _expand_compound_opennews_calls(
    calls: list[dict[str, Any]], task: str
) -> list[dict[str, Any]]:
    """Split a single overly-broad OpenNews search without another LLM pass.

    The planner is told to emit distinct calls itself. This deterministic guard
    handles a common failure mode where it still collapses the same independent
    topics into one AND-like provider query.
    """
    search_indexes = [
        index
        for index, call in enumerate(calls)
        if call.get("tool") == "search_news_advanced"
        and isinstance(call.get("arguments"), dict)
        and str(call["arguments"].get("query") or "").strip()
    ]
    if len(search_indexes) != 1:
        return _balance_opennews_result_limits(calls)

    index = search_indexes[0]
    arguments = calls[index]["arguments"]
    query = str(arguments.get("query") or "").strip()
    available_calls = MAX_PLANNER_CALLS - len(calls) + 1
    topics = split_opennews_topics(task, max_topics=available_calls)
    if len(topics) < 2 or not all(_query_covers_topic(query, topic) for topic in topics):
        return _balance_opennews_result_limits(calls)

    limit = _split_result_limit(arguments, len(topics))
    replacements: list[dict[str, Any]] = []
    for topic in topics:
        split_arguments = dict(arguments)
        split_arguments["query"] = topic
        split_arguments["limit"] = limit
        # A coin filter from a combined query can suppress the non-coin topic.
        split_arguments.pop("coins", None)
        replacements.append({"tool": "search_news_advanced", "arguments": split_arguments})
    return _balance_opennews_result_limits(
        [*calls[:index], *replacements, *calls[index + 1 :]]
    )


def _focus_search_calls(calls: list[dict[str, Any]], task: str) -> list[dict[str, Any]]:
    """Keep planner search arguments tied to the user's named subjects."""
    search_fields: dict[str, tuple[SearchSource, tuple[str, ...]]] = {
        "find_markets": ("markets", ("query",)),
        "search_news_advanced": ("news", ("query",)),
        "get_twitter_user": ("twitter", ("keywords",)),
        "twitter_websearch": ("twitter", ("query", "q", "keywords")),
    }
    focused: list[dict[str, Any]] = []
    for call in calls:
        name = call["tool"]
        arguments = dict(call["arguments"])
        spec = search_fields.get(name)
        if spec and (name != "get_twitter_user" or arguments.get("mode") in {"search", "search_advanced"}):
            source, fields = spec
            task_terms = set(search_keywords(task, source, max_words=32).split())
            max_words = 6 if source == "markets" else 4
            fallback = search_keywords(task, source, max_words=max_words)
            for field in fields:
                value = arguments.get(field)
                if not isinstance(value, str) or not value.strip():
                    continue
                query = search_keywords(value, source, max_words=max_words)
                if not query or not set(query.split()).issubset(task_terms):
                    query = fallback
                if query:
                    arguments[field] = query
        focused.append({"tool": name, "arguments": arguments})
    return focused


# Tools whose one market argument is a condition id.
_CONDITION_ID_TOOLS = frozenset({"get_market_snapshot", "get_smart_money_context"})


def ground_condition_ids(
    calls: list[dict[str, Any]],
    *,
    known: set[str],
    referent: str | None,
) -> list[dict[str, Any]]:
    """Keep only condition ids the user or this conversation showed.

    Any other id is the planner's guess, and a guessed id answers about the
    wrong market or fails. It becomes the market the question refers to, or
    the call is dropped when there is none.
    """
    grounded: list[dict[str, Any]] = []
    for call in calls:
        arguments = call["arguments"]
        if call["tool"] not in _CONDITION_ID_TOOLS:
            grounded.append(call)
            continue
        planned = str(arguments.get("condition_id") or "").strip().lower()
        if planned and planned in known:
            grounded.append({**call, "arguments": {**arguments, "condition_id": planned}})
        elif referent:
            grounded.append({**call, "arguments": {**arguments, "condition_id": referent}})
    return grounded


def plan_brainstorm_calls(
    settings: Settings,
    turn: DiscussionTurn,
    families: list[DiscussionTool],
    *,
    context: str = "",
    search_task: str | None = None,
    known_condition_ids: set[str] | None = None,
    referent_condition_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return up to MAX_PLANNER_CALLS validated tool call dicts.

    ``context`` is what the conversation has covered, for a question that
    refers back to it; ``search_task`` is the question with the subject it
    refers to, which bounds the search terms a call may use.
    """
    if not families or turn.skip_tools or not turn.task.strip():
        return []

    # The router decides that this turn needs live data; which tools answer
    # it is the planner's call, from the whole registry.
    tool_names = configured_brainstorm_tools()
    if not tool_names:
        return []

    catalog = brainstorm_tool_catalog(tool_names)
    system = (
        _PLANNER_SYSTEM.format(max_calls=MAX_PLANNER_CALLS)
        + f"\n\nTool catalog:\n{catalog}"
    )
    user = f"User question:\n{turn.task.strip()}"
    if context.strip():
        user += f"\n\n{context.strip()}"

    try:
        response = generate_reply(
            settings,
            system_prompt=system,
            messages=[{"role": "user", "content": user}],
            max_tokens=400,
            reasoning_max_tokens=FAST_REASONING_MAX_COMPLETION_TOKENS,
            reasoning_effort="minimal",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("brainstorm tool planner failed: %s", exc)
        return []

    parsed = parse_json_object(response) or {}
    raw_calls = parsed.get("calls")
    if not isinstance(raw_calls, list):
        return []

    allowed = set(tool_names) & set(BRAINSTORM_TOOL_ALLOWLIST)
    calls: list[dict[str, Any]] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            continue
        name = str(item.get("tool") or "").strip()
        if name not in allowed:
            continue
        args = item.get("arguments")
        if not isinstance(args, dict):
            args = {}
        calls.append({"tool": name, "arguments": args})
        if len(calls) >= MAX_PLANNER_CALLS:
            break
    return postprocess_planned_calls(
        calls,
        turn,
        search_task=search_task,
        known_condition_ids=known_condition_ids,
        referent_condition_id=referent_condition_id,
    )


def postprocess_planned_calls(
    calls: list[dict[str, Any]],
    turn: DiscussionTurn,
    *,
    search_task: str | None = None,
    known_condition_ids: set[str] | None = None,
    referent_condition_id: str | None = None,
) -> list[dict[str, Any]]:
    """What every planned call goes through, whichever model planned it: split
    a collapsed news search, tie search terms to ``search_task``, and keep only
    condition ids the user or the conversation showed."""
    focused = _focus_search_calls(
        _expand_compound_opennews_calls(calls, turn.task), search_task or turn.task
    )
    return ground_condition_ids(
        focused, known=set(known_condition_ids or ()), referent=referent_condition_id
    )


def display_family_for_tool(tool: str) -> str:
    return TOOL_TO_FAMILY.get(tool, tool)
