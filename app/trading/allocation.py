"""Sharing one wallet between all of a user's agents, without over-committing it.

Every agent an owner runs signs against the same wallet (the Polymarket
Deposit Wallet), so ``scoring_policy.starting_capital_usd`` stops being a
notional paper number and becomes a claim on real money. Two invariants make
that safe, and neither existed while wallets were per-agent.

**Solvency.** The live agents' allocations must not exceed the wallet balance.
Without it, three agents each "allocated" $500 against a $600 balance each pass
their own stake cap and then fail at the venue with an opaque error.

**Reservation.** Solvency alone is not enough: Polymarket sizes an order against
the *whole* wallet balance minus all open orders and knows nothing of per-agent
allocations. Two agents can each sit inside their allocation while their open
orders jointly exceed the balance, and the second to fill gets a balance
rejection at the worst possible moment. So a submitted order reserves its
notional against the shared pool until it fills, cancels, or is rejected.

**One live agent per condition.** The wallet is shared, and the venue knows it
only per condition: a redemption claims every token the wallet holds in that
condition, and the wallet snapshot that confirms fills cannot tell two agents'
inventory apart. Two agents in the same condition would claim, and confirm,
each other's shares. Keyed on ``condition_id`` rather than token id because one
condition covers both the YES and NO tokens, so this also forbids two of a
user's agents taking opposite sides of the same market.

Reservations are process-local, guarded by a per-wallet lock. That is correct
for this topology — one control-plane process holds every key and every sandbox
proxies its orders through it (``trading/executor.py``) — and it is the
assumption to revisit before running two API replicas. The ledger below is where
a durable table would slot in.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()

#: How long an in-flight hold may live before it is treated as orphaned.
#: A wake that dies between the reservation and the row write (sandbox crash,
#: stall-watchdog ``os._exit``, a delivery that never lands) leaves a hold that
#: nothing else will ever supersede, because ``release`` is only reachable from
#: ``execute_order``. Without a bound those accumulate for the process lifetime
#: and silently shrink the pool.
_HOLD_TTL_DEFAULT_S = 1800.0


def _hold_ttl_s() -> float:
    try:
        value = float(os.getenv("TRADING_HOLD_TTL_S") or _HOLD_TTL_DEFAULT_S)
    except ValueError:
        return _HOLD_TTL_DEFAULT_S
    return value if value > 0 else _HOLD_TTL_DEFAULT_S

#: ``live_order_status`` values where an order is out but the pUSD has not left
#: the wallet yet, so the balance still counts money that is already committed.
#: Once a position is ``matched`` the collateral really has moved and the
#: balance reflects it, so it must NOT be counted twice.
RESTING_ORDER_STATUSES = frozenset({"submitting", "pending", "partial"})

#: ``live_order_status`` values where the row holds confirmed shares, so the
#: pUSD that bought them has left the wallet and the balance no longer shows
#: it. ``partial`` is here as well as in ``RESTING_ORDER_STATUSES`` because its
#: ``stake_usd`` is the cost of the filled shares; the unfilled remainder is
#: still in the balance. ``closing`` is not: its exit has filled and the
#: proceeds are back in the wallet.
HOLDING_ORDER_STATUSES = frozenset(
    {"matched", "partial", "pending_settlement", "stopping"}
)

#: In-flight holds, ``user_id -> {key: notional_usd}``. These cover only the
#: window between the pre-trade gate and the position row being written — the
#: durable commitment lives in the position store (see ``committed_usd``), which
#: survives a restart and is visible to every worker. Keeping this narrow is
#: what stops the two sources of truth from disagreeing.
#: ``user_id -> {key: (notional_usd, reserved_at_monotonic, condition_id, agent_id)}``.
#:
#: ``condition_id`` is here because that window is exactly where a double entry
#: happens. Two concurrent wakes for one agent both read a book with no position
#: in market X, both pass the already-held veto, and both buy. Per-user sandboxes
#: hid this behind a process-local commit lock; on a shared pool the two wakes
#: can be on different machines, and this reservation ledger — read and written
#: under ``reservation_lock`` with no await between — is the only thing both
#: sides pass through.
_IN_FLIGHT: dict[str, dict[str, tuple[float, float, str, str]]] = {}


class AllocationError(Exception):
    """An allocation or reservation invariant refused the operation."""


def _f(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _is_live(config: Any) -> bool:
    from agents.config import normalize_trading_mode

    return (
        normalize_trading_mode(getattr(config, "trading_mode", "paper")) == "live"
        and not getattr(config, "trading_paused", False)
    )


def allocation_of(config: Any) -> float:
    policy = getattr(config, "scoring_policy", None)
    return _f(getattr(policy, "starting_capital_usd", 0))


def live_allocation(registry: Any, *, excluding: str = "") -> tuple[float, int]:
    """Total allocated to this user's live agents, and how many there are.

    ``excluding`` drops one agent id, so a caller can ask "what would the total
    be if this agent's allocation were replaced?".
    """
    try:
        configs = registry.list_agents()
    except Exception as exc:  # noqa: BLE001
        logger.warning("allocation scan failed: %s", exc)
        raise AllocationError("could not read this user's agents") from exc

    total = 0.0
    count = 0
    for config in configs:
        if excluding and getattr(config, "agent_id", "") == excluding:
            continue
        if not _is_live(config):
            continue
        total += allocation_of(config)
        count += 1
    return total, count


@dataclass(frozen=True)
class WalletExposure:
    """Everything the shared-wallet gates need, read in one query.

    Both gates used to walk the owner's agents and fetch positions per agent,
    which is one round trip per live agent per gate — twelve for a fleet of
    six, on a path where every one of them blocked the event loop. The store
    already answers "every open position for this user" in a single call, so
    they now share one snapshot.

    ``claims`` maps a ``condition_id`` to the live agent holding it. Keyed on
    condition rather than token because one condition covers both the YES and
    NO side of a binary market, and two agents on opposite sides of one market
    are as indistinguishable on-chain as two on the same side.

    ``resting_keys`` carries the ``idempotency_key`` of every row counted into
    ``committed_usd``. It is what stops one order being counted twice: the same
    order is held in ``_IN_FLIGHT`` from submission and counted again here once
    its row lands, and nothing releases the hold of an order that rests. See
    ``assert_stake_fits_pool``.
    """

    committed_usd: float = 0.0
    claims: dict[str, str] = field(default_factory=dict)
    agent_names: dict[str, str] = field(default_factory=dict)
    resting_keys: set[str] = field(default_factory=set)


def read_exposure(registry: Any) -> WalletExposure:
    """One pass over this owner's open positions.

    ``list_agents`` is process-cached, so in steady state this is a single
    network read regardless of how many agents the owner runs.
    """
    try:
        configs = registry.list_agents()
    except Exception as exc:  # noqa: BLE001
        logger.warning("allocation scan failed: %s", exc)
        raise AllocationError("could not read this user's agents") from exc

    live: dict[str, str] = {
        str(getattr(config, "agent_id", "")): str(
            getattr(config, "name", "") or getattr(config, "agent_id", "")
        )
        for config in configs
        if _is_live(config)
    }
    if not live:
        return WalletExposure()

    try:
        rows = registry.list_simulated_positions(status="open")
    except Exception as exc:  # noqa: BLE001
        logger.warning("open position scan failed: %s", exc)
        raise AllocationError("could not read this user's open positions") from exc

    committed = 0.0
    claims: dict[str, str] = {}
    resting_keys: set[str] = set()
    for row in rows:
        agent_id = str(getattr(row, "agent_id", "") or "")
        if agent_id not in live:
            continue
        status = str(getattr(row, "live_order_status", "") or "").strip().lower()
        if status in RESTING_ORDER_STATUSES:
            committed += _f(getattr(row, "stake_usd", 0))
            key = str(getattr(row, "idempotency_key", "") or "").strip()
            if key:
                resting_keys.add(key)
        condition_id = str(getattr(row, "condition_id", "") or "").strip().lower()
        if condition_id:
            claims.setdefault(condition_id, agent_id)
    return WalletExposure(
        committed_usd=committed,
        claims=claims,
        agent_names=live,
        resting_keys=resting_keys,
    )


def committed_usd(registry: Any, *, exposure: WalletExposure | None = None) -> float:
    """Stake resting at the venue across every live agent this owner runs.

    Derived from the position store rather than held in memory: it survives a
    restart, it is visible to any worker, and it cannot leak the way a
    cancel-that-never-arrived leaks an in-memory hold.
    """
    snapshot = read_exposure(registry) if exposure is None else exposure
    return snapshot.committed_usd


def deployed_usd(registry: Any) -> float:
    """Cost of the shares this owner's open live positions hold.

    The wallet's pUSD balance drops when an order fills, so balance alone
    leaves out money that is still the owner's, only held as shares. Adding
    this back gives everything they have.

    Every agent counts, live or not: a paused agent's shares are still in the
    wallet. Paper rows carry no ``live_order_status`` and add nothing.
    """
    try:
        rows = registry.list_simulated_positions(status="open")
    except Exception as exc:  # noqa: BLE001
        logger.warning("open position scan failed: %s", exc)
        raise AllocationError("could not read this user's open positions") from exc

    total = 0.0
    for row in rows:
        status = str(getattr(row, "live_order_status", "") or "").strip().lower()
        if status in HOLDING_ORDER_STATUSES:
            total += _f(getattr(row, "stake_usd", 0))
    return total


#: One reservation lock per owner, created on first use.
_RESERVATION_LOCKS: dict[str, asyncio.Lock] = {}


def reservation_lock(user_id: str) -> asyncio.Lock:
    """Serializes check-then-reserve for one owner.

    Without it the pool check and the ``reserve`` that acts on it are separated
    by an ``await``, so two of an owner's agents can both read the same
    committed total, both conclude they fit, and jointly overdraw the wallet.
    The reservation ledger only closes that gap if nothing can interleave
    between reading it and writing to it.

    Held across the gate reads and released before the order is submitted, so
    the expensive part — signing and posting — still runs concurrently. Bound
    to the loop that awaits it, which is always the API loop: order submission
    itself runs on a ``trading.session`` shard, but the gates do not.
    """
    key = str(user_id)
    lock = _RESERVATION_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _RESERVATION_LOCKS[key] = lock
    return lock


def in_flight_usd(user_id: str, *, exclude: set[str] | None = None) -> float:
    """Holds this owner has taken that no persisted row accounts for yet.

    ``exclude`` is the set of ``idempotency_key`` values already counted in
    ``committed_usd``. An order that rests keeps its hold — nothing releases it
    (``release`` has no caller once ``execute_order`` returns) — and its row is
    written later by the control plane, so without ``exclude`` the same money
    is counted in both ledgers for the rest of the process lifetime.

    Entries past ``_hold_ttl_s`` are dropped here rather than by a background
    task: reaping on read keeps it inside the one lock that already guards this
    dict.
    """
    ttl = _hold_ttl_s()
    now = time.monotonic()
    skip = exclude or frozenset()
    with _LOCK:
        bucket = _IN_FLIGHT.get(str(user_id))
        if not bucket:
            return 0.0
        orphaned = [k for k, entry in bucket.items() if now - entry[1] > ttl]
        for key in orphaned:
            bucket.pop(key, None)
        if orphaned:
            logger.warning(
                "dropped %d orphaned in-flight hold(s) for %s after %.0fs; a wake "
                "likely died between reserving and recording the position",
                len(orphaned),
                user_id,
                ttl,
            )
        if not bucket:
            _IN_FLIGHT.pop(str(user_id), None)
            return 0.0
        return sum(entry[0] for key, entry in bucket.items() if key not in skip)


def reserve(
    user_id: str,
    key: str,
    notional_usd: float,
    *,
    condition_id: str = "",
    agent_id: str = "",
) -> None:
    """Hold ``notional_usd`` for an order that has not been recorded yet.

    ``key`` is the client order id, so re-submitting under the same key replaces
    that hold instead of double-counting it. Note that every *attempt* mints a
    fresh key (``domain.ids.new_idempotency_key``), so a retry of a failed order
    takes a second hold rather than replacing the first — ``_hold_ttl_s`` is
    what bounds that, not this.

    Only a BUY reserves. A SELL returns pUSD rather than spending it, so its
    notional is not a claim on the wallet; those callers pass ``stake_usd=None``
    and never reach here.
    """
    if not key:
        raise AllocationError("a reservation needs a client order id")
    with _LOCK:
        _IN_FLIGHT.setdefault(str(user_id), {})[str(key)] = (
            max(0.0, _f(notional_usd)),
            time.monotonic(),
            str(condition_id or "").strip().lower(),
            str(agent_id or "").strip(),
        )


def release(user_id: str, key: str) -> None:
    """Drop an in-flight hold. Idempotent — several paths may release the same one."""
    with _LOCK:
        bucket = _IN_FLIGHT.get(str(user_id))
        if bucket is not None:
            bucket.pop(str(key), None)
            if not bucket:
                _IN_FLIGHT.pop(str(user_id), None)


def clear_reservations(user_id: str = "") -> None:
    """Drop in-flight holds for one user, or all of them. For tests and restarts."""
    with _LOCK:
        if user_id:
            _IN_FLIGHT.pop(str(user_id), None)
        else:
            _IN_FLIGHT.clear()


def assert_allocation_fits_balance(
    registry: Any, config: Any, *, balance_usd: float
) -> None:
    """Refuse to bring ``config`` live if the wallet cannot back every live agent.

    Checked when an agent goes live or raises its allocation, not once at
    startup: the balance moves, and so does the set of live agents.
    """
    others, _ = live_allocation(registry, excluding=getattr(config, "agent_id", ""))
    wanted = allocation_of(config)
    total = others + wanted
    if total > _f(balance_usd) + 1e-9:
        raise AllocationError(_insolvency_message(wanted, total, balance_usd))


def assert_new_allocation_fits_balance(
    registry: Any, *, requested_usd: float, balance_usd: float
) -> None:
    """Refuse a *not-yet-persisted* live allocation the wallet cannot back.

    The creation-boundary twin of ``assert_allocation_fits_balance``: there is
    no ``AgentConfig`` row yet to allocate from, so the requested starting
    capital is passed in directly and the others are every live agent already
    saved.
    """
    others, _ = live_allocation(registry)
    wanted = _f(requested_usd)
    total = others + wanted
    if total > _f(balance_usd) + 1e-9:
        raise AllocationError(_insolvency_message(wanted, total, balance_usd))


def _insolvency_message(wanted: float, total: float, balance_usd: float) -> str:
    return (
        f"this agent's ${wanted:,.2f} allocation would bring the total for "
        f"your live agents to ${total:,.2f}, more than the ${_f(balance_usd):,.2f} "
        "in your trading wallet. Top up the wallet, lower the starting "
        "capital, or pause another agent."
    )


def assert_stake_fits_pool(
    registry: Any,
    *,
    stake_usd: float,
    balance_usd: float,
    exposure: WalletExposure | None = None,
) -> None:
    """Refuse an order whose notional, plus everything already committed,
    exceeds the wallet.

    This is the check Polymarket cannot do for us: it sizes an order against the
    whole wallet balance minus resting orders and has no concept of a pool shared
    between agents. ``committed_usd`` is the durable part; ``in_flight_usd``
    covers orders submitted but not yet written down.

    The two overlap: an order that rests keeps its hold *and* gets a row, so the
    snapshot's ``resting_keys`` are excluded from the in-flight side to keep
    each order counted exactly once.
    """
    snapshot = read_exposure(registry) if exposure is None else exposure
    user_id = str(getattr(registry, "user_id", ""))
    committed = snapshot.committed_usd + in_flight_usd(user_id, exclude=snapshot.resting_keys)
    if committed + _f(stake_usd) > _f(balance_usd) + 1e-9:
        if committed <= 1e-9:
            # Nothing is held, so no other agent is "holding the difference":
            # the balance read is simply lower than the order needs. It says
            # "reads" because balances are cached briefly, so a deposit or a
            # lagging read can show a number that is not the final word.
            raise AllocationError(
                f"the wallet's balance reads ${_f(balance_usd):,.2f}, less than the "
                f"${_f(stake_usd):,.2f} this order needs (balances are cached briefly, "
                "so a recent deposit may take a moment to show)."
            )
        raise AllocationError(
            f"${_f(stake_usd):,.2f} would bring your wallet's committed total to "
            f"${committed + _f(stake_usd):,.2f}, more than the "
            f"${_f(balance_usd):,.2f} in it. Another of your agents' orders is "
            "holding the difference."
        )


def in_flight_conditions(user_id: str) -> dict[str, str]:
    """``condition_id -> agent_id`` for orders submitted but not yet recorded.

    Reaps on read, inside the one lock that already guards this dict, exactly
    as ``in_flight_usd`` does.
    """
    ttl = _hold_ttl_s()
    now = time.monotonic()
    out: dict[str, str] = {}
    with _LOCK:
        bucket = _IN_FLIGHT.get(str(user_id))
        if not bucket:
            return out
        for key, entry in list(bucket.items()):
            if now - entry[1] > ttl:
                bucket.pop(key, None)
                continue
            condition_id = entry[2]
            if condition_id:
                out.setdefault(condition_id, entry[3])
        if not bucket:
            _IN_FLIGHT.pop(str(user_id), None)
    return out


def assert_condition_not_in_flight(
    user_id: str, *, agent_id: str, condition_id: str
) -> None:
    """Refuse a BUY into a market this owner already has an order flying into.

    ``assert_condition_unclaimed`` reads RECORDED positions, so it cannot see
    the gap between submitting an order and writing its row — which is the
    whole duration of a concurrent wake's decision. It also lets an agent past
    its own claim, which is correct for adding to a position it already holds
    and wrong for two wakes that both believe they are opening one.

    Called under ``reservation_lock(user_id)`` with no await between this and
    ``reserve``, so the check and the claim are atomic for one owner.
    """
    target = str(condition_id or "").strip().lower()
    if not target:
        return
    holder = in_flight_conditions(user_id).get(target)
    if holder is None:
        return
    if holder == str(agent_id or "").strip():
        raise AllocationError(
            "this agent already has an order in flight in this market. Two "
            "wakes for one agent can reach here at once on a shared sandbox, "
            "and both entering would double the intended position."
        )
    raise AllocationError(
        "another of your live agents has an order in flight in this market. "
        "Two agents sharing one wallet cannot both trade the same market — "
        "their positions merge on-chain and neither can be settled "
        "independently."
    )


def assert_condition_unclaimed(
    registry: Any,
    *,
    agent_id: str,
    condition_id: str,
    exposure: WalletExposure | None = None,
) -> None:
    """Refuse a market another of this user's live agents already holds.

    Reconciliation reads position state per *wallet*, so two agents in one
    condition are indistinguishable on-chain and neither can be reconciled out.
    """
    target = str(condition_id or "").strip().lower()
    if not target:
        return
    snapshot = read_exposure(registry) if exposure is None else exposure
    holder = snapshot.claims.get(target, "")
    if not holder or holder == agent_id:
        return
    raise AllocationError(
        f"another of your live agents ({snapshot.agent_names.get(holder, holder)}) "
        "already holds a position in this market. Two agents sharing one "
        "wallet cannot both trade the same market — their positions merge "
        "on-chain and neither can be settled independently."
    )


__all__ = [
    "assert_condition_not_in_flight",
    "in_flight_conditions",
    "RESTING_ORDER_STATUSES",
    "HOLDING_ORDER_STATUSES",
    "AllocationError",
    "WalletExposure",
    "committed_usd",
    "deployed_usd",
    "in_flight_usd",
    "allocation_of",
    "assert_allocation_fits_balance",
    "assert_new_allocation_fits_balance",
    "assert_condition_unclaimed",
    "assert_stake_fits_pool",
    "clear_reservations",
    "live_allocation",
    "read_exposure",
    "release",
    "reservation_lock",
    "reserve",
]
