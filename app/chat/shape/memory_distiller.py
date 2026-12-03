"""
LLM memory distiller for Shape mode.

Shape mode is a dialog: the assistant asks belief-structure follow-ups and
the user answers them. Raw user turns like "fast catalyst mostly" are
meaningless to Zep without the question they answer, so before ingesting we
distill the turn into a short delta memory statement — or skip it entirely
when it carries no durable memory (questions, chit-chat, meta-comments).
Follow-up answers must not be rewritten as full thesis re-anchors.

Pipeline per teach turn:
1. Deterministic gates (regex, free): refusals, fragments, and action queries
   never reach the LLM.
2. LLM distillation with the last few conversation turns as context.
3. On LLM failure, retain declarative teachings with deterministic refinement,
   but never push a recognizable information request to Zep.
"""
from __future__ import annotations

import logging
import re

from core.config import Settings
from chat.intent import (
    fast_refine_memory_text,
    is_explicit_remember,
    should_skip_memory_extraction,
    strip_explicit_remember_prefix,
)
from formatting.json import parse_json_object
from core.llm import FAST_REASONING_MAX_COMPLETION_TOKENS, generate_reply

logger = logging.getLogger(__name__)

# How many prior turns the distiller sees. The assistant's last question is
# what resolves references like "yes mostly" or "the first one".
_CONTEXT_TURNS = 6
_MAX_REFINED_MEMORY_CHARS = 1200
_INTERROGATIVE_OPENING = re.compile(
    r"^\s*(?:what|why|how|when|where|who|which|can|could|would|should|"
    r"do|does|did|is|are|am|was|were|will|have|has|had)\b",
    re.IGNORECASE,
)
_DECLARATIVE_PREDICATE = re.compile(
    r"\b(?:am|is|are|was|were|will|would|should|could|can|has|have|had|"
    r"does|do|did|go(?:es)?|rise(?:s)?|fall(?:s)?|increase(?:s)?|"
    r"decrease(?:s)?|affect(?:s)?|influence(?:s)?|cause(?:s)?|"
    r"drive(?:s)?|amplif(?:y|ies)|weaken(?:s)?)\b",
    re.IGNORECASE,
)
_REQUEST_OPENING = re.compile(
    r"^\s*(?:tell|show|explain|help|give|find|search|look\s+up|check)\b",
    re.IGNORECASE,
)

_DISTILLER_SYSTEM = """\
You distill one user message from a memory-teaching conversation into a
delta memory statement for the user's knowledge graph.

The user is teaching an assistant how they think: beliefs, preferences,
stances, causal views, identity facts, and trading rules. Their latest message
may be an answer to the assistant's previous question, so resolve pronouns and
references ("yes", "mostly the second", "that market") using the conversation.

First decide whether the message contains durable memory. These are NOT
memory: genuine information, advice, or analysis questions; greetings; small
talk; acknowledgements with no content; meta-comments about the app/session;
workflow turns about saving; requests for examples/templates before a view is
settled; and requests to fetch or look up data.

Classify by the meaning and grammar of the whole sentence, never by a trailing
question mark alone:
- A genuine question asks the assistant to provide information or analysis
  ("Will Bitcoin rise if Trump comments?" / "What do you think about oil?").
  Return memory_worthy=false.
- A declarative user view can accidentally end in `?` while retaining
  subject–predicate assertion order ("Bitcoin prices go up drastically when
  Trump or Elon talk about it?"). Return memory_worthy=true and preserve it
  as the user's tentative causal view. Do not turn it into a settled fact.

Do not promote a momentary reaction or unsupported prediction into a durable
belief.

Rules for refined_text:
- Store ONLY the new fact, update, qualifier, or affirmation from this turn
  (the delta). Do NOT restate the whole thesis or re-open with a topic frame.
- Forbidden re-anchoring: do not start with or rebuild boilerplate like
  "For near-dated X contracts…", "Regarding the X thesis…", or a full recap
  of belief/mechanism/invalidation already established earlier in the chat.
- One short sentence preferred; two max. Keep it tight.
- Prefer the user's wording. Add at most a brief entity tag (a few words,
  e.g. "Ripple SEC deadline") only when needed to resolve a bare "it/this/that"
  — never a paragraph of market context.
- Never describe the user from the outside or summarize topic nouns alone.
  Bad: "They care about SEC, crypto, lawsuit, settlement, and Ripple" or
  "They're trying to teach X." Write the actual belief, preference, rule, or
  qualifier instead.
- Do not add "I", "I think", "I believe", "my stance", or similar unless those
  words (or clear first-person) already appear in the user's message.
- Contain ONLY what the user actually stated or clearly affirmed. Never add
  facts, numbers, opinions, or inferences they did not state. Use the
  assistant's framing only to resolve what the user affirmed or rejected.
- Preserve the user's epistemic status and qualifiers: uncertainty ("maybe",
  "probably"), conditions ("unless X"), time horizons ("this quarter"), and
  changes of mind. Never rewrite a tentative view as a settled fact.
- If the message mixes a durable statement with a question, keep the
  statement and drop the question.
- Strip meta prefixes such as "remember that" or "note that".

Examples of good deltas (follow-up answers):
- User: "maybe 75 to 80 percent" → "Confidence in this view is about 75 to 80 percent."
- User: "only if the exact filing shows up before cutoff" → "Inactive unless the exact qualifying filing exists before cutoff."
Bad (do not do this): rewriting those into long "For Ripple-related near-dated contracts, …" essays.

Output ONLY valid JSON, one of:
{"memory_worthy": true, "refined_text": "..."}
{"memory_worthy": false, "refined_text": null}"""


