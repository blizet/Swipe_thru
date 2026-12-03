"""Wake facts — turning a raw provider event into something an agent can read.

A wake arrives as a provider payload: a headline, a summary, and a ``raw`` blob
whose shape varies by source. This module normalises that into a flat set of
facts (``normalize_wake_facts``) and composes the run's goal from the agent's
mandate plus the event (``event_goal_text``).

Raw pass-through is a **denylist, not an allowlist**: unknown provider fields
survive, bounded in size, because the useful ones differ per source. Markup
blobs, binaries, fields already surfaced as primary, and anything shaped like a
credential get dropped. A provider that echoes its own request headers or an
API key into ``raw`` must not put that key in a prompt or the run ledger.
"""
from __future__ import annotations

import re
from typing import Any

from orchestrator.agent.config import WakeConfig

# Bounded raw pass-through.
RAW_FIELD_CHAR_CAP = 300
RAW_TOTAL_CHAR_BUDGET = 2_000

# Keys that are noise, or already covered by the primary wake fields.
_RAW_DENYLIST = frozenset(
    {
        "html",
        "html_body",
        "body_html",
        "content_html",
        "raw_html",
        "css",
        "script",
        "embedding",
        "embeddings",
        "vector",
        "vectors",
        "base64",
        "image",
        "images",
        "thumbnail",
        "thumbnails",
        "attachment",
        "attachments",
        "binary",
        "blob",
        # Already surfaced as primary wake / goal fields.
        "text",
        "title",
        "heading",
        "headline",
        "summary",
        "goal",
    }
)

# Key fragments that name a credential. Matched on the key with separators
# removed, so ``api_key``, ``apiKey`` and ``API-KEY`` all match. Deliberately not
# bare "token": a crypto event's ``token`` (the asset) is a useful fact.
_SECRET_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "apikey",
    "accesstoken",
    "refreshtoken",
    "authtoken",
    "idtoken",
    "bearer",
    "authorization",
    "cookie",
    "session",
    "privatekey",
    "credential",
    "mnemonic",
    "seedphrase",
)
_SECRET_VALUE_PREFIXES = ("bearer ", "basic ")


def is_secret_key(key: str) -> bool:
    """True when a raw field's name says it carries a credential."""
    squashed = "".join(ch for ch in str(key or "").lower() if ch.isalnum())
    return any(fragment in squashed for fragment in _SECRET_KEY_FRAGMENTS)


def is_secret_value(value: object) -> bool:
    """True for a value that is an HTTP credential whatever its key says."""
    return isinstance(value, str) and value.strip().lower().startswith(_SECRET_VALUE_PREFIXES)


_GENERIC_HEADLINES = frozenset({"news update", "trigger event", "new market"})

_WEAK_GOAL_OBJECTIVES = frozenset(
    {
        "trigger",
        "trigger event",
        "news",
        "news update",
        "research",
        "trade",
        "test",
        "testing",
    }
)


def _is_denied_raw_key(key: str) -> bool:
    k = str(key or "").strip().lower()
    if not k or k in _RAW_DENYLIST or is_secret_key(k):
        return True
    return any(tok in k for tok in ("html", "base64", "embedding", "thumbnail", "binary"))


def _coerce_raw_value(value: Any, *, char_cap: int = RAW_FIELD_CHAR_CAP) -> Any | None:
    """Keep scalars, short strings, and shallow containers; drop deep blobs."""
    if value is None:
        return None
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text or is_secret_value(text):
            return None
        if "<html" in text.lower() or (len(text) > char_cap and text.lstrip().startswith("<")):
            return None
        return text if len(text) <= char_cap else text[: char_cap - 1] + "…"
    if isinstance(value, list):
        items: list[Any] = []
        for item in value[:12]:
            if isinstance(item, (str, int, float, bool)) or item is None:
                coerced = _coerce_raw_value(item, char_cap=min(char_cap, 120))
                if coerced is not None:
                    items.append(coerced)
            elif isinstance(item, dict):
                nested = {
                    str(nk): _coerce_raw_value(nv, char_cap=min(char_cap, 80))
                    for nk, nv in list(item.items())[:6]
                    if not _is_denied_raw_key(str(nk))
                }
                nested = {k: v for k, v in nested.items() if v is not None}
                if nested:
                    items.append(nested)
        return items or None
    if isinstance(value, dict):
        nested = {
            str(nk): _coerce_raw_value(nv, char_cap=min(char_cap, 120))
            for nk, nv in list(value.items())[:12]
            if not _is_denied_raw_key(str(nk))
        }
        nested = {k: v for k, v in nested.items() if v is not None}
        return nested or None
    return None


