"""UTC time context for LLM agents.

Every chat, voice, orchestrator, and sandbox agent should reason about
"now", "today", and relative horizons against the same UTC clock. Callers
inject the block via ``append_utc_time_context`` (used automatically by
``llm.generate_reply`` and voice system prompts).
"""
from __future__ import annotations

from datetime import datetime, timezone

_UTC_MARKER = "<current_utc_time>"


def utc_now() -> datetime:
    """Current instant in UTC."""
    return datetime.now(timezone.utc)


def format_utc_timestamp(when: datetime | None = None) -> str:
    """ISO-8601 UTC timestamp with Z suffix."""
    instant = when or utc_now()
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    else:
        instant = instant.astimezone(timezone.utc)
    return instant.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_time_context_block(when: datetime | None = None) -> str:
    """Prompt block agents use for temporal reasoning."""
    instant = when or utc_now()
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    else:
        instant = instant.astimezone(timezone.utc)
    iso = format_utc_timestamp(instant)
    human = instant.strftime("%A, %B %-d, %Y, %H:%M") if _supports_dash_day() else instant.strftime("%A, %B %d, %Y, %H:%M")
    return (
        f"{_UTC_MARKER}\n"
        f"Current UTC time: {iso} ({human} UTC).\n"
        "Interpret relative time references (now, today, this week, recently) "
        "against this UTC clock.\n"
        f"{_UTC_MARKER}"
    )


def _supports_dash_day() -> bool:
    try:
        datetime(2000, 1, 1, tzinfo=timezone.utc).strftime("%-d")
        return True
    except ValueError:
        return False


def has_utc_time_context(prompt: str) -> bool:
    return _UTC_MARKER in (prompt or "")


def append_utc_time_context(prompt: str, *, when: datetime | None = None) -> str:
    """Append the UTC block once; no-op when already present."""
    base = (prompt or "").strip()
    if not base or has_utc_time_context(base):
        return base
    block = utc_time_context_block(when)
    return f"{base}\n\n{block}"