def _bounded_memory_text(value: object) -> str | None:
    """Normalize a memory statement and reject unsafe oversized model output."""
    text = " ".join(str(value or "").strip().split())
    if not text:
        return None
    if len(text) > _MAX_REFINED_MEMORY_CHARS:
        logger.warning("memory text exceeds %d chars; skipping", _MAX_REFINED_MEMORY_CHARS)
        return None
    return text


def _fallback_refine(text: str) -> str | None:
    """Fail-open refinement when the LLM is unavailable: deterministic or raw."""
    fast = fast_refine_memory_text(text)
    if fast:
        return _bounded_memory_text(fast)
    if is_explicit_remember(text):
        stripped = strip_explicit_remember_prefix(text)
        if stripped:
            return _bounded_memory_text(stripped)
    return _bounded_memory_text(text)


def is_declarative_belief_with_stray_question_mark(text: str) -> bool:
    """True when a declarative belief merely ends with an accidental ``?``.

    This conservative fallback preserves a statement such as "Bitcoin rises
    when Trump comments?" but never treats an interrogative request such as
    "Will Bitcoin rise when Trump comments?" as memory.
    """
    normalized = (text or "").strip()
    return (
        normalized.endswith("?")
        and not _INTERROGATIVE_OPENING.search(normalized)
        and bool(_DECLARATIVE_PREDICATE.search(normalized.rstrip("?").strip()))
    )


def _is_genuine_question(text: str) -> bool:
    """Conservatively identify information/analysis requests, not beliefs."""
    normalized = (text or "").strip()
    return bool(
        _INTERROGATIVE_OPENING.search(normalized)
        or _REQUEST_OPENING.search(normalized)
    )


def _fallback_or_skip_question(text: str, *, reason: str) -> str | None:
    """Never turn a recognizable Shape question into a Zep memory on failure."""
    if _is_genuine_question(text):
        logger.info("memory distiller skipped genuine question (%s): %r", reason, text[:80])
        return None
    return _fallback_refine(text)


def _build_transcript(
    conversation_history: list[dict[str, str]],
    user_message: str,
) -> str:
    turns = [
        turn
        for turn in (conversation_history or [])
        if str(turn.get("content") or "").strip()
    ][-_CONTEXT_TURNS:]
    lines = [
        f"{turn.get('role', 'user')}: {str(turn.get('content') or '').strip()}"
        for turn in turns
    ]
    lines.append(f"user (LATEST MESSAGE TO DISTILL): {user_message}")
    return "\n".join(lines)[-6000:]


def distill_memory_text(
    settings: Settings,
    conversation_history: list[dict[str, str]],
    user_message: str,
) -> str | None:
    """Return the refined memory statement to ingest, or None to skip ingest."""
    text = " ".join((user_message or "").strip().split())
    if not text:
        return None
    if should_skip_memory_extraction(text):
        logger.info("memory distiller skipped (deterministic gate): %r", text[:80])
        return None

    transcript = _build_transcript(conversation_history, text)
    try:
        response = generate_reply(
            settings,
            system_prompt=_DISTILLER_SYSTEM,
            messages=[{"role": "user", "content": transcript}],
            reasoning_max_tokens=FAST_REASONING_MAX_COMPLETION_TOKENS,
            reasoning_effort="low",
        )
        parsed = parse_json_object(response) or {}
    except Exception as exc:  # noqa: BLE001 — preserve teachings, skip questions
        logger.warning("memory distiller failed, ingesting fallback text: %s", exc)
        return _fallback_or_skip_question(text, reason="llm_failure")

    if not parsed:
        logger.warning("memory distiller returned unparseable output; using fallback")
        return _fallback_or_skip_question(text, reason="unparseable_response")

    if parsed.get("memory_worthy") is False:
        if is_declarative_belief_with_stray_question_mark(text):
            logger.info(
                "memory distiller preserving declarative belief with stray ?: %r",
                text[:80],
            )
            return _fallback_refine(text)
        logger.info("memory distiller skipped (not memory-worthy): %r", text[:80])
        return None

    refined = _bounded_memory_text(parsed.get("refined_text"))
    if not refined:
        if parsed.get("refined_text"):
            logger.warning("memory distiller returned invalid refined text; using fallback")
        return _fallback_refine(text)
    logger.info("memory distilled: %r -> %r", text[:60], refined[:120])
    return refined