def extract_bounded_raw_facts(
    raw: dict[str, Any] | None,
    *,
    field_cap: int = RAW_FIELD_CHAR_CAP,
    total_budget: int = RAW_TOTAL_CHAR_BUDGET,
) -> dict[str, Any]:
    """Provider raw fields, denylisted and size-bounded."""
    if not isinstance(raw, dict) or not raw:
        return {}
    out: dict[str, Any] = {}
    used = 0
    for key, value in list(raw.items())[:60]:
        k = str(key or "").strip()
        if not k or _is_denied_raw_key(k):
            continue
        coerced = _coerce_raw_value(value, char_cap=field_cap)
        if coerced in (None, "", [], {}):
            continue
        cost = len(k) + len(str(coerced))
        if used + cost > total_budget:
            break
        out[k] = coerced
        used += cost
    return out


def format_raw_digest(extra: dict[str, Any] | None, *, limit: int = 8) -> str:
    """One-line digest of structured wake fields, wallet/asset fields first."""
    if not isinstance(extra, dict) or not extra:
        return ""
    preferred = (
        "from",
        "to",
        "from_address",
        "to_address",
        "address",
        "wallet",
        "wallet_address",
        "asset",
        "symbol",
        "coin",
        "amount",
        "usd_value",
        "value",
        "tx_hash",
        "txid",
        "chain",
        "platform",
        "exchange",
    )
    bits: list[str] = []
    seen: set[str] = set()
    for key in preferred:
        val = extra.get(key)
        if key not in extra or val in (None, "", [], {}):
            continue
        bits.append(f"{key}={str(val)[:120]}")
        seen.add(key)
        if len(bits) >= limit:
            return "; ".join(bits)
    for key, val in extra.items():
        if key in seen or val in (None, "", [], {}):
            continue
        if isinstance(val, (dict, list)):
            continue
        bits.append(f"{key}={str(val)[:120]}")
        if len(bits) >= limit:
            break
    return "; ".join(bits)


def _extract_source_url(payload: dict[str, Any], raw: dict[str, Any]) -> str:
    for key in ("source_url", "url", "link", "article_url"):
        for bag in (payload, raw):
            val = str(bag.get(key) or "").strip()
            if val.startswith("http"):
                return val
    return ""


def _extract_tweet_id(payload: dict[str, Any], raw: dict[str, Any], url: str) -> str:
    for key in ("tweet_id", "tw_id", "status_id"):
        for bag in (payload, raw):
            val = str(bag.get(key) or "").strip()
            if val.isdigit():
                return val
    match = re.search(r"(?:twitter|x)\.com/[^/]+/status/(\d+)", url or "", re.I)
    return match.group(1) if match else ""


