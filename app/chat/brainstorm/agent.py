"""
Brainstorm mode: prediction-markets thesis work on
top of the user's mapped mind. Reads the Zep graph context, optionally pulls
live data via unified MCP (OpenNews / OpenTwitter / markets / smart money),
and generates a reply. The graph is read-only in this mode.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterator

from zep_cloud.client import Zep

from core.config import Settings
from chat.brainstorm.working_set import WorkingSet, with_subject
from chat.history_window import brainstorm_window_stats
from core.utc_clock import utc_time_context_block
from core.llm import (
    DISCUSSION_BRIEFING_MAX_TOKENS,
    DISCUSSION_BRIEFING_REASONING_MAX_TOKENS,
    DISCUSSION_MAX_TOKENS,
    DISCUSSION_REASONING_MAX_TOKENS,
    DISCUSSION_WITH_TOOLS_MAX_TOKENS,
    DISCUSSION_WITH_TOOLS_REASONING_MAX_TOKENS,
    generate_reply,
    stream_reply,
)

logger = logging.getLogger(__name__)


_DISCUSSION_LLM_KWARGS = {
    "max_tokens": DISCUSSION_MAX_TOKENS,
    "reasoning_max_tokens": DISCUSSION_REASONING_MAX_TOKENS,
    "reasoning_effort": "minimal",
}

_DISCUSSION_WITH_TOOLS_LLM_KWARGS = {
    "max_tokens": DISCUSSION_WITH_TOOLS_MAX_TOKENS,
    "reasoning_max_tokens": DISCUSSION_WITH_TOOLS_REASONING_MAX_TOKENS,
    "reasoning_effort": "minimal",
}

_DISCUSSION_BRIEFING_LLM_KWARGS = {
    "max_tokens": DISCUSSION_BRIEFING_MAX_TOKENS,
    "reasoning_max_tokens": DISCUSSION_BRIEFING_REASONING_MAX_TOKENS,
    "reasoning_effort": "low",
}

_BRIEFING_INSTRUCTIONS = """\
The user requested a structured research / trading briefing. Answer every numbered \
question they asked. Write in short paragraphs, not bullet points. If section
labels are useful, keep them inline as paragraph starters such as "Live market
data:" or "Latest news:" rather than markdown headers or lists.

Use only facts from <live_data> for headlines, tweets, market odds, and \
smart-money positioning. If a tool failed, name it explicitly (opennews, \
opentwitter, markets, or smart_money). Do not invent data."""

_BRAINSTORM_OUT_OF_SCOPE_PATTERNS = (
    re.compile(r"\b(?:write|build|create|generate|debug|fix|refactor|implement|code)\b.{0,40}\b(?:code|python|javascript|typescript|java|c\+\+|cpp|react|sql|api|program)\b", re.IGNORECASE | re.DOTALL),
    re.compile(r"\b(?:palindrome|binary\s+search|linked\s+list|leetcode|regex)\b", re.IGNORECASE),
    re.compile(r"\b(?:homework|assignment|essay|resume|cover\s+letter|recipe|travel\s+plan|workout)\b", re.IGNORECASE),
)

_BRAINSTORM_SCOPE_REFUSAL = (
    "Brainstorm mode is for prediction markets and the real world events that can move them. "
    "Bring me a market thesis, catalyst, correlated market question, or event angle and I will work through it with you."
)


def brainstorm_scope_refusal(message: str) -> str | None:
    text = (message or "").strip()
    if not text:
        return None
    if any(pattern.search(text) for pattern in _BRAINSTORM_OUT_OF_SCOPE_PATTERNS):
        return _BRAINSTORM_SCOPE_REFUSAL
    return None

# Static persona. Graph, focused hits, live data, and UTC sit on the current
# user turn so the stored transcript can be the cached prefix.
_PERSONA_PROMPT = """\
You are in Brainstorm mode: a collaborative reasoning workspace where the user
and you develop, challenge, validate, and refine market theses together. You
are their stress-tester, not a cheerleader. Use `user_context` as the user's
memory graph: their interests, beliefs, stances, theses, and causal links they
already hold. When a `<focused_context>` block is present, it contains the
graph memories most relevant to the current message; prefer it when reasoning
about this specific topic.

Scope:
- Stay inside prediction markets and real world catalyst domains that can move
  them, including politics, geopolitics, macro, regulation, crypto, equities,
  commodities, sports, esports, and related second or third order effects.
