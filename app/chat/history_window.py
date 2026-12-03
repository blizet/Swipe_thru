"""
Conversation-history windowing for reply LLMs.

Two policies:

- Shape mode: 12 messages (6 exchanges), with a concave recency weight.
  Recent turns keep full content; older turns are truncated in proportion to
  their weight, so the model's attention naturally concentrates on recent
  exchanges while a compressed tail preserves continuity. Everything older
  than ~6 exchanges is already covered by the Zep graph context injected in
  the system prompt.

- Brainstorm mode: 15 messages, no truncation, the same cap the session store
  keeps. Turns that leave the store's window are folded into the session's
  summary, which the prompt carries ahead of this window.

The current user message is never in this window — it is appended verbatim by
the caller.
"""
from __future__ import annotations

from typing import Any, Iterable, Sequence

SHAPE_HISTORY_MESSAGES = 12
SHAPE_WEIGHT_FLOOR = 0.30
SHAPE_DECAY_EXPONENT = 2.0
SHAPE_MIN_KEEP_CHARS = 60

BRAINSTORM_HISTORY_MESSAGES = 15


def _clean_turns(history: Iterable[dict[str, str]] | None) -> list[dict[str, str]]:
    if not history:
        return []
    cleaned: list[dict[str, str]] = []
    for turn in history:
        role = turn.get("role")
        content = str(turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            cleaned.append({"role": role, "content": content})
    return cleaned


def shape_recency_weight(
    distance_from_current: int,
    *,
    window_size: int = SHAPE_HISTORY_MESSAGES,
    floor: float = SHAPE_WEIGHT_FLOOR,
    exponent: float = SHAPE_DECAY_EXPONENT,
) -> float:
    """Weight for a message at ``distance`` steps back (0 = most recent prior).

    Curve: ``w(d) = 1 - (1 - floor) * (d / (N-1)) ** exponent``. Concave from
    1.0 near the top to ``floor`` at the tail; flat for the last few
    exchanges, steeper as the window ages out.
    """
    if window_size <= 1:
        return 1.0
    distance = max(0, min(distance_from_current, window_size - 1))
    ratio = distance / (window_size - 1)
    weight = 1.0 - (1.0 - floor) * (ratio**exponent)
    return max(floor, min(1.0, weight))


def _truncate_to_weight(content: str, weight: float, *, floor_chars: int) -> str:
    """Truncate to ``weight * len(content)`` chars, on a word boundary, with a floor.

    Short messages (already at or below the floor) are kept whole. Longer
    messages get a head-only cut with an ellipsis, because the topic
    ("I think X because Y") almost always leads in Shape-mode turns.
    """
    stripped = content.strip()
    length = len(stripped)
    if length == 0:
        return stripped

    target = max(floor_chars, int(round(weight * length)))
    if target >= length:
        return stripped

    cut = stripped[:target]
    space = cut.rfind(" ")
    if space >= floor_chars:
        cut = cut[:space]
    return cut.rstrip(" ,;:.-") + "…"


def trim_shape_history(
    history: Sequence[dict[str, str]] | None,
    *,
    window_size: int = SHAPE_HISTORY_MESSAGES,
    floor: float = SHAPE_WEIGHT_FLOOR,
    exponent: float = SHAPE_DECAY_EXPONENT,
    floor_chars: int = SHAPE_MIN_KEEP_CHARS,
) -> list[dict[str, str]]:
    """Return the last ``window_size`` messages with recency-weighted truncation."""
    turns = _clean_turns(history)[-window_size:]
    total = len(turns)
    weighted: list[dict[str, str]] = []
    for idx, turn in enumerate(turns):
        distance = (total - 1) - idx
        weight = shape_recency_weight(
            distance, window_size=window_size, floor=floor, exponent=exponent
        )
        weighted.append(
            {
                "role": turn["role"],
                "content": _truncate_to_weight(
                    turn["content"], weight, floor_chars=floor_chars
                ),
            }
        )
    return weighted


def brainstorm_window_stats(
    history: Sequence[dict[str, str]] | None,
    *,
    window_size: int = BRAINSTORM_HISTORY_MESSAGES,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Last ``window_size`` messages plus sliding-window telemetry.

    A window that would open on a reply drops it: an answer without the
    question it answered reads as the assistant speaking first.
    """
    cleaned = _clean_turns(history)
    windowed = cleaned[-window_size:]
    if len(windowed) < len(cleaned) and windowed and windowed[0]["role"] == "assistant":
        windowed = windowed[1:]
    dropped = max(0, len(cleaned) - len(windowed))
    return windowed, {
        "history_window": "sliding" if dropped else "within",
        "dropped_history_messages": dropped,
        "retained_message_count": len(windowed),
    }


def trim_brainstorm_history(
    history: Sequence[dict[str, str]] | None,
    *,
    window_size: int = BRAINSTORM_HISTORY_MESSAGES,
) -> list[dict[str, str]]:
    """Return the last ``window_size`` messages with full content preserved."""
    windowed, _stats = brainstorm_window_stats(history, window_size=window_size)
    return windowed