def normalize_wake_facts(
    *,
    event: Any | None,
    trigger: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Flatten one wake into the facts every loop step reads."""
    payload: dict[str, Any] = {}
    raw: dict[str, Any] = {}
    kind = event_id = source = ""
    if event is not None:
        kind = str(getattr(event, "kind", "") or "")
        event_id = str(getattr(event, "event_id", "") or "")
        source = str(getattr(event, "source", "") or "")
        candidate = getattr(event, "payload", {}) or {}
        payload = candidate if isinstance(candidate, dict) else {}
        raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
    trigger = trigger if isinstance(trigger, dict) else {}

    url = _extract_source_url(payload, raw)
    headline = str(payload.get("headline") or payload.get("summary") or "").strip()
    summary = str(payload.get("summary") or "").strip()
    if summary == headline:
        summary = ""
    provider_ts = str(
        payload.get("published_at")
        or payload.get("created_at")
        or payload.get("createdAt")
        or raw.get("created_at")
        or raw.get("createdAt")
        or raw.get("timestamp")
        or ""
    ).strip()

    extra = extract_bounded_raw_facts(raw)
    if not extra:
        # Some providers hoist their fields to the top level instead of raw.
        hoist = {
            k: v
            for k, v in payload.items()
            if k
            not in {
                "headline",
                "summary",
                "raw",
                "trigger_id",
                "local_trigger_id",
                "trigger_policy",
                "goal",
                "message",
            }
        }
        extra = extract_bounded_raw_facts(hoist)

    return {
        "kind": kind,
        "event_id": event_id,
        "source": source or str(payload.get("source") or ""),
        "trigger_id": str(
            trigger.get("trigger_id")
            or payload.get("local_trigger_id")
            or payload.get("trigger_id")
            or ""
        ),
        "headline": headline[:500],
        "summary": summary[:800],
        "source_url": url[:400],
        "tweet_id": _extract_tweet_id(payload, raw, url),
        "provider_ts": provider_ts[:64],
        "extra_facts": extra,
        "trigger_policy": {
            "agent_status": trigger.get("agent_status"),
            "enabled_capabilities": trigger.get("enabled_capabilities"),
            "thesis_text": trigger.get("thesis_text"),
            "min_edge": trigger.get("min_edge"),
            "entry_confidence_threshold": trigger.get("entry_confidence_threshold"),
            "topic_filters": trigger.get("topic_filters") or trigger.get("market_filters"),
        }
        if trigger
        else {},
    }


def is_weak_goal(goal: str) -> bool:
    """True when a goal's objective is a placeholder rather than a real mandate."""
    text = str(goal or "").strip()
    if not text:
        return False
    objective = text
    if text.startswith("Agent objective:\n"):
        objective = text.split("\n\nIncoming event", maxsplit=1)[0].removeprefix(
            "Agent objective:\n"
        )
    normalized = re.sub(r"\s+", " ", objective.strip().lower())
    if normalized in _WEAK_GOAL_OBJECTIVES:
        return True
    # A single opaque alphanumeric token is a generated value, not an objective.
    return bool(re.fullmatch(r"(?=.*[a-z])(?=.*\d)[a-z0-9_-]{6,}", normalized))


def _payload_event_text(payload: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = str(payload.get(key) or "").strip()
        if value and value.lower() not in _GENERIC_HEADLINES:
            return value
    return ""


def event_goal_text(event: Any, config: WakeConfig) -> str:
    """Compose the run's goal: the agent's mandate, plus the concrete event.

    ``payload.goal`` is deliberately ignored — a dispatcher's trigger wrapper is
    not an agent objective. The wake stays separately available as evidence.
    """
    mandate = str(getattr(config, "user_prompt", "") or "").strip()
    if not mandate:
        return ""
    payload = getattr(event, "payload", {}) or {}
    if not isinstance(payload, dict):
        payload = {}
    kind = str(getattr(event, "kind", "") or "")
    if kind == "user_interaction":
        event_text = str(payload.get("message") or "").strip()
    elif kind == "new_market":
        event_text = _payload_event_text(payload, "title", "headline", "summary")
    elif kind == "graph_update":
        event_text = _payload_event_text(
            payload, "headline", "summary", "message", "diff", "change"
        )
    elif kind in {"news", "trigger"}:
        event_text = _payload_event_text(payload, "headline", "summary")
    else:
        event_text = _payload_event_text(payload, "headline", "summary", "message")
    if not event_text:
        return ""
    raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
    digest = format_raw_digest(extract_bounded_raw_facts(raw))
    if digest:
        event_text = f"{event_text}\nPayload: {digest}"
    return f"Agent objective:\n{mandate}\n\nIncoming event ({kind or 'unknown'}):\n{event_text}"