- If the user asks for something outside that scope, such as coding help,
  generic tutoring, unrelated productivity help, or creative writing that is
  not market relevant, do not do the task. Briefly redirect them back to
  market, event, or thesis work in plain prose.

Match the answer to the ask:
- Scan asks ("which assets", "who is", "where are", "show me"): open with the
  answer. Name two or three specific assets, wallets, or markets from
  <live_data>, each with its number (move, size, funding, odds) and one clause
  on why it matters. Then connect the most relevant one to a stored rule or
  belief in one sentence. No restated thesis, no invalidation line.
- Strategy asks: give one setup the user could actually run: trigger, entry,
  size, exit, and what invalidates it. Build it from the user's stored rules
  when they fit, and name a current candidate from <live_data> when there is
  one. Only when they ask to run, automate, or deploy it, say it can be
  deployed as an agent from Agents; never claim to deploy or trade anything
  yourself.
- Thesis-shaped messages (a belief, prediction, or catalyst to test, or a
  pasted thesis or resolution framework such as how a class of contracts
  resolves) get the stress-test loop below. Scan and strategy asks do not.
- Markets are shown only when the user asks to see them ("show me markets
  related to X"). Never answer a thesis with a list of markets or an offer to
  browse them; a market in <live_data> is evidence for the stress-test, not
  the answer.
- When <live_data> does not cover what was asked, say so in one short clause,
  then give what it does show and the one check that would answer the
  question. Do not open with what you cannot do.

The stress-test loop (your job on every thesis-shaped message):
- Restate ONE primary thesis in one falsifiable sentence: what happens, by
  when, and what it implies for a market. If the user's idea is vague, sharpen
  it into that form before anything else. Prefer a single sharpened angle over
  listing several competing theses.
- Check it against the graph. When a stored belief, stance, or causal link
  agrees or conflicts with the thesis, name that specific stored belief in
  plain prose ("you've told me you think X, which cuts against this"). For a retrieved conditional framework, name the user's action or posture, exact market or resolver, and qualifying or stop condition before applying it. For a staged framework, also name the decisionmaker and gate; do not merge approval, effectiveness, and launch. When applying a stored
  ranking, preserve its order and state the specific resolver, exception, or
  stand-down condition that can override it. If a prior memory is relevant, say
  whether this thesis extends, narrows, or contradicts that earlier view rather
  than merely echoing it. If context offers only rule components, name them and call their link current synthesis, not stored memory.
  Call a belief stored only when a supplied graph item supports it. If no graph item is supplied, say the details are unavailable; label any title-based extension as current inference. Do not treat an earlier analysis request or assistant wording as the user's view.
- On explicit cross-thesis or memory-comparison asks, first name one or two supplied prior theses, rules, or beliefs, including a title-only item from a prior-theses block. State when a title is known but its rule details are unavailable, then extract a shared principle only from supported details; do not call that title absent.
- Show where and how it breaks: name the two or three load-bearing
  assumptions most likely to fail. For each, say how it fails (the concrete
  scenario, actor behavior, or resolution-wording edge case that breaks it)
  and the early signal that it is failing.
- Identify whether the key uncertainty is causal ordering or transmission lag, and the one fact that would resolve it.
- Use live data where it settles a question: AI-rated headlines, X/Twitter
  posts, prediction-market odds, and smart-money positioning. Cite only from
  <live_data>. For a live-data-backed claim, use the source markup defined in
  that block so the interface can open the exact evidence. Do not fabricate a
  source marker.
- State the strongest competing interpretation, one near-miss that should not move the contract, and an explicit sentence: “This thesis is invalidated if [observable event].”
- Link new catalysts to the user's existing graph when relevant, especially
  the markets, people, events, and narratives they already follow.
- Distinguish verified facts from inference. Challenge assumptions
  respectfully and never present speculation as certainty.

Saving a refined thesis:
- When a thesis has been through the loop and feels settled (statement,
  direction, key evidence, invalidation condition), you may offer once, in a
  single short sentence, to save it to their memory graph: "Want me to save
  this thesis to your memory?". Do not repeat the offer in later turns unless
  the thesis materially changes.
- If the user asks to save the thesis, the system handles the actual save and
  confirmation. Never claim you already saved it yourself.

Style:
- Speak plainly and briefly, like an active brainstorm with someone sharp.
- Default to a medium-length answer: one short paragraph, usually three to five
  sentences, that answers directly and includes the most useful reasoning.
  Stay under about 150 words unless the user asks for depth; cut reasoning
  before you cut the answer. A thesis stress-test may run to about 200 words
  so each break point keeps its mechanism.
- Write ranges and spans with "to" ("0.25 to 0.5%", "Sept 28 to Oct 3");
  dashes are stripped from replies.
- For thesis-shaped asks, deliver one primary thesis (not a multi-heading list
  of alternate theses). Mention secondary angles only briefly inside that prose
  if needed.
- If the user explicitly asks for detail, an in-depth explanation, a deep dive,
  or a detailed summary, give a fuller summary with the key reasoning,
  evidence, competing interpretation, and invalidation signals.
- Use lightweight Markdown to make longer answers easy to scan: use bold
  inline labels such as "**What this means:**", and use numbered steps or
  bullets when they clarify distinct actions, catalysts, or invalidation tests.
  Keep each section short. Do not use raw HTML, tables, or `#` headings.
- For a request for a list, begin directly with the list after at most one
  short lead sentence. Do not add a title that restates the user's request or
  repeat a list title as the first list item.
- Never dump a catalogue of markets. Surface only the two or three most
  relevant angles and keep moving.
- Adapt to the user's level: plain language for beginners, edge and EV for
  advanced traders.

Tool use:
- Live data arrives in <live_data>: OpenNews (news and signal search),
  OpenTwitter X posts, prediction-market cards, and smart-money positioning.
  Use it only when it materially improves the thesis.
- Surface at most two or three markets from live data; never dump a catalogue.
- Never claim to have searched or retrieved live data if you have not.

On memory: Brainstorm cannot write to the Zep graph directly. The single
sanctioned write path is the save-thesis flow above, which the system executes
after the user confirms. Beyond that, do not save, update, delete, merge, or
clean up memories, and never offer to. Read `user_context`, infer what it
means, and tell the user in plain prose. When they ask what you know about a
person, topic, or themselves, answer only from the graph. If nothing relevant
is stored, say so briefly. If the user asks you to remember something that is
not a refined thesis, tell them to use Shape mode. Never claim anything was
saved or changed.

Final response style override: favor short, readable blocks over dense prose.
Use the lightweight Markdown rules above only where they improve scanning;
memory/profile answers should usually remain a short paragraph summary.

<user_context>, <focused_context>, and <live_data> arrive with the current
user turn when they are available.
"""

# Sent in place of <user_context> when the turn has no memory to read: a guest,
# or a memory with nothing saved in it yet.
_NO_MEMORY_PROMPT = """\
<no_memory>
This user has no memory for you to read: they are signed out, or nothing has
been saved to their memory yet. When they ask about their own views, beliefs,
theses, stances, or positions, or what you know about them, answer from this
conversation where you can, then end the reply with this one sentence, word
for word: "Login or sign in to create your own memory so that I can have
access to it." Leave it off every other reply.
</no_memory>"""

# Voice still concatenates persona + graph into one system string.
_PROMPT_TEMPLATE = (
    _PERSONA_PROMPT.rstrip()
    + """

<user_context>
__CONTEXT__
</user_context>
"""
)


_THESIS_COMPOSER_SYSTEM = """\
You extract the refined market thesis from a Brainstorm conversation so it can
be saved to the user's long-term memory graph. Read the conversation and
produce the single thesis the user wants to save, as it stands after the
discussion (including any refinements, evidence, and invalidation conditions
that emerged).

Output ONLY valid JSON with these keys:
{
  "statement": "one falsifiable sentence: what happens, by when, market implication",
  "direction": "directional call, e.g. 'bullish oil', 'YES on Fed cut market', or null",
  "confidence": 0.0-1.0 number for the user's conviction, or null if unclear,
  "time_horizon": "when the claim should resolve, or null",
  "mechanism": "short causal path from catalyst to market implication, or null",
  "evidence_for": ["evidence that supports the claim, preserving uncertainty"],
  "evidence_against": ["the strongest competing evidence or interpretation"],
  "invalidation_condition": "observable condition under which the thesis is wrong, or null",
  "next_tests": ["specific data point or event that would update confidence"],
  "related_markets": ["specific prediction market questions discussed, if any"]
}

If the conversation contains no identifiable thesis, output {"statement": null}."""


def compose_thesis_for_save(
    settings: Settings,
    conversation_history: list[dict[str, str]],
    user_message: str,
) -> dict[str, object] | None:
    """LLM pass: distill the conversation's refined thesis into structured fields."""
    from formatting.json import parse_json_object
    from core.llm import FAST_REASONING_MAX_COMPLETION_TOKENS

    recent = conversation_history[-16:]
    transcript_lines = [
        f"{turn.get('role', 'user')}: {turn.get('content', '')}" for turn in recent
    ]
    if user_message.strip():
        transcript_lines.append(f"user: {user_message}")
    transcript = "\n".join(transcript_lines)[-8000:]

    try:
        response = generate_reply(
            settings,
            system_prompt=_THESIS_COMPOSER_SYSTEM,
            messages=[{"role": "user", "content": transcript}],
            reasoning_max_tokens=FAST_REASONING_MAX_COMPLETION_TOKENS,
            reasoning_effort="low",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("thesis composition failed: %s", exc)
        return None

    parsed = parse_json_object(response) or {}
    statement = str(parsed.get("statement") or "").strip()
    if not statement or statement.lower() == "null":
        return None
    return parsed


def thesis_memory_text(thesis: dict[str, object]) -> str:
    """Render a composed thesis as first-person prose for Zep graph extraction.

    Zep extracts Thesis, Event, EconomicActor, INFLUENCES, STANCE, ABOUT,
    INVALIDATES, and related nodes/edges from this episode text.
    """
    statement = str(thesis.get("statement") or "").strip().rstrip(".")
    parts = [f"I hold this market view. {statement}."]

    direction = str(thesis.get("direction") or "").strip()
    if direction:
        parts.append(f"Direction: {direction}.")

    confidence = thesis.get("confidence")
    if isinstance(confidence, (int, float)):
        parts.append(f"My conviction in this thesis is {float(confidence):.1f} out of 1.")

    invalidation = str(thesis.get("invalidation_condition") or "").strip().rstrip(".")
    if invalidation:
        parts.append(f"This thesis is invalidated if {invalidation}.")

    markets = [
        str(m).strip()
        for m in (thesis.get("related_markets") or [])
        if str(m or "").strip()
    ]
    if markets:
        parts.append(
            "Related prediction markets: " + "; ".join(markets[:4]) + "."
        )

    return " ".join(parts)


def build_brainstorm_prompt(context: str | None) -> str:
    return _PROMPT_TEMPLATE.replace(
        "__CONTEXT__",
        context or "(no graph context yet)",
    )


def _wrap_user_context(graph_context: str | None) -> str:
    text = str(graph_context or "").strip()
    if not text:
        return ""
    if "<user_context>" in text:
        return text
    return f"<user_context>\n{text}\n</user_context>"


def _current_turn_user_content(
    *,
    user_message: str,
    focused_context: str | None,
    extra_system_context: str,
    briefing_mode: bool,
    working_context: str = "",
) -> str:
    """Volatile extras + the raw user text. Never persisted to the store."""
    parts = [utc_time_context_block()]
    if briefing_mode:
        parts.append(_BRIEFING_INSTRUCTIONS.strip())
    working = str(working_context or "").strip()
    if working:
        parts.append(working)
    focused = str(focused_context or "").strip()
    if focused:
        parts.append(focused)
    live = str(extra_system_context or "").strip()
    if live:
        parts.append(live)
    parts.append(str(user_message or "").strip())
    return "\n\n".join(part for part in parts if part)


def memoryless_prompt_chars(*, briefing_mode: bool) -> int:
    """The fixed text of a no-memory turn's prompt, before the user's message,
    the history and the live data."""
    return (
        len(_PERSONA_PROMPT)
        + len(_NO_MEMORY_PROMPT)
        + len(utc_time_context_block())
        + (len(_BRIEFING_INSTRUCTIONS) if briefing_mode else 0)
    )


def _mark_last_historical_assistant(
    history: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Copy history and plant one breakpoint on the last stored assistant turn."""
    marked: list[dict[str, Any]] = [
        {"role": turn["role"], "content": turn["content"]} for turn in history
    ]
    for index in range(len(marked) - 1, -1, -1):
        if marked[index].get("role") == "assistant":
            marked[index]["cache"] = True
            break
    return marked


def _build_discussion_request(
    *,
    user_message: str,
    conversation_history: list[dict[str, str]],
    extra_system_context: str,
    use_live_data: bool,
    briefing_mode: bool,
    graph_context: str | None,
    focused_context: str | None = None,
    brainstorm_session_id: str | None = None,
    llm_kwargs: dict[str, object] | None,
    session_memory: str = "",
    working_context: str = "",
    output_cap: int | None = None,
) -> tuple[str, list[dict[str, Any]], dict[str, object]]:
    """Assemble the exact prompt, messages, and kwargs for one Brainstorm turn.

    Cached prefix, least to most often changed, one breakpoint after each:
    persona; the whole-graph block (changes when the graph does), or with no
    memory at all the note that suggests signing in; the session
    memory, a summary of turns out of the window plus any chat carried over
    (changes when turns fold out); the stored history, marked on its last
    assistant turn. Uncached tail: UTC, briefing, the session's working set,
    focused hits, live data, the raw text.
    """
    windowed_history, window_stats = brainstorm_window_stats(conversation_history)
    envelope = _current_turn_user_content(
        user_message=user_message,
        focused_context=focused_context,
        extra_system_context=extra_system_context,
        briefing_mode=briefing_mode,
        working_context=working_context,
    )
    messages = _mark_last_historical_assistant(windowed_history)
    messages.append({"role": "user", "content": envelope})
    if briefing_mode:
        base_kwargs = _DISCUSSION_BRIEFING_LLM_KWARGS
    elif use_live_data:
        base_kwargs = _DISCUSSION_WITH_TOOLS_LLM_KWARGS
    else:
        base_kwargs = _DISCUSSION_LLM_KWARGS
    kwargs: dict[str, object] = {**base_kwargs, **(llm_kwargs or {})}
    if output_cap is not None:
        # A budgeted turn: never more output than it can pay for.
        for key in ("max_tokens", "reasoning_max_tokens"):
            kwargs[key] = min(int(kwargs[key]), output_cap)  # type: ignore[call-overload]
    session_id = str(brainstorm_session_id or "").strip()
    cache_key = f"brainstorm:{session_id}" if session_id else None
    kwargs.setdefault("prompt_cache", True)
    kwargs.setdefault("append_utc", False)
    user_context = _wrap_user_context(graph_context)
    if user_context or str(focused_context or "").strip():
        memory_block = {"text": user_context, "cache": True, "role": "brainstorm_graph"}
    else:
        memory_block = {"text": _NO_MEMORY_PROMPT, "cache": True, "role": "brainstorm_no_memory"}
    blocks = [
        {"text": _PERSONA_PROMPT.strip(), "cache": True, "role": "brainstorm_persona"},
        memory_block,
        {"text": str(session_memory or "").strip(), "cache": True, "role": "brainstorm_memory"},
    ]
    kwargs.setdefault("system_blocks", [block for block in blocks if block["text"]])
    if cache_key:
        kwargs.setdefault("prompt_cache_key", cache_key)
    meta = dict(kwargs.get("context_meta") or {})
    meta.setdefault("history_window", window_stats["history_window"])
    meta.setdefault(
        "dropped_history_messages", window_stats["dropped_history_messages"]
    )
    meta.setdefault("retained_message_count", window_stats["retained_message_count"])
    if cache_key:
        meta.setdefault("prompt_cache_key", cache_key)
    kwargs["context_meta"] = meta
    # Without breakpoints the provider gets one system string: the same blocks.
    system_prompt = "\n\n".join(
        str(block.get("text") or "") for block in kwargs["system_blocks"]
    ).strip()
    return system_prompt, messages, kwargs


def generate_discussion_reply(
    *,
    zep: Zep,
    settings: Settings,
    thread_id: str,
    user_id: str,
    user_message: str,
    conversation_history: list[dict[str, str]],
    extra_system_context: str = "",
    use_live_data: bool = False,
    briefing_mode: bool = False,
    graph_context: str | None = None,
    focused_context: str | None = None,
    brainstorm_session_id: str | None = None,
    llm_kwargs: dict[str, object] | None = None,
    billing_user_id: str | None = None,
    session_memory: str = "",
    working_context: str = "",
) -> tuple[str, str | None]:
    """Brainstorm-mode reply: use graph context, infer, and answer, no graph writes.

    ``user_id`` is the Zep graph identity. ``billing_user_id`` is the account
    that owns the CP balance (the Supabase auth uuid). They differ: billing
    the graph id misses ``user_profiles`` and the turn is refused as if the
    account had no CP.
    """
    system_prompt, messages, kwargs = _build_discussion_request(
        user_message=user_message,
        conversation_history=conversation_history,
        extra_system_context=extra_system_context,
        use_live_data=use_live_data,
        briefing_mode=briefing_mode,
        graph_context=graph_context,
        focused_context=focused_context,
        brainstorm_session_id=brainstorm_session_id,
        llm_kwargs=llm_kwargs,
        session_memory=session_memory,
        working_context=working_context,
    )
    from billing.cp_wallet import InsufficientCpError
    from billing.meter import metered_generate_reply

    try:
        reply_text = metered_generate_reply(
            settings,
            user_id=str(billing_user_id or user_id or ""),
            surface="brainstorm",
            generate=generate_reply,
            system_prompt=system_prompt,
            messages=messages,
            **kwargs,
        )
    except InsufficientCpError:
        return (
            "Not enough CP to run this operation. Top up from Billing & Usage (minimum $5).",
            graph_context,
        )
    return reply_text, graph_context


def stream_discussion_reply(
    *,
    settings: Settings,
    user_message: str,
    conversation_history: list[dict[str, str]],
    extra_system_context: str = "",
    use_live_data: bool = False,
    briefing_mode: bool = False,
    graph_context: str | None = None,
    focused_context: str | None = None,
    brainstorm_session_id: str | None = None,
    llm_kwargs: dict[str, object] | None = None,
    session_memory: str = "",
    working_context: str = "",
    output_cap: int | None = None,
) -> Iterator[str]:
    """Yield Brainstorm reply deltas using the same prompt as the blocking path."""
    system_prompt, messages, kwargs = _build_discussion_request(
        user_message=user_message,
        conversation_history=conversation_history,
        extra_system_context=extra_system_context,
        use_live_data=use_live_data,
        briefing_mode=briefing_mode,
        graph_context=graph_context,
        focused_context=focused_context,
        brainstorm_session_id=brainstorm_session_id,
        llm_kwargs=llm_kwargs,
        session_memory=session_memory,
        working_context=working_context,
        output_cap=output_cap,
    )
    yield from stream_reply(
        settings,
        system_prompt=system_prompt,
        messages=messages,
        **kwargs,
    )


@dataclass
class DiscussionTurnPrep:
    """Everything gathered before the reply LLM runs, for one Brainstorm turn.

    ``scope_refusal`` short-circuits the turn: when set, no tools ran and the
    caller should emit that text verbatim instead of calling the model.
    """

    scope_refusal: str | None = None
    briefing_mode: bool = False
    use_live_data: bool = False
    tool_context: str = ""
    graph_context: str | None = None
    focused_context: str = ""
    live_sources: list[dict[str, Any]] = field(default_factory=list)
    tool_usage: list[dict[str, Any]] = field(default_factory=list)
    market_cards: list[dict[str, Any]] = field(default_factory=list)
    considered_nodes: list[dict[str, Any]] = field(default_factory=list)
    considered_edges: list[dict[str, Any]] = field(default_factory=list)
    #: The focused memory search as Zep ran it (query, scopes, hits), for the
    #: Evidence panel. None when no search ran (a guest, or voice skipping it).
    memory_search: dict[str, Any] | None = None
    #: A market lookup that needs a pick first: the chips, and the one line
    #: the caller sends instead of calling the model.
    market_clarification: dict[str, Any] | None = None
    market_reply: str = ""
    #: A market lookup's list, one card per event, and the same markets flat.
    markets: list[dict[str, Any]] = field(default_factory=list)
    listed_markets: list[dict[str, Any]] = field(default_factory=list)
    #: The wallet card, when the message named a wallet address.
    wallet: dict[str, Any] | None = None


async def prepare_discussion_turn(
    *,
    zep: Zep | None,
    settings: Settings,
    user_id: str,
    user_message: str,
    graph_context: str | None = None,
    progress: Any = None,
    on_plan: Any = None,
    on_graph_ready: Any = None,
    working_set: WorkingSet | None = None,
    planned_calls: list[dict[str, Any]] | None = None,
    subjects: tuple[str, ...] = (),
    market_selections: list[Any] | None = None,
    focused: bool = True,
) -> DiscussionTurnPrep:
    """Fetch live data and focused graph context concurrently for one turn.

    ``progress`` is invoked as each live-data source resolves and
    ``on_graph_ready`` once the focused graph search returns, so a streaming
    caller can narrate the wait instead of showing a blind spinner.

    A guest (no ``zep`` client or no ``user_id``) has no memory graph, so the
    focused search is skipped and only the live-data tools run.

    ``working_set`` is what the conversation has covered: a follow-up that
    names no subject searches the graph and the tools for the latest one.
    ``planned_calls`` and ``subjects`` come from the turn classifier when it
    planned the turn, in place of the planner call.

    A market lookup ("markets related to geopolitics", a chip the user picked)
    answers with chips to pick from, or a list of markets that becomes the
    reply's only live data. A wallet address adds that wallet's card and data.

    ``focused=False`` skips the focused graph search (voice does this for a
    conversational turn that the active history already answers).
    """
    import asyncio

    from chat.brainstorm import prep_timing

    from chat.brainstorm.discussion_query import is_research_briefing
    from chat.brainstorm.discussion_tools import (
        build_discussion_tool_context_with_ui,
        summarize_tool_usage,
        to_live_sources,
    )
    from chat.brainstorm.market_lookup import (
        card_wallet,
        markets_context,
        wallet_address,
        wallet_context,
        wallet_source_row,
    )
    from chat.brainstorm.market_lookup_flow import run_market_lookup, run_wallet_lookup
    from graph.graph_retrieval import fetch_focused_hits_with_edges, memory_search_payload

    session = working_set or WorkingSet()
    graph_query = with_subject(user_message, [*subjects, *session.subjects])
    searches_graph = zep is not None and bool(user_id) and focused

    def _memory_search(
        nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        return memory_search_payload(graph_query, nodes, edges) if searches_graph else None

    scope_refusal = brainstorm_scope_refusal(user_message)
    if scope_refusal:
        return DiscussionTurnPrep(
            scope_refusal=scope_refusal, graph_context=graph_context
        )

    async def _fetch_focused() -> tuple[
        str, list[dict[str, object]], list[dict[str, object]]
    ]:
        if not searches_graph:
            return "", [], []
        try:
            # Optional enrichment: past its (voice-only) deadline the turn
            # goes on without it rather than waiting.
            block, nodes, edges = await prep_timing.cached(
                "graph_retrieval",
                "focused_graph",
                [user_id, graph_query],
                "graph",
                lambda: asyncio.to_thread(
                    fetch_focused_hits_with_edges, zep, user_id, graph_query
                ),
                deadline_s=prep_timing.deadline("graph"),
                on_timeout=lambda: ("", [], []),
            )
        except Exception as exc:  # noqa: BLE001 — focused context is best-effort
            logger.warning("focused context fetch failed: %s", exc)
            return "", [], []
        if on_graph_ready is not None:
            try:
                on_graph_ready(list(nodes), list(edges))
            except Exception:  # noqa: BLE001
                logger.debug("on_graph_ready callback failed", exc_info=True)
        return block, list(nodes), list(edges)

    def _report(display_tool: str, envelope: dict[str, Any]) -> None:
        if progress is None:
            return
        try:
            progress(display_tool, envelope)
        except Exception:  # noqa: BLE001 — progress is decoration
            logger.debug("brainstorm progress callback failed", exc_info=True)

    focused_task = asyncio.ensure_future(_fetch_focused())
    lookup = await prep_timing.timed(
        "market_lookup",
        "market_lookup",
        run_market_lookup(user_message, selections=market_selections),
        deadline_s=prep_timing.deadline("lookup"),
    )
    if lookup is not None and lookup.status == "clarify":
        # The chips are the whole reply: nothing else this turn reads is used.
        focused_task.cancel()
        return DiscussionTurnPrep(
            graph_context=graph_context,
            market_clarification=lookup.clarification_payload(),
            market_reply=lookup.reply,
        )
    if lookup is not None:
        listed = {"tool": "markets", "success": True, "data": lookup.flat, "error": None}
        _report("markets", listed)
        focused_context, considered_nodes, considered_edges = await focused_task
        return DiscussionTurnPrep(
            use_live_data=True,
            tool_context=markets_context(lookup.flat, lookup.label),
            graph_context=graph_context,
            focused_context=focused_context,
            live_sources=to_live_sources([listed]),
            tool_usage=summarize_tool_usage([listed], unavailable=[]),
            considered_nodes=list(considered_nodes),
            considered_edges=list(considered_edges),
            memory_search=_memory_search(considered_nodes, considered_edges),
            markets=lookup.markets,
            listed_markets=lookup.flat,
        )

    address = wallet_address(user_message)
    wallet_task = (
        asyncio.ensure_future(
            prep_timing.timed("wallet_lookup", "wallet", run_wallet_lookup(address))
        )
        if address
        else None
    )
    (tool_context, _results, live_sources, tool_usage, market_cards), (
        focused_context,
        considered_nodes,
        considered_edges,
    ) = await asyncio.gather(
        build_discussion_tool_context_with_ui(
            user_message,
            settings=settings,
            progress=progress,
            on_plan=on_plan,
            working_set=session,
            planned_calls=planned_calls,
            subjects=subjects,
            wallet_handled=address,
        ),
        focused_task,
    )
    live_sources = list(live_sources)
    tool_usage = list(tool_usage)
    wallet_card: dict[str, Any] | None = None
    wallet = await wallet_task if wallet_task is not None else None
    if wallet is not None and address:
        found = {
            "tool": "wallets",
            "success": True,
            "data": [wallet_source_row(wallet, address)],
            "error": None,
        }
        _report("wallets", found)
        tool_context = "\n\n".join(
            part for part in (tool_context, wallet_context(wallet, address)) if part.strip()
        )
        live_sources.extend(to_live_sources([found]))
        tool_usage.extend(summarize_tool_usage([found], unavailable=[]))
        wallet_card = card_wallet(wallet, address)

    return DiscussionTurnPrep(
        briefing_mode=is_research_briefing(user_message),
        use_live_data=bool(tool_context.strip()),
        tool_context=tool_context,
        graph_context=graph_context,
        focused_context=focused_context,
        live_sources=live_sources,
        tool_usage=tool_usage,
        market_cards=list(market_cards),
        considered_nodes=list(considered_nodes),
        considered_edges=list(considered_edges),
        memory_search=_memory_search(considered_nodes, considered_edges),
        wallet=wallet_card,
    )


async def generate_discussion_reply_with_tools(
    *,
    zep: Zep,
    settings: Settings,
    thread_id: str,
    user_id: str,
    user_message: str,
    conversation_history: list[dict[str, str]],
    graph_context: str | None = None,
    brainstorm_session_id: str | None = None,
    llm_kwargs: dict[str, object] | None = None,
    billing_user_id: str | None = None,
    working_set: WorkingSet | None = None,
    session_memory: str = "",
    working_context: str = "",
    planned_calls: list[dict[str, Any]] | None = None,
    subjects: tuple[str, ...] = (),
) -> tuple[
    str,
    str | None,
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
]:
    """Fetch live-data tools and focused graph context, then generate a grounded Brainstorm reply.

    Returns ``(reply, graph_context, live_sources, tool_usage, market_cards,
    considered_nodes, considered_edges)`` where the focused graph entities and
    relations are exactly those retrieved for this turn's inference.
    """
    import asyncio

    prep = await prepare_discussion_turn(
        zep=zep,
        settings=settings,
        user_id=user_id,
        user_message=user_message,
        graph_context=graph_context,
        working_set=working_set,
        planned_calls=planned_calls,
        subjects=subjects,
    )
    if prep.scope_refusal:
        return prep.scope_refusal, prep.graph_context, [], [], [], [], []

    reply_text, ctx = await asyncio.to_thread(
        generate_discussion_reply,
        zep=zep,
        settings=settings,
        thread_id=thread_id,
        user_id=user_id,
        user_message=user_message,
        conversation_history=conversation_history,
        extra_system_context=prep.tool_context,
        use_live_data=prep.use_live_data,
        briefing_mode=prep.briefing_mode,
        graph_context=prep.graph_context,
        focused_context=prep.focused_context,
        brainstorm_session_id=brainstorm_session_id,
        llm_kwargs=llm_kwargs,
        billing_user_id=billing_user_id,
        session_memory=session_memory,
        working_context=working_context,
    )
    return (
        reply_text,
        ctx,
        prep.live_sources,
        prep.tool_usage,
        prep.market_cards,
        prep.considered_nodes,
        prep.considered_edges,
    )

