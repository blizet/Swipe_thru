"""Deterministic temporal evaluation for graph objects, rules, and triggers.

Also parses relative-duration directives ("after 5 hours", "in 2 days") into
absolute UTC timestamps for Zep graph facts/edges. Only engaged when a request
actually names a duration. Callers must treat ``parse_relative_directive``
returning ``None`` as "no time factor" and skip resolution entirely, falling
back to plain Zep behavior (server-assigned ``created_at``, no
``valid_at``/``invalid_at``/``expired_at``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from contracts.runtime.time import TimeCapability


def parse_utc(value: Any) -> datetime | None:
    """Parse ISO-8601 / epoch into timezone-aware UTC. Invalid → None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        # Heuristic: ms vs s
        ts = float(value)
        if ts > 1e12:
            ts = ts / 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


@dataclass(frozen=True)
class TemporalEvaluation:
    state: str
    explanation: str
    valid_from: str | None = None
    invalid_from: str | None = None
    expires_at: str | None = None
    created_at: str | None = None
    as_of: str = ""

    @property
    def is_active(self) -> bool:
        return self.state == "active"

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "explanation": self.explanation,
            "valid_from": self.valid_from,
            "invalid_from": self.invalid_from,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
            "as_of": self.as_of,
            "is_active": self.is_active,
        }


class TemporalEvaluator:
    """Classify temporal validity. Precedence: invalid_from > expires_at > valid_from."""

    def __init__(self, time_cap: TimeCapability) -> None:
        self._now = time_cap.utc_now
        self._as_of = time_cap.iso

    def evaluate(
        self,
        *,
        created_at: Any = None,
        valid_from: Any = None,
        invalid_from: Any = None,
        expires_at: Any = None,
        label: str = "object",
    ) -> TemporalEvaluation:
        created = parse_utc(created_at)
        vf = parse_utc(valid_from)
        inv = parse_utc(invalid_from)
        exp = parse_utc(expires_at)

        def _fmt(dt: datetime | None) -> str | None:
            if dt is None:
                return None
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        # Explicit invalidation wins.
        if inv is not None and self._now >= inv:
            return TemporalEvaluation(
                state="invalid",
                explanation=f"{label} invalidated at {_fmt(inv)}",
                valid_from=_fmt(vf),
                invalid_from=_fmt(inv),
                expires_at=_fmt(exp),
                created_at=_fmt(created),
                as_of=self._as_of,
            )

        if exp is not None and self._now >= exp:
            return TemporalEvaluation(
                state="expired",
                explanation=f"{label} expired at {_fmt(exp)}",
                valid_from=_fmt(vf),
                invalid_from=_fmt(inv),
                expires_at=_fmt(exp),
                created_at=_fmt(created),
                as_of=self._as_of,
            )

        if vf is not None and self._now < vf:
            # Distinguish near-future schedule vs not yet active.
            return TemporalEvaluation(
                state="scheduled_for_future_activation"
                if (vf - self._now).total_seconds() <= 86400 * 30
                else "not_yet_active",
                explanation=f"{label} activates at {_fmt(vf)}",
                valid_from=_fmt(vf),
                invalid_from=_fmt(inv),
                expires_at=_fmt(exp),
                created_at=_fmt(created),
                as_of=self._as_of,
            )

        # Missing temporal fields → treat as active (open-ended).
        return TemporalEvaluation(
            state="active",
            explanation=f"{label} is active as of {self._as_of}",
            valid_from=_fmt(vf),
            invalid_from=_fmt(inv),
            expires_at=_fmt(exp),
            created_at=_fmt(created),
            as_of=self._as_of,
        )

    def evaluate_mapping(self, obj: dict[str, Any], *, label: str = "object") -> TemporalEvaluation:
        attrs = obj.get("attributes") if isinstance(obj.get("attributes"), dict) else {}
        return self.evaluate(
            created_at=obj.get("created_at") or attrs.get("created_at"),
            valid_from=obj.get("valid_from") or attrs.get("valid_from") or attrs.get("effective_at"),
            invalid_from=obj.get("invalid_from") or attrs.get("invalid_from"),
            expires_at=obj.get("expires_at") or attrs.get("expires_at"),
            label=label,
        )


_UNIT_SECONDS = {
    "second": 1, "seconds": 1, "sec": 1, "secs": 1,
    "minute": 60, "minutes": 60, "min": 60, "mins": 60,
    "hour": 3600, "hours": 3600, "hr": 3600, "hrs": 3600,
    "day": 86400, "days": 86400,
    "week": 604800, "weeks": 604800,
}

_ACTIVATE_WORDS = ("effect", "active", "activate", "start", "begin", "resume", "enable")
_DEACTIVATE_WORDS = (
    "stop", "ban", "disable", "expire", "expires", "expired",
    "end", "pause", "deactivate", "invalid", "kill", "cancel",
)

