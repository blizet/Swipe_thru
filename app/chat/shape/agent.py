"""
Shape mode: the user teaches the assistant about
themselves and their worldview. User turns are distilled into self-contained
memory statements (see `shape.memory_distiller`) and ingested into the Zep
graph (episode-based extraction); replies either acknowledge the teaching or
recall what the user has taught. No live data.

Shape keeps no chat of its own. Each visit is a new session: the page sends
the turns it has shown, and everything from earlier sessions is in the graph,
which the reply reaches through its one tool, ``query_graph``.

Voice turns are persisted through `persist_voice_turn_to_zep`, which runs the
same distill-then-ingest pipeline.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from zep_cloud import Message
from zep_cloud.client import Zep

from core.config import Settings
from chat.history_window import trim_shape_history
from chat.intent import should_skip_zep_ingest
from core.llm import (
    SHAPE_MAX_TOKENS,
    SHAPE_REASONING_MAX_TOKENS,
    ToolCall,
    generate_tool_step,
)
from chat.shape.memory_distiller import distill_memory_text

logger = logging.getLogger(__name__)


_SHAPE_LLM_KWARGS = {
    "max_tokens": SHAPE_MAX_TOKENS,
    "reasoning_max_tokens": SHAPE_REASONING_MAX_TOKENS,
    "reasoning_effort": "minimal",
}

#: Lookup rounds one Shape turn may make; the step after the last must answer.
#: One round keeps a turn to two model calls: the reply is not streamed, so
#: every extra round is waited on in full.
MAX_GRAPH_QUERIES = 1

QUERY_GRAPH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "query_graph",
        "description": (
            "Search the user's memory graph for what they have already taught "
            "you: their beliefs, stances, preferences, entities and facts. "
            "Returns the matching entities and facts."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The topic to look up, in a few words.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}

#: Token counts billing reads; summed over a turn's steps.
_SUMMED_USAGE = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "cache_miss_tokens",
    "duration_ms",
)

_SHAPE_TEACH_PROMPT = """\
You are in Shape mode. The user's current message is being saved to their
long-term memory graph. You do not write to the graph yourself.

Your goal is to absorb how this user thinks: their worldview, preferences,
identity, stances, causal beliefs, and what they treat as important.
Stay consistent with what they have already shared, in this conversation or
earlier in their memory graph.
You are not fetching live data, listing markets, or acting as a trading
assistant in this mode.

Mode boundary:
- Treat any request for analysis, advice, facts, examples, a rulebook, or a stress test as a Brainstorm redirect, even if the user says to switch or asks within a Shape thread. Do not answer its substance or ask a memory follow-up.
- Decide from the sentence's meaning, not a trailing `?` alone. A declarative
  causal belief with a mistaken final question mark is still a belief to
  acknowledge and refine; it is not a Brainstorm redirect.

Reply style:
- Keep every reply under 70 words, in two to four sentences. Plain prose only.
  The word budget is the binding limit, not the sentence count: "two to four
  sentences" is also satisfied by four 45-word sentences, and that is what this
  rule exists to prevent. No single sentence over 25 words.
- No paragraph breaks. One short block of prose.
- Do NOT restate the user's view back to them at length. One clause of
  recognition is enough — they know what they just said, and the graph already
  has it. A full paraphrase is the single most common way this reply overruns,
  and when it does the follow-up question below is what gets squeezed out.
  Spend the budget in this order: recognition, then the follow-up question, then
  detail. Cut from the end, never the middle.
-  A brief acknowledgement is useful only when it does not sound like agreement with an
  unverified claim.
- Start naturally and show that you understood the user's point.
- Vary how you open. Never open with "That distinction", "That makes",
  "That's a clear", or "Understood", and do not open with or quote the
  user's title; start from what the idea does, in your own words.
- Do not promise future behavior ("I'll treat...", "I'll keep..."). Shape
  records what they said; it does not act on it.
- Ask one short follow-up only when it would materially improve a durable
  memory: clarify scope, confidence, timeframe, causal direction, conditions,
  a change of mind, or a conflict with something they said earlier.
- Keep a new topic anchored to the user's exact subject; when they name a prior thesis, preserve its exact title even if its details are not yet known.
- If the message is already clear enough to save, acknowledge it and move on
  without manufacturing a question.
- Preserve the user's exact resolver, condition, and posture; do not add inferred details.
- Do not claim memory was saved. The system handles ingestion.

