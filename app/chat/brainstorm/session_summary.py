"""Summaries of Brainstorm turns the history window no longer shows.

``fold_summary`` runs in the background after a save moved turns out of the
15-turn window into the archive, and folds them into the chat's rolling
summary.

It is safe to run twice or late: it reads what it summarizes, then writes only
over the exact summary it read, so a slower job never overwrites a newer one.
A turn that reads a chat whose summary is still being written sees the last
complete one and reads again next turn.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Callable

from chat.brainstorm.working_set import MAX_SUMMARY_CHARS
from core.config import Settings
from core.llm import FAST_REASONING_MAX_COMPLETION_TOKENS, generate_reply

logger = logging.getLogger(__name__)

SUMMARY_MODEL = "gpt-6-luna"
#: Characters of one turn the summarizer reads; a long reply's lead carries it.
_TURN_CHARS = 1500

_SYSTEM = """You keep the running summary of a chat between a trader and a \
markets research assistant. You are given the summary so far and turns that \
happened after it. Write the new summary.

Keep: what the trader asked and wants to decide; the views and theses they \
stated, in their words where short; markets, prices and figures cited, with \
when they were seen; conclusions reached; questions left open.
Drop: greetings, formatting, source lists, anything restated.

At most 180 words, plain prose, no headings, no preamble."""

Summarize = Callable[..., str]


def _render_turns(turns: list[tuple[str, str]]) -> str:
    lines = []
    for role, content in turns:
        text = " ".join(str(content or "").split())
        if len(text) > _TURN_CHARS:
            text = text[:_TURN_CHARS].rstrip() + " …"
        speaker = "Trader" if role == "user" else "Assistant"
        lines.append(f"{speaker}: {text}")
    return "\n\n".join(lines)


def summarize_turns(
    settings: Settings, *, previous: str, turns: list[tuple[str, str]]
) -> str:
    """``previous`` extended with ``turns``; ``previous`` when there are none."""
    if not turns:
        return previous
    user = (
        f"Summary so far:\n{previous.strip() or '(none yet)'}\n\n"
        f"Turns since:\n{_render_turns(turns)}"
    )
    response = generate_reply(
        replace(settings, model=SUMMARY_MODEL),
        system_prompt=_SYSTEM,
        messages=[{"role": "user", "content": user}],
        max_tokens=400,
        reasoning_max_tokens=FAST_REASONING_MAX_COMPLETION_TOKENS,
        reasoning_effort="minimal",
    )
    return " ".join(str(response or "").split())[:MAX_SUMMARY_CHARS]


def fold_summary(
    store: Any, settings: Settings, session_id: str, *, summarize: Summarize = summarize_turns
) -> bool:
    """Fold every archived turn the summary does not include yet. Whether it wrote."""
    row = store.get_session(session_id)
    if row is None or row.archived_count <= row.summary_covers:
        return False
    archived = store.archived_turns(session_id, from_seq=row.summary_covers)
    if not archived:
        return False
    summary = summarize(
        settings,
        previous=row.summary,
        turns=[(turn["role"], turn["content"]) for turn in archived],
    )
    if not summary:
        return False
    return store.set_summary(
        session_id,
        summary=summary,
        covers=archived[-1]["seq"] + 1,
        expected_covers=row.summary_covers,
    )


def run_quietly(job: Callable[..., bool], *args: Any) -> None:
    """For a background task: a failed summary costs only the summary."""
    try:
        job(*args)
    except Exception:  # noqa: BLE001
        logger.warning("brainstorm %s failed", getattr(job, "__name__", job), exc_info=True)