_UNIT_PATTERN = "|".join(sorted(_UNIT_SECONDS, key=len, reverse=True))
_WORD_AMOUNTS = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
}
_WORD_AMOUNT_PATTERN = "|".join(sorted(_WORD_AMOUNTS, key=len, reverse=True))
_DURATION_RE = re.compile(
    rf"\b(?P<trigger>after|in|for)\s+(?:the\s+next\s+)?"
    rf"(?P<amount>\d+(?:\.\d+)?|{_WORD_AMOUNT_PATTERN})\s+"
    rf"(?P<unit>{_UNIT_PATTERN})\b",
    re.IGNORECASE,
)

_CONTEXT_WINDOW = 40


def _parse_duration_amount(raw: str) -> float:
    text = str(raw or "").strip().lower()
    if text in _WORD_AMOUNTS:
        return float(_WORD_AMOUNTS[text])
    return float(text)


@dataclass(frozen=True)
class TemporalDirective:
    """A parsed intent: activate and/or deactivate some number of seconds from now."""

    activate_after: timedelta | None = None
    deactivate_after: timedelta | None = None

    @property
    def is_empty(self) -> bool:
        return self.activate_after is None and self.deactivate_after is None


@dataclass(frozen=True)
class ResolvedTimes:
    """Absolute UTC ISO-8601 timestamps ready to forward to Zep."""

    created_at: str
    valid_at: str | None
    invalid_at: str | None
    expired_at: str | None


def parse_relative_directive(text: str) -> TemporalDirective | None:
    """Parse phrases like "stop this after 5 hours" / "come into effect after 5 hours".

    Returns ``None`` when no duration phrase is present — this is the expected
    result for the vast majority of facts, not an error.
    """
    if not text:
        return None
    matches = list(_DURATION_RE.finditer(text))
    if not matches:
        return None

    lowered = text.lower()
    activate_after: timedelta | None = None
    deactivate_after: timedelta | None = None
    prev_end = 0

    for match in matches:
        amount = _parse_duration_amount(match.group("amount"))
        unit = match.group("unit").lower()
        delta = timedelta(seconds=amount * _UNIT_SECONDS[unit])

        # Scope context to text since the previous duration mention (capped
        # to a lookback window) so an earlier clause's verb — e.g. "start"
        # in "start this in 2 hours and ban it after 7 hours" — doesn't leak
        # into a later, unrelated duration's context.
        window_start = max(prev_end, match.start() - _CONTEXT_WINDOW)
        context = lowered[window_start:match.start()]
        side = _nearest_keyword_side(context)
        # Single ambiguous duration with no nearby verb: use the trigger word
        # as the tie-breaker. "for N days" is a validity window (deactivate);
        # bare "after N hours" / "in N hours" means start later (activate).
        # Explicit keywords still win regardless of trigger.
        if side is None and len(matches) == 1:
            trigger = match.group("trigger").lower()
            side = "deactivate" if trigger == "for" else "activate"

        if side == "deactivate":
            deactivate_after = delta
        elif side == "activate":
            activate_after = delta

        prev_end = match.end()

    if activate_after is None and deactivate_after is None:
        return None
    return TemporalDirective(activate_after=activate_after, deactivate_after=deactivate_after)


def _nearest_keyword_side(context: str) -> str | None:
    """Which directive keyword last appears in `context`, favoring the closer one."""
    last_deactivate = max((context.rfind(word) for word in _DEACTIVATE_WORDS), default=-1)
    last_activate = max((context.rfind(word) for word in _ACTIVATE_WORDS), default=-1)
    if last_deactivate == -1 and last_activate == -1:
        return None
    if last_deactivate > last_activate:
        return "deactivate"
    if last_activate > last_deactivate:
        return "activate"
    return None


def directive_from_hours(
    *,
    activate_in_hours: float | None = None,
    deactivate_in_hours: float | None = None,
) -> TemporalDirective | None:
    """Build a directive from explicit hour counts (structured API input, no NL parsing)."""
    activate_after = timedelta(hours=activate_in_hours) if activate_in_hours is not None else None
    deactivate_after = timedelta(hours=deactivate_in_hours) if deactivate_in_hours is not None else None
    if activate_after is None and deactivate_after is None:
        return None
    return TemporalDirective(activate_after=activate_after, deactivate_after=deactivate_after)


def resolve(directive: TemporalDirective, time_cap: TimeCapability | None = None) -> ResolvedTimes:
    """Resolve a directive to absolute UTC timestamps.

    ``created_at`` is always "now" — a directive only ever shifts when the
    fact becomes valid/invalid, never when it was authored. ``expired_at``
    mirrors ``invalid_at`` for user-driven deactivation directives.
    """
    time_cap = time_cap or TimeCapability.capture()
    now = time_cap.utc_now

    valid_at = None
    invalid_at = None
    expired_at = None

    if directive.activate_after is not None:
        valid_at = TimeCapability(utc_now=now + directive.activate_after).iso
    if directive.deactivate_after is not None:
        invalid_at = TimeCapability(utc_now=now + directive.deactivate_after).iso
        expired_at = invalid_at

    return ResolvedTimes(
        created_at=time_cap.iso,
        valid_at=valid_at,
        invalid_at=invalid_at,
        expired_at=expired_at,
    )