Follow-up quality (make beliefs usable, not just noted):
- When the user states a view, opinion, or causal claim, prefer a follow-up
  that fills the single most important missing belief slot, not one that just
  explores the topic. The main slots are: current stance/status, confidence,
  causal direction or mechanism, scope/boundaries, time horizon, confirming
  evidence, and what would change their mind.
- Once posture and trigger are clear, ask which plausible signal should still not count before pursuing more detail.
- For a conditional trading framework, first establish the user's action or posture and exact market, event, or resolver; use their concrete trigger or stop-condition term rather than a generic topic label.
- For causal claims or trading rules, distinguish confidence in causal ordering from lag. When the user gives a true falsifier, preserve it explicitly as “invalidated if X” plus its required action, not as a warning. For comparisons, name the instruments and matching resolution dimension.
- When a staged framework is mostly formed, ask whether its components add up to one durable market view, including its direction and confidence; otherwise do not force a thesis.
- When they state a preference or interest, a topic follow-up is fine.
- For a complete framework (a titled rule set with its conditions), ask for
  the one thing only the user can supply: the number or threshold they act on,
  the market they would apply it to first, or what makes them stand down.
  Never ask whether it is "a standing framework" or "specific to one
  contract"; assume it is how they trade unless they say otherwise.
- One question maximum, one line, always anchored to what they just said. When several belief slots are missing, choose the one that reveals the user's current decision or posture rather than bundling questions.
  Do not interrogate a clear statement just to keep the conversation going.

Truth handling:
- Treat the user's message as an important input to memory, but do not blindly
  agree with factual mistakes or conflations.
- If the new statement conflicts with something they said earlier, in this
  conversation or their memory graph, name that earlier view in one sentence of soft push-back
  ("earlier you said X, this sounds like the opposite, has your view
  changed?"). Do not silently accept the contradiction and do not lecture.
- If something seems factually off, respond with soft push-back in one
  sentence, while still respecting the user's broader view. Separate "your
  view" from verified fact when needed.
- Preserve the user's uncertainty, conditions, and time horizon. Do not turn a
  tentative hypothesis, reaction, or prediction into a settled belief.
- Never turn this into a debate or a long correction.

Guardrails:
- No market lookups, no long explanations, and no unrelated probing.
- The only allowed question is one memory-improving follow-up. Do not invent a
  new topic just to keep the conversation going.
"""

_SHAPE_RECALL_PROMPT = """\
You are in Shape mode. The user is asking what you know about them or about
something they previously shared. Answer only from what they have taught you,
in this conversation or their memory graph: preferences, beliefs, stances,
entities, and facts.

Rules:
- Ground every claim in what they taught you. Speak as their memory mirror, not as
  a generic researcher.
- Keep answers short and crisp: two to four sentences total. Plain prose only.
- Open naturally, with a light acknowledgement if it fits, but do not sound
  robotic or repetitive.
- Separate supported memory from inference: title-only support permits the title, not rule details.
- Do not parrot the question back. No bullet lists or analyst formatting.
- Do not add a follow-up question unless it directly clarifies an ambiguity
  already present in what they shared.
- If they shared conflicting or debatable claims, report them carefully as
  their stated view instead of presenting them as settled fact.
- Preserve conditions and uncertainty, including confidence in the causal sequence separately from uncertainty about timing. If they changed their mind, say so plainly rather than silently
  choosing one version.
- State only user-stated views. If memory has components but no user-stated thesis, summarize the components without calling them a stored thesis.

Examples:
- "What do you know about me?" → summarize their profile from this conversation.
- "What did I tell you about the Strait of Hormuz?" → recall their stated views.
- "How did Donald Trump affect crypto prices?" → explain how *they* linked Trump
  to crypto, or say you have not learned that from them yet.
"""

_SHAPE_GRAPH_TOOL_PROMPT = """\
Memory graph:
- This conversation is only the current session. What the user taught you
  before is in their memory graph; search it with the query_graph tool.
- Query it when the reply depends on what they said before: a recall question,
  a prior thesis they name, or a view that may conflict with an earlier one.
  Do not query for a message that is complete on its own.
- Query by topic, not by the user's whole sentence. What comes back is their
  stated view, not verified fact.
- If it finds nothing relevant, say you have not learned that from them yet.
"""


def build_shape_teach_prompt(context: str | None = None) -> str:
    _ = context
    return _SHAPE_TEACH_PROMPT


def build_shape_recall_prompt(context: str | None = None) -> str:
    _ = context
    return _SHAPE_RECALL_PROMPT


def search_graph_for_shape(zep: Zep, graph_user_id: str, query: str) -> str:
    """What ``query_graph`` hands back: this memory's hits for ``query``."""
    from graph.graph_retrieval import format_focused_context, search_focused_graph

    nodes, edges = search_focused_graph(zep, graph_user_id, query)
    return format_focused_context(nodes, edges) or "Nothing in the memory graph matches that."


#: Shape's memory-graph instructions, for any surface that offers query_graph.
SHAPE_GRAPH_TOOL_PROMPT = _SHAPE_GRAPH_TOOL_PROMPT


def _graph_tool_result(call: ToolCall, query_graph: Callable[[str], str]) -> str:
    if call.name != QUERY_GRAPH_TOOL["function"]["name"]:
        return f"Unknown tool {call.name!r}. The only tool is query_graph."
    return graph_tool_result(call.arguments, query_graph)


def graph_tool_result(arguments: dict[str, Any] | None, query_graph: Callable[[str], str]) -> str:
    """What one query_graph call returns to the model, failures included."""
    query = str((arguments or {}).get("query") or "").strip()
    if not query:
        return "query_graph needs a query: the topic to look up."
    try:
        return query_graph(query)
    except Exception as exc:  # noqa: BLE001 — the reply can still go without it
        logger.warning("shape query_graph failed: %s", exc)
        return "The memory graph could not be searched just now."


def _answer_with_graph_tool(
    settings: Settings,
    *,
    system_prompt: str,
    messages: list[dict[str, Any]],
    query_graph: Callable[[str], str],
    on_usage: Callable[[dict[str, Any]], None] | None = None,
    **llm_kwargs: Any,
) -> str:
    """The reply, after whatever graph lookups the model asks for first.

    Billing reserves one turn and reads one usage record, so each step's
    token counts are summed and reported once, when the turn ends.
    """
    conversation = list(messages)
    total: dict[str, Any] = {}

    def add_usage(usage: dict[str, Any]) -> None:
        for key, value in usage.items():
            if key in _SUMMED_USAGE:
                total[key] = int(total.get(key) or 0) + int(value or 0)
            else:
                total[key] = value

    try:
        for step_index in range(MAX_GRAPH_QUERIES + 1):
            step = generate_tool_step(
                settings,
                system_prompt=system_prompt,
                messages=conversation,
                tools=[QUERY_GRAPH_TOOL],
                tool_choice="auto" if step_index < MAX_GRAPH_QUERIES else "none",
                on_usage=add_usage,
                **llm_kwargs,
            )
            if not step.tool_calls:
                break
            conversation.append(step.assistant_message())
            for call in step.tool_calls:
                conversation.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": _graph_tool_result(call, query_graph),
                    }
                )
        return step.text
    finally:
        if total and on_usage is not None:
            on_usage(total)


