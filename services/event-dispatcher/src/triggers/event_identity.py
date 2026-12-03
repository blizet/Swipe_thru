"""Event identity and provider-clock helpers, shared by ingestion and dispatch.

These were defined inside ``blaxel/trigger-ingestion/src/dispatcher.py`` while one
service both received a NewsLiquid frame and dispatched the wake it produced. The
dispatcher derives the same answers from the frame now: the base event id it
forwards on, plus the per-agent delivery id and the latency attributes.

They live in ``app/`` because both Blaxel images ``COPY app`` whole, so one copy
here is one copy everywhere. Duplicating them per service would let the two event
id functions drift, and a drifted ``stable_event_id`` silently breaks dedupe
across the hop rather than failing loudly.

Everything here is pure: no clock reads except the explicit ``now_ms`` default,
no I/O, no environment.
"""
from __future__ import annotations

import hashlib
import math
import re
import time
from datetime import datetime
from typing import Any

NEWSLIQUID_EVENT_TIME_SOURCE = "newsliquid.createdAt"

_WS_RE = re.compile(r"\s+")
_CREATED_AT_SKEW_MS = 300_000
_PROVIDER_CREATED_AT_MAX_LEN = 128
_MS_THRESHOLD = 1_000_000_000_000
_NUMERIC_CREATED_AT_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def normalize_event_text(text: Any) -> str:
    """Lowercase + collapse whitespace for consecutive-event comparison."""
    return _WS_RE.sub(" ", str(text or "").strip().lower()).strip()


def _epoch_to_ms(value: float) -> int:
    if value < _MS_THRESHOLD:
        return int(value * 1000.0)
    return int(value)


def parse_iso_created_at_ms(text: str) -> int | None:
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return int(dt.timestamp() * 1000)


def provider_created_at_str(value: Any) -> str:
    """Bounded string of the vendor createdAt value; empty when absent."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float):
        if not math.isfinite(value):
            return ""
        text = str(int(value)) if value.is_integer() else str(value)
    elif isinstance(value, int):
        text = str(value)
    else:
        text = str(value).strip()
    return text[:_PROVIDER_CREATED_AT_MAX_LEN]


def parse_created_at_ms(value: Any, *, now_ms: int | None = None) -> int | None:
    """Parse NewsLiquid ``params.createdAt`` into epoch milliseconds.

    Accepts int/float, a numeric string (seconds if ``< 1e12``, else ms), or
    an offset-aware ISO-8601 string including ``Z``. Returns None for missing,
    non-finite, unparseable, non-positive, or future timestamps beyond a small
    clock-skew allowance. Old valid timestamps are kept — they are a latency
    signal, not clamped.
    """
    if value is None or isinstance(value, bool):
        return None
    parsed: int | None = None
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)) or float(value) <= 0:
            return None
        parsed = _epoch_to_ms(float(value))
    else:
        text = str(value).strip()
        if not text:
            return None
        if _NUMERIC_CREATED_AT_RE.fullmatch(text):
            try:
                numeric = float(text)
            except ValueError:
                return None
            if not math.isfinite(numeric) or numeric <= 0:
                return None
            parsed = _epoch_to_ms(numeric)
        else:
            parsed = parse_iso_created_at_ms(text)
    if parsed is None or parsed <= 0:
        return None
    clock = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    if parsed > clock + _CREATED_AT_SKEW_MS:
        return None
    return parsed


def event_time_span_attrs(
    *,
    provider_created_at_ms: int | None,
    wss_received_at: str | None = None,
    accept_at_ms: int | None = None,
) -> dict[str, Any]:
    """Low-cardinality NewsLiquid clock attributes for ingest spans."""
    attrs: dict[str, Any] = {
        "conduence.event_time_source": NEWSLIQUID_EVENT_TIME_SOURCE,
    }
    wss = str(wss_received_at or "").strip()
    if wss:
        attrs["conduence.wss_received_at"] = wss
        wss_ms = parse_iso_created_at_ms(wss)
        if wss_ms is not None:
            attrs["conduence.wss_received_at_ms"] = wss_ms
    if provider_created_at_ms is None:
        attrs["conduence.event_time_valid"] = False
        return attrs
    created_ms = int(provider_created_at_ms)
    attrs["conduence.provider_created_at_ms"] = created_ms
    attrs["conduence.event_time_valid"] = True
    if accept_at_ms is not None:
        attrs["conduence.newsliquid_event_to_wake_accept_ms"] = (
            int(accept_at_ms) - created_ms
        )
    return attrs


def stable_event_id(params: dict[str, Any], provider_strategy_id: int) -> str:
    """Base event id for one NewsLiquid trigger (shared across fan-out agents).

    Ingestors compute this and put it on the wire; the dispatcher must derive
    the identical value from the same params, so this function is the contract
    between the two sides, not an implementation detail of either.
    """
    raw = (
        str(params.get("id") or "")
        or f"{provider_strategy_id}:{params.get('createdAt') or ''}:{params.get('text') or ''}"
    )
    digest = hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:24]
    return f"nl-{provider_strategy_id}-{digest}"


def agent_delivery_event_id(base_event_id: str, agent_id: str) -> str:
    """Per-agent dedupe key for one-to-many fan-out."""
    aid = str(agent_id or "").strip() or "unknown"
    return f"{base_event_id}:{aid}"


def normalize_trigger_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """Map NewsLiquid vendor fields onto Conduence trigger fields.

    Conduence is trigger-only. NewsLiquid's WSS method is still
    ``strategy.triggered`` and nests provider meta under ``params.strategy`` /
    ``strategy_id`` — normalize once at the edge, then ignore those keys.

    Idempotent, which the dispatcher relies on: an ingest path normalizes before
    forwarding and the same normalization runs again on receipt, because a
    replayed or operator-injected payload can reach dispatch without passing
    through the first call.
    """
    if not isinstance(params, dict):
        return {}
    out = dict(params)
    strategy = out.get("strategy")
    trigger = out.get("trigger")
    if isinstance(strategy, dict) and strategy and not (
        isinstance(trigger, dict) and trigger
    ):
        out["trigger"] = strategy
    if out.get("trigger_id") in (None, "") and out.get("strategy_id") not in (None, ""):
        out["trigger_id"] = out["strategy_id"]
    return out


def provider_meta_from_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """Extract provider trigger metadata (after ``normalize_trigger_params``)."""
    normalized = normalize_trigger_params(params)
    raw = normalized.get("trigger")
    return dict(raw) if isinstance(raw, dict) else {}


def provider_strategy_id_from_params(params: dict[str, Any] | None) -> int:
    """Resolve NewsLiquid provider id from event params (trigger-only)."""
    normalized = normalize_trigger_params(params)
    meta = provider_meta_from_params(normalized)
    try:
        return int(meta.get("id") or normalized.get("trigger_id") or 0)
    except (TypeError, ValueError):
        return 0


__all__ = [
    "NEWSLIQUID_EVENT_TIME_SOURCE",
    "agent_delivery_event_id",
    "event_time_span_attrs",
    "normalize_event_text",
    "normalize_trigger_params",
    "parse_created_at_ms",
    "parse_iso_created_at_ms",
    "provider_created_at_str",
    "provider_meta_from_params",
    "provider_strategy_id_from_params",
    "stable_event_id",
]
