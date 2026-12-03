"""Worker-level live-trading arming — independent of any agent's trading_mode.

A live order requires BOTH:

1. This process is armed (``TRADING_ENV=live``; that one variable decides it).
2. The agent's own ``trading_mode == "live"`` and it is not paused.

Process-wide ``TRADING_MODE`` is intentionally not consulted. One worker hosts
paper and live agents at the same time.

Every agent wallet is a Polymarket Deposit Wallet (see docs/Arch/Control_plane.md) — there is no EOA-direct-trading fallback. Every
Deposit Wallet action (deploy, approvals, transfers) is gasless *only* when the
client is constructed with a Builder API key; without one the SDK raises deep
inside whichever call needed it first. ``builder_api_key()`` is the single
place that key is read, so ``TradingService._builder_key`` can fail closed
with one clear message instead of a raw SDK error surfacing mid-order.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any


class ConfigError(Exception):
    """Fail-closed configuration or arming failure."""


def _flag(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def normalize_trading_mode(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"live", "real", "production"}:
        return "live"
    return "paper"


def live_trading_armed() -> bool:
    return _flag("TRADING_ENV").lower() == "live"


def assert_live_armed() -> None:
    if not live_trading_armed():
        raise ConfigError(
            "Refusing LIVE execution. Require TRADING_ENV=live "
            f"(got TRADING_ENV={_flag('TRADING_ENV')!r})."
        )


def trading_kill_switch() -> bool:
    return _flag("TRADING_KILL_SWITCH").lower() in {"1", "true", "yes"}


def builder_api_key() -> Any | None:
    """The Polymarket Builder API key, or ``None`` if it is not configured.

    This is what makes every Deposit Wallet action gasless (deployment,
    trading approvals, transfers). ``key``, ``secret``, and ``passphrase``
    must all be set together — a partial set is treated as unset so a typo in
    one env var fails closed rather than authenticating with a broken key.
    """
    key = _flag("POLYMARKET_BUILDER_API_KEY")
    secret = _flag("POLYMARKET_BUILDER_API_SECRET")
    passphrase = _flag("POLYMARKET_BUILDER_API_PASSPHRASE")
    if not (key and secret and passphrase):
        return None
    from polymarket import BuilderApiKey

    return BuilderApiKey(key=key, secret=secret, passphrase=passphrase)


@dataclass(frozen=True)
class PrivyConfig:
    """Everything needed to drive Privy, or nothing at all."""

    app_id: str
    app_secret: str = field(repr=False)
    authorization_key: str = field(repr=False)
    owner_quorum_id: str

    def __repr__(self) -> str:
        return (
            f"PrivyConfig(app_id={self.app_id!r}, app_secret=<redacted>, "
            f"authorization_key=<redacted>, owner_quorum_id={self.owner_quorum_id!r})"
        )


def privy_config() -> PrivyConfig | None:
    """The Privy credentials, or ``None`` if Privy is not configured.

    All four must be set together. A partial set is treated as unset for the
    same reason ``builder_api_key`` does it: a typo in one variable should fail
    closed at provisioning time with one clear message, not surface later as a
    401 from Privy that names nothing.

    ``PRIVY_AUTHORIZATION_KEY`` is the P-256 private key whose public half is a
    member of ``PRIVY_OWNER_QUORUM_ID``. It is the only Conduence-held secret in
    the signing path, and it is deliberately not in the database.
    """
    app_id = _flag("PRIVY_APP_ID")
    app_secret = _flag("PRIVY_APP_SECRET")
    authorization_key = _flag("PRIVY_AUTHORIZATION_KEY")
    owner_quorum_id = _flag("PRIVY_OWNER_QUORUM_ID")
    if not (app_id and app_secret and authorization_key and owner_quorum_id):
        return None
    return PrivyConfig(
        app_id=app_id,
        app_secret=app_secret,
        authorization_key=authorization_key,
        owner_quorum_id=owner_quorum_id,
    )


def privy_timeout_s() -> float:
    """Timeout for one Privy call.

    Load-bearing: the signing call is a blocking sync request made from inside
    an async SDK method, and ``asyncio.wait_for`` cannot interrupt it. This is
    the only timeout that applies to it.
    """
    try:
        return max(1.0, float(_flag("PRIVY_TIMEOUT_S", "10") or 10))
    except ValueError:
        return 10.0


def session_shard_count() -> int:
    """How many dedicated event-loop threads carry Polymarket traffic.

    Every signature is a blocking synchronous call (see ``trading.session``),
    so a shard can only sign one order at a time. Wallets are pinned to a shard
    by hash, so this is the number of owners that can have an order in flight
    simultaneously. Floored at 1 — a zero would leave nothing to dispatch to —
    and capped at 32, past which the threads cost more than the parallelism
    buys against a single-worker control plane.
    """
    try:
        return max(1, min(32, int(float(_flag("TRADING_SESSION_SHARDS", "4") or 4))))
    except ValueError:
        return 4


def session_ttl_s() -> float:
    """How long a pooled Polymarket client is reused before being rebuilt.

    Rebuilding costs four round trips and one Privy signature, so a short TTL
    gives most of the per-order cost back. It is not zero because the client
    captures the Builder API key and CLOB credentials at construction, and a
    bounded lifetime is what makes a rotation take effect without a deploy.
    """
    try:
        return max(0.0, float(_flag("TRADING_SESSION_TTL_S", "300") or 300))
    except ValueError:
        return 300.0


def clob_timeout_s() -> float:
    try:
        return max(2.0, float(_flag("CLOB_SUBMIT_TIMEOUT_S", "12") or 12))
    except ValueError:
        return 12.0


def order_intent_ttl_s() -> float:
    """How long one order intent stays valid on the sandbox→control-plane hop.

    The sandbox transport stamps ``OrderRequest.expires_at`` with this when a
    decision leaves for the control plane; the control plane refuses an intent
    that arrives past it, because submitting it would execute a decision at a
    price the agent never saw. Clamped rather than trusted: a tiny value would
    expire intents mid-flight, and a garbage value must not take live trading
    down.
    """
    try:
        value = float(_flag("ORDER_INTENT_TTL_S", "120") or 120)
    except ValueError:
        return 120.0
    return max(5.0, min(3600.0, value))


def execution_intent_entry_max_age_s() -> float:
    """How old a queued intent may be before its entries are refused.

    The drain loop retries a failed intent until it succeeds, so an outage can
    leave a decision waiting far longer than the sandbox hop's
    ``order_intent_ttl_s``. An entry is a bet on the price the agent saw; past
    this age that price is stale and the entry is refused. Only entries expire:
    an exit or a cancel that waited is still worth sending, so those keep
    retrying. Clamped, so a garbage value cannot turn the check off.
    """
    try:
        value = float(_flag("EXECUTION_INTENT_ENTRY_MAX_AGE_S", "900") or 900)
    except ValueError:
        return 900.0
    return max(30.0, min(86400.0, value))


def execution_outcome_max_attempts() -> int:
    """How many times a drain pass tries to persist one intent's outcome before giving up."""
    try:
        value = int(float(_flag("EXECUTION_OUTCOME_MAX_ATTEMPTS", "5") or 5))
    except ValueError:
        return 5
    return max(1, min(20, value))


def market_cache_ttl_s() -> float:
    try:
        return max(1.0, float(_flag("MARKET_CACHE_TTL_SECONDS", "60") or 60))
    except ValueError:
        return 60.0


def max_slippage_bps() -> int:
    """Adverse-price ceiling for a taker order, in basis points."""
    from contracts.order_minimum import slippage_allowance_bps

    # The same parse rule the worker uses to price its venue-minimum floor.
    return slippage_allowance_bps(_flag("TRADING_MAX_SLIPPAGE_BPS"))