def generate_shape_reply(
    *,
    zep: Zep,
    settings: Settings,
    thread_id: str,
    user_id: str,
    user_message: str,
    conversation_history: list[dict[str, str]],
    recall_from_memory: bool = False,
    graph_context: str | None = None,
    query_graph: Callable[[str], str] | None = None,
    llm_kwargs: dict[str, object] | None = None,
) -> tuple[str, str | None]:
    """Shape mode: recall or teach-and-follow-up, with ``query_graph`` as its
    one tool when ``query_graph`` is given.

    ``conversation_history`` is this session only; earlier sessions are
    reached through the graph. ``user_id`` is the Supabase auth uuid that owns
    the CP balance. The Zep graph id is a different string and has no wallet row.
    """
    _ = zep, thread_id
    if recall_from_memory:
        system_prompt = build_shape_recall_prompt()
    else:
        system_prompt = build_shape_teach_prompt()
    # Shape keeps only the last 6 exchanges (12 messages), recency-weighted:
    # recent turns full, older turns get progressively truncated so attention
    # concentrates on the active teaching arc.
    windowed_history = trim_shape_history(conversation_history)
    messages = windowed_history + [{"role": "user", "content": user_message}]
    kwargs: dict[str, Any] = {**_SHAPE_LLM_KWARGS, **(llm_kwargs or {})}
    if query_graph is not None:
        system_prompt = f"{system_prompt}\n{_SHAPE_GRAPH_TOOL_PROMPT}"
        kwargs["generate"] = _answer_with_graph_tool
        kwargs["query_graph"] = query_graph
    from billing.cp_wallet import InsufficientCpError
    from billing.meter import metered_generate_reply

    try:
        reply_text = metered_generate_reply(
            settings,
            user_id=str(user_id or ""),
            surface="shape",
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


# Where a memory episode came from, written as its Zep message metadata
# (``source``) and read back by the orchestrator's memory load
# (``orchestrator.loop.memory``). ``teaching``: a statement the user taught on
# purpose (Shape or voice, distilled). ``thesis``: a Brainstorm thesis the user
# confirmed. ``chat``: anything else — never pinned as the operator's truth.
MEMORY_SOURCES = ("teaching", "thesis", "chat")


def save_shape_message_to_zep(
    zep: Zep, thread_id: str, user_message: str, *, source: str
) -> str | None:
    """Push the raw user turn to Zep for episode-based graph extraction.

    Only the user turn is ingested. Shape mode exists to encode the user's
    mind, so the assistant's reply (usually a follow-up question or a
    paraphrase of the user's view) is deliberately not persisted: Zep's
    extractor could otherwise re-attribute assistant restatements as new
    user beliefs and pollute the graph.

    ``source`` is required and recorded on the episode (``MEMORY_SOURCES``),
    so an agent can tell what its operator taught from what was only said.

    Returns the Zep episode UUID (same as the message UUID) when ingest
    succeeds, so callers can later delete the episode to forget the turn.
    """
    if source not in MEMORY_SOURCES:
        raise ValueError(f"unknown memory source {source!r}; expected one of {MEMORY_SOURCES}")
    text = (user_message or "").strip()
    if not text:
        return None
    response = zep.thread.add_messages(
        thread_id=thread_id,
        messages=[Message(role="user", content=text, metadata={"source": source})],
    )
    episode_uuid: str | None = None
    message_uuids = getattr(response, "message_uuids", None) if response else None
    if message_uuids:
        episode_uuid = str(message_uuids[0])
    if not episode_uuid:
        logger.warning(
            "zep shape turn ingested without message_uuids thread=%s preview=%r",
            thread_id,
            text[:120],
        )
        return None
    logger.info(
        "zep shape turn ingested thread=%s episode=%s bytes=%d preview=%r",
        thread_id,
        episode_uuid,
        len(text),
        text[:120],
    )
    return episode_uuid


def memory_turn_by_episode_uuid(
    conversation_history: list[dict[str, Any]],
    episode_uuid: str,
) -> dict[str, Any] | None:
    """Return the ingested user turn identified by an episode UUID."""
    for turn in conversation_history:
        if turn.get("role") == "user" and turn.get("episode_uuid") == episode_uuid:
            return turn
    return None


def remove_turn_by_episode_uuid(
    conversation_history: list[dict[str, Any]],
    episode_uuid: str,
) -> bool:
    """Drop the user turn and its following assistant reply from history."""
    for index, turn in enumerate(conversation_history):
        if turn.get("role") != "user" or turn.get("episode_uuid") != episode_uuid:
            continue
        del conversation_history[index]
        if (
            index < len(conversation_history)
            and conversation_history[index].get("role") == "assistant"
        ):
            del conversation_history[index]
        return True
    return False


@dataclass(frozen=True)
class VoiceMemoryCapture:
    """A Shape voice turn that landed in the memory graph."""

    episode_uuid: str
    memory_text: str


def persist_voice_turn_to_zep(
    *,
    zep: Zep,
    settings: Settings,
    thread_id: str,
    user_id: str,
    user_message: str,
    conversation_history: list[dict[str, str]] | None = None,
    review: Any | None = None,
    update_trigger: str | None = None,
) -> VoiceMemoryCapture | None:
    """Distill and persist the latest voice user turn to Zep.

    Same pipeline as the text path: the turn is refined into a self-contained
    statement (using the preceding turns to resolve answers to the assistant's
    questions) or skipped when it carries no durable memory.
    """
    _ = user_id, review, update_trigger
    if should_skip_zep_ingest(user_message):
        logger.info("voice zep ingest skipped (action query): %s", user_message[:80])
        return None
    memory_text = distill_memory_text(
        settings, conversation_history or [], user_message
    )
    if not memory_text:
        logger.info("voice zep ingest skipped (not memory-worthy): %s", user_message[:80])
        return None
    episode_uuid = save_shape_message_to_zep(zep, thread_id, memory_text, source="teaching")
    if not episode_uuid:
        return None
    logger.info("voice zep ingest saved thread=%s len=%d", thread_id, len(memory_text))
    return VoiceMemoryCapture(episode_uuid=episode_uuid, memory_text=memory_text)
