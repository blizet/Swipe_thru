"""The CP a signed-out visitor may spend, enforced in Postgres.

A turn is charged to up to four buckets at once and refused when any is spent:
the guest cookie, the visitor's network + browser, the visitor's network, and
everyone today. Holding CP before the model runs is what stops parallel tabs
from each seeing the full balance; settling replaces the hold with what the
turn measured. The SQL is ``supabase/migrations/20261124000001_guest_cp_budget.sql``.

Unlike account billing this fails closed: with no database there is no limit,
so there is no guest turn either.
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from billing.rates import (
    MILLICP_PER_CP,
    OUTPUT_TOKENS_PER_CP,
    millicp_for_tokens,
    millicp_to_cp,
)
from chat.brainstorm.tool_registry import BRAINSTORM_TOOLS
from chat.guest_access import GUEST_COOKIE_MAX_AGE, GuestIdentity, env_count
from core import http_pool, utc_clock

logger = logging.getLogger(__name__)

_DEFAULT_LIMIT_CP = 5
#: One network, whatever its browsers and cookies: an office or a carrier shares
#: it, a script does not get past it by changing a header.
_DEFAULT_NETWORK_LIMIT_CP = 25
#: All guests together. The ceiling on what guests can cost in a day however
#: many cookies and networks they use: 2,000 CP is $10.
_DEFAULT_DAILY_LIMIT_CP = 2_000
_DEVICE_WINDOW = timedelta(days=30)
_NETWORK_WINDOW = timedelta(days=1)
#: Keyed by date, so it only has to outlive its day.
_DAY_WINDOW = timedelta(days=2)

#: The most one turn may cost.
TURN_MAX_MILLICP = 2_500
#: A turn does not start with less left than this. The reply's reasoning is
#: part of its output budget and a measured turn reasons for 200-300 tokens, so
#: this leaves room for the prompt and for a reply that is not cut off.
TURN_MIN_MILLICP = 1_800
#: The least output, hidden reasoning included, a reply is given.
MIN_REPLY_TOKENS = 700
#: The longest message a guest may send, in estimated tokens.
MESSAGE_MAX_TOKENS = 1_500
#: A hold nobody settles by then is charged in full. Longer than any turn.
_HOLD_SECONDS = 900
_TIMEOUT_S = 10.0
#: Sending a settle again is safe, so a dropped connection does not cost the hold.
_SETTLE_ATTEMPTS = 3
_RETRY_PAUSE_S = 0.4

#: A web search (Exa) costs about half the allowance, so guests are answered from
#: news, X (profiles, posts and topic search) and market data.
WITHHELD_TOOLS: frozenset[str] = frozenset(
    tool.name for tool in BRAINSTORM_TOOLS if tool.family == "web"
)

BUSY = "busy"
EVERYONE = "everyone"
NETWORK = "network"


class GuestBudgetUnavailable(RuntimeError):
    """The budget could not be read or written, so no turn may run."""


@dataclass(frozen=True)
class GuestHold:
    hold_id: str
    granted_millicp: int


@dataclass(frozen=True)
class GuestRefusal:
    """``reason``: ``busy`` (this visitor's own turn is still running), or the
    bucket that is spent. ``transient``: the bucket is shared and only other
    visitors' turns still running keep it from having room."""

    reason: str
    transient: bool = False


def limit_cp() -> int:
    return env_count("GUEST_CP_LIMIT", _DEFAULT_LIMIT_CP)


def _buckets(identity: GuestIdentity) -> list[dict[str, Any]]:
    cap = limit_cp() * MILLICP_PER_CP
    network_cap = env_count("GUEST_NETWORK_CP_LIMIT", _DEFAULT_NETWORK_LIMIT_CP) * MILLICP_PER_CP
    daily = env_count("GUEST_DAILY_CP_LIMIT", _DEFAULT_DAILY_LIMIT_CP) * MILLICP_PER_CP
    today = utc_clock.utc_now().date().isoformat()

    def bucket(name: str, key: str, cap_millicp: int, window: timedelta) -> dict[str, Any]:
        return {
            "name": name,
            "key": f"{name}:{key}",
            "cap_millicp": cap_millicp,
            "window_seconds": int(window.total_seconds()),
        }

    buckets = [bucket("guest", identity.cookie_id, cap, GUEST_COOKIE_MAX_AGE)]
    if identity.device_key:
        buckets.append(bucket("device", identity.device_key, cap, _DEVICE_WINDOW))
    if identity.network_key:
        buckets.append(bucket(NETWORK, identity.network_key, network_cap, _NETWORK_WINDOW))
    buckets.append(bucket(EVERYONE, today, daily, _DAY_WINDOW))
    return buckets


def _rpc(name: str, payload: dict[str, Any]) -> Any:
    url = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not url or not service_key:
        raise GuestBudgetUnavailable("Supabase is not configured")
    try:
        response = http_pool.post(
            f"{url}/rest/v1/rpc/{name}",
            headers={
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=_TIMEOUT_S,
            # Every guest function takes the same request twice without harm
            # (a hold is keyed by its id), so a stale socket is retried.
            idempotent=True,
        )
        response.raise_for_status()
        return response.json()
    except Exception as exc:  # noqa: BLE001 - every failure means the same thing here
        raise GuestBudgetUnavailable(f"{name} failed: {exc}") from exc


def hold(identity: GuestIdentity) -> GuestHold | GuestRefusal:
    """Reserve this turn's CP on every bucket, or say why it may not run."""
    hold_id = str(uuid.uuid4())
    result = _rpc(
        "guest_cp_hold",
        {
            "p_hold_id": hold_id,
            "p_buckets": _buckets(identity),
            "p_want_millicp": TURN_MAX_MILLICP,
            "p_min_millicp": TURN_MIN_MILLICP,
            "p_hold_seconds": _HOLD_SECONDS,
        },
    )
    if not isinstance(result, dict):
        raise GuestBudgetUnavailable("guest_cp_hold returned no result")
    granted = int(result.get("granted_millicp") or 0)
    if granted > 0:
        return GuestHold(hold_id=hold_id, granted_millicp=granted)
    if result.get("busy"):
        return GuestRefusal(BUSY)
    return GuestRefusal(
        str(result.get("refused") or "guest"), transient=bool(result.get("transient"))
    )


def settle(held: GuestHold, *, millicp: int, usage: dict[str, Any]) -> dict[str, Any]:
    """Charge what the turn cost. Returns the visitor's balance, for the page."""
    payload = {
        "p_hold_id": held.hold_id,
        "p_actual_millicp": max(0, int(millicp)),
        "p_usage": usage,
    }
    for attempt in range(1, _SETTLE_ATTEMPTS + 1):
        try:
            result = _rpc("guest_cp_settle", payload)
            break
        except GuestBudgetUnavailable:
            if attempt == _SETTLE_ATTEMPTS:
                raise
            time.sleep(_RETRY_PAUSE_S * attempt)
    if not isinstance(result, dict):
        raise GuestBudgetUnavailable("guest_cp_settle found no hold")
    return balance_payload(int(result.get("remaining_millicp") or 0))


def balance(identity: GuestIdentity) -> dict[str, Any]:
    return balance_payload(
        int(_rpc("guest_cp_remaining", {"p_buckets": _buckets(identity)}) or 0)
    )


def balance_payload(remaining_millicp: int) -> dict[str, Any]:
    return {
        "remaining_cp": millicp_to_cp(remaining_millicp),
        "limit_cp": limit_cp(),
        # Too little left to start another turn counts as spent.
        "exhausted": remaining_millicp < TURN_MIN_MILLICP,
    }


# ---------------------------------------------------------------------------
# Fitting a reply inside the hold
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """An estimate that stays above the real count for what a guest can send.

    English runs near four characters a token, so three is safe. Scripts such as
    Chinese or Japanese run a token or more a character, and emoji several, so
    those are priced by the character, not by the byte or by an English ratio.
    """
    if text.isascii():
        return len(text) // 3 + 1
    ascii_chars = sum(1 for char in text if ord(char) < 128)
    astral = sum(1 for char in text if ord(char) > 0xFFFF)
    other = len(text) - ascii_chars - astral
    return ascii_chars // 3 + other * 2 + astral * 4 + 1


def message_too_large(text: str) -> bool:
    return estimate_tokens(text) > MESSAGE_MAX_TOKENS


_BLOCK_OPEN, _BLOCK_CLOSE = "<live_data>", "</live_data>"


def _shorter(live: str) -> str:
    """Three quarters of ``live``, cut at the end of a line, never mid-row."""
    cut = live[: len(live) * 3 // 4]
    return cut[: cut.rfind("\n")] if len(live) > 400 and "\n" in cut else ""


def _closed(live: str) -> str:
    """``live`` with the blocks its cut left open closed, and nothing else added."""
    unclosed = live.count(_BLOCK_OPEN) - live.count(_BLOCK_CLOSE)
    if unclosed <= 0:
        return live
    return live.rstrip() + "\n[the rest was left out to fit]" + f"\n{_BLOCK_CLOSE}" * unclosed


@dataclass(frozen=True)
class FittedReply:
    history: list[dict[str, str]]
    tool_context: str
    output_cap: int


def fit_reply(
    *,
    left_millicp: int,
    fixed_tokens: int,
    history: list[dict[str, str]],
    tool_context: str,
) -> FittedReply | None:
    """Trim the prompt until it and a reply of ``MIN_REPLY_TOKENS`` fit in
    ``left_millicp``, and cap the output at the rest. ``None`` when even the bare
    prompt does not fit.

    Oldest turns go first, then the tail of the live data.
    """
    turns = list(history)
    live = tool_context

    def rendered() -> str:
        return live if live == tool_context else _closed(live)

    def output_room() -> int:
        """Output tokens the CP left after the prompt would buy."""
        tokens = (
            fixed_tokens
            + estimate_tokens(rendered())
            + sum(estimate_tokens(turn.get("content") or "") for turn in turns)
        )
        left = left_millicp - millicp_for_tokens(input_tokens=tokens)
        return left * OUTPUT_TOKENS_PER_CP // MILLICP_PER_CP

    while turns and output_room() < MIN_REPLY_TOKENS:
        turns.pop(0)
        # A window that opens on a reply reads as the assistant speaking first.
        while turns and turns[0].get("role") == "assistant":
            turns.pop(0)
    while live and output_room() < MIN_REPLY_TOKENS:
        live = _shorter(live)
    room = output_room()
    if room < MIN_REPLY_TOKENS:
        return None
    return FittedReply(history=turns, tool_context=rendered(), output_cap=room)
