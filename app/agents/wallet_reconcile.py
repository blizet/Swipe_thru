"""Reconcile open ``agent_markets`` for agents whose book worker is not running.

An Active agent's reserved book worker owns its book: it prices every open
position each wake, settles market resolution (and live stops), and hands the
rest to the agent. So the page-reload reconcile (``GET /api/agents/{id}/state``
and ``/open-markets``) does nothing for an Active agent. Only a paused (or
otherwise non-Active) agent, which gets no book wakes, is settled here:

- Paper: resolution closes at the resolution price; a take-profit or stop-loss
  the price has crossed closes at that level.
- Live: resolved positions are redeemed and booked at the resolution price.

Live fill confirmation (``reconcile_live_agent``) also rides every live wake's
execution intent: a resting take-profit SELL the exchange filled is booked at
its fill, and a ``pending`` entry the wallet proves filled is confirmed.

Never guesses a settlement print, and an empty Predexon payload is treated as
"could not read", not "the wallet is flat".
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

from agents.config import normalize_trading_mode
from core.envutil import env_float
from agents.settlement import (
    OVERDUE_DAYS,
    days_past_end,
    entry_leg_cost_bps,
    level_crossed,
    resolution,
    round_trip_cost_bps,
)
from contracts.runtime.position import SimulatedPosition
from trading.simulation import close_position

logger = logging.getLogger(__name__)

ACTION_KEEP = "keep"
#: Wallet holds the outcome a ``pending`` row bought, so the venue filled it
#: even though ``get_order`` never got through. Sizes the row from inventory.
ACTION_CONFIRM = "confirm"
_WALLET_CACHE_TTL_S = 30.0
_wallet_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_reconcile_inflight: dict[str, asyncio.Task[dict[str, int]]] = {}
_reconcile_guard = asyncio.Lock()

#: A non-Active agent's book changes only when a market resolves or a price
#: crosses one of its levels, so re-checking it on every page poll finds
#: "nothing changed" almost every time. ``reconcile_due`` lets callers skip the
#: check (and its snapshot fetch) for an agent looked at recently.
_RECONCILE_MIN_INTERVAL_S = 30.0
_SWEEP_INTERVAL_S = 120.0
_last_reconciled: dict[str, float] = {}


_overdue_warned: set[str] = set()


def note_if_overdue(position: SimulatedPosition, row: dict[str, Any] | None) -> None:
    """Warn once per position that a market far past its end date has not resolved.

    Settlement waits for the provider to close the market and has no clock
    fallback, so a market that never does would hold the capital without a
    word. This only reports: it books nothing, and a stuck position is closed
    by hand.
    """
    if not isinstance(row, dict):
        return
    days = days_past_end(row, int(time.time() * 1000))
    if days is None or days < OVERDUE_DAYS:
        return
    key = str(position.position_id or position.condition_id)
    if key in _overdue_warned:
        return
    if len(_overdue_warned) > 4096:
        _overdue_warned.clear()
    _overdue_warned.add(key)
    logger.warning(
        "position %s (agent %s) is %.0f days past its market's end date and the "
        "market has not resolved; settlement waits for the provider, so close it "
        "by hand if it is stuck",
        position.position_id,
        position.agent_id,
        days,
    )


def reconcile_sweep_interval_s() -> float:
    """Seconds between background sweeps. ``RECONCILE_SWEEP_INTERVAL_S`` <= 0 turns it off."""
    return env_float("RECONCILE_SWEEP_INTERVAL_S", _SWEEP_INTERVAL_S)


def reconcile_sweep_enabled() -> bool:
    """Whether this process runs the background sweep.

    Explicit ``RECONCILE_SWEEP_ENABLED`` wins. Otherwise on for a named
    environment and off when ``CONDUENCE_ENV`` is empty or test, so a local run
    or pytest never settles positions in the background.
    """
    if reconcile_sweep_interval_s() <= 0:
        return False
    explicit = (os.getenv("RECONCILE_SWEEP_ENABLED") or "").strip().lower()
    if explicit in {"0", "false", "no", "off"}:
        return False
    if explicit in {"1", "true", "yes", "on"}:
        return True
    env = (os.getenv("CONDUENCE_ENV") or "").strip().lower()
    return env not in {"", "test", "testing", "pytest"}


def reconcile_sweep_modes() -> tuple[str, ...]:
    """Trading modes the sweep settles. Live is opt-in: it redeems real money."""
    live = (os.getenv("RECONCILE_SWEEP_LIVE") or "").strip().lower() in {"1", "true", "yes", "on"}
    return ("paper", "live") if live else ("paper",)


def reconcile_request_interval_s(trading_mode: str = "paper") -> float:
    """How recently an agent must have been reconciled for a page request to skip it.

    ``RECONCILE_MIN_INTERVAL_S`` (0 disables the throttle). While the sweep runs
    in this process the page is only a backstop for it, so it waits at least one
    sweep interval, but only for a mode the sweep actually settles: a live agent
    is settled by page load alone unless ``RECONCILE_SWEEP_LIVE`` is set.
    """
    interval = max(0.0, env_float("RECONCILE_MIN_INTERVAL_S", _RECONCILE_MIN_INTERVAL_S))
    covered = normalize_trading_mode(trading_mode) in reconcile_sweep_modes()
    if interval > 0 and covered and reconcile_sweep_enabled():
        interval = max(interval, reconcile_sweep_interval_s())
    return interval


def reconcile_due(config: Any, *, interval_s: float | None = None) -> bool:
    """False when this agent was reconciled within ``interval_s`` (default: the request interval)."""
    wait = (
        reconcile_request_interval_s(getattr(config, "trading_mode", "paper"))
        if interval_s is None
        else interval_s
    )
    if wait <= 0:
        return True
    last = _last_reconciled.get(_reconcile_key(config))
    return last is None or time.monotonic() - last >= wait


def mark_reconciled(config: Any) -> None:
    now = time.monotonic()
    _last_reconciled[_reconcile_key(config)] = now
    if len(_last_reconciled) > 4096:  # agents come and go; do not grow without bound
        cutoff = now - 3600.0
        for key in [k for k, at in _last_reconciled.items() if at < cutoff]:
            _last_reconciled.pop(key, None)


def snapshots_complete(ids: list[str], snapshots: dict[str, dict[str, Any]]) -> bool:
    """Whether every market asked about came back. A fetch that swallowed an
    error returns fewer, and a missing row is treated as "could not read"."""
    return all(cid in snapshots for cid in ids)


def mark_checked(
    config: Any,
    result: dict[str, int],
    *,
    ids: list[str],
    snapshots: dict[str, dict[str, Any]],
) -> None:
    """Start the throttle, but only for a check that really looked.

    An outage (partial snapshots) or a close that did not persist must be
    retried on the next poll, not hidden behind the throttle for a minute or two.
    """
    if result.get("skipped") or not snapshots_complete(ids, snapshots):
        return
    mark_reconciled(config)


@dataclass(frozen=True)
class ReconcileDecision:
    action: str
    summary: str = ""
    #: ``ACTION_CONFIRM`` only: wallet-observed size and YES-denominated avg.
    #: The status it lands on is fixed at ``partial`` — see ``apply_decision``.
    shares: float | None = None
    entry_price: float | None = None


def _lower(value: Any) -> str:
    return str(value or "").strip().lower()


def _float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def condition_id_of(item: dict[str, Any]) -> str:
    market = item.get("market") if isinstance(item.get("market"), dict) else {}
    return _lower(
        market.get("condition_id")
        or market.get("conditionId")
        or item.get("condition_id")
        or item.get("conditionId")
    )


def is_open_wallet_position(item: dict[str, Any]) -> bool:
    if not isinstance(item, dict):
        return False
    market = item.get("market") if isinstance(item.get("market"), dict) else {}
    status = _lower(market.get("status"))
    if status == "open":
        return True
    position = item.get("position") if isinstance(item.get("position"), dict) else {}
    shares = _float(position.get("shares")) or 0.0
    return status not in {"resolved_win", "resolved_loss", "closed", "settled"} and shares > 0


def open_condition_ids(items: list[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for item in items:
        if not is_open_wallet_position(item):
            continue
        cid = condition_id_of(item)
        if cid:
            out.add(cid)
    return out


def open_items_by_condition(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Open wallet items keyed by condition_id.

    ``open_condition_ids`` answers "does the wallet hold this market"; sizing a
    row also needs the side and the share count, which only the item carries.
    """
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        if not is_open_wallet_position(item):
            continue
        cid = condition_id_of(item)
        if cid and cid not in out:
            out[cid] = item
    return out


def wallet_item_side(item: dict[str, Any] | None) -> str:
    """The outcome the wallet holds, lowercased ('yes' / 'no'), or ''."""
    if not isinstance(item, dict):
        return ""
    market = item.get("market") if isinstance(item.get("market"), dict) else {}
    return _lower(market.get("side_label") or market.get("side"))


def wallet_item_shares(item: dict[str, Any] | None) -> float:
    if not isinstance(item, dict):
        return 0.0
    position = item.get("position") if isinstance(item.get("position"), dict) else {}
    return _float(position.get("shares")) or 0.0


def yes_entry_from_wallet_item(item: dict[str, Any] | None, *, side: str) -> float | None:
    """The wallet's average *entry*, folded into YES terms.

    Deliberately not ``current.price``: on an open row that is the live mark,
    and booking a mark as ``entry_price`` would silently falsify P&L.
    ``entry_price`` is stored in YES terms everywhere else (``live.py``
    ``_record_entry_fill``), so a NO holding inverts.
    """
    if not isinstance(item, dict):
        return None
    position = item.get("position") if isinstance(item.get("position"), dict) else {}
    avg = _float(position.get("avg_entry_price"))
    if avg is None or avg <= 0.0 or avg > 1.0:
        return None
    yes = (1.0 - avg) if _lower(side) == "no" else avg
    if yes < 0.0 or yes > 1.0:
        return None
    return yes


def _confirm_from_inventory(
    position: SimulatedPosition, item: dict[str, Any] | None
) -> ReconcileDecision | None:
    """Promote a ``pending`` row the wallet proves was filled, else None.

    Only ``pending``: a row already at ``partial``/``matched`` was sized by a
    real ``get_order``, and ``closed``/``failed`` rows must not reopen.
    """
    if item is None or _lower(position.live_order_status) != "pending":
        return None
    side = _lower(position.side)
    if not side or wallet_item_side(item) != side:
        # A wallet holding the *other* outcome of the same market is not this
        # row's fill.
        return None
    shares = wallet_item_shares(item)
    if shares <= 0.0:
        return None
    entry = yes_entry_from_wallet_item(item, side=side)
    if entry is None:
        return None
    return ReconcileDecision(
        ACTION_CONFIRM,
        shares=shares,
        entry_price=entry,
        summary="Wallet holds this outcome; entry filled while unconfirmed",
    )


def classify_against_wallet(
    position: SimulatedPosition,
    *,
    open_cids: set[str],
    open_by_cid: dict[str, dict[str, Any]] | None = None,
) -> ReconcileDecision:
    """Confirm a ``pending`` entry the wallet proves filled; otherwise keep.

    Fill confirmation only — this never closes a row. Live rows close through
    the agent's own exits, settlement's resolution and stops, the exchange
    filling a resting take-profit (``_book_take_profit_fill``), or a paused
    agent's resolution on page reload (``_settle_resolved_live``).
    """
    cid = _lower(position.condition_id)
    if cid and cid in open_cids:
        confirm = _confirm_from_inventory(position, (open_by_cid or {}).get(cid))
        if confirm is not None:
            return confirm
    return ReconcileDecision(ACTION_KEEP)


def _cluster_addresses(raw: dict[str, Any], *, primary: str) -> list[str]:
    rows = (
        raw.get("siblings")
        or raw.get("wallets")
        or raw.get("connected_wallets")
        or raw.get("members")
        or raw.get("cluster")
        or []
    )
    if isinstance(rows, dict):
        rows = rows.get("wallets") or rows.get("members") or []
    out: list[str] = []
    seen = {primary}
    if not isinstance(rows, list):
        return out
    for row in rows[:8]:
        if isinstance(row, str):
            addr = _lower(row)
        elif isinstance(row, dict):
            addr = _lower(row.get("address") or row.get("wallet") or row.get("user"))
        else:
            continue
        if not addr.startswith("0x") or addr in seen:
            continue
        seen.add(addr)
        out.append(addr)
    return out


async def fetch_wallet_position_items(
    address: str, *, fresh: bool = False
) -> list[dict[str, Any]]:
    """Open + closed Predexon position rows for one address.

    Reconciliation polls pass ``fresh=True`` so a 30s cache cannot hide a
    just-closed wallet row. Other readers may reuse the cache.
    """
    import time

    from agents.predexon_mcp import get_polymarket_all_positions_paginated

    key = _lower(address)
    if not key:
        return []
    now = time.monotonic()
    if not fresh:
        cached = _wallet_cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]

    payload = await get_polymarket_all_positions_paginated(
        key, include_closed=True, max_pages=10
    )
    rows = [
        row
        for row in (payload.get("positions") or [])
        if isinstance(row, dict)
    ]
    _wallet_cache[key] = (now + _WALLET_CACHE_TTL_S, rows)
    return rows


async def resolve_wallet_position_items(
    address: str, *, fresh: bool = False
) -> list[dict[str, Any]]:
    """Prefer the given address; if empty, try cluster siblings (EOA vs proxy)."""
    from agents.predexon_mcp import get_polymarket_wallet_cluster

    primary = _lower(address)
    if not primary:
        return []
    rows = await fetch_wallet_position_items(primary, fresh=fresh)
    if rows:
        return rows
    try:
        cluster = await get_polymarket_wallet_cluster(primary)
    except Exception as exc:  # noqa: BLE001
        logger.warning("wallet cluster lookup failed address=%s: %s", primary, exc)
        return []
    if not isinstance(cluster, dict):
        return []
    for sibling in _cluster_addresses(cluster, primary=primary):
        try:
            rows = await fetch_wallet_position_items(sibling, fresh=fresh)
        except Exception as exc:  # noqa: BLE001
            logger.warning("wallet positions failed address=%s: %s", sibling, exc)
            continue
        if rows:
            logger.info(
                "wallet reconcile using cluster sibling %s for %s", sibling, primary
            )
            return rows
    return []


def apply_decision(position: SimulatedPosition, decision: ReconcileDecision) -> SimulatedPosition:
    if decision.action != ACTION_CONFIRM:
        return position
    if decision.shares is None or decision.entry_price is None:
        return position
    position.shares = float(decision.shares)
    position.entry_price = float(decision.entry_price)
    paid = position.entry_price if _lower(position.side) == "yes" else 1 - position.entry_price
    position.stake_usd = position.shares * paid
    # ``partial``, never ``matched``, even when the wallet looks complete: a
    # wallet snapshot proves inventory exists, not that the order is done.
    position.live_order_status = "partial"
    return position


def _notify_close(position: SimulatedPosition, config: Any, *, source: str) -> None:
    """Best-effort Telegram alert for a reconcile-booked close.

    A reconcile close happens with no wake and no agent judgement behind it —
    the wallet or the keyset snapshot simply says the position is gone — so
    without this the owner would see the row vanish from the book silently.
    De-duped by (position_id, exit_at); see notifications.telegram_delivery.
    """
    try:
        from notifications.telegram_delivery import record_position_close

        record_position_close(
            position,
            source=source,
            agent_name=str(getattr(config, "name", "") or ""),
            trading_mode=str(getattr(config, "trading_mode", "") or ""),
            exit_kind=source,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "reconcile close notify failed position_id=%s: %s",
            getattr(position, "position_id", ""),
            exc,
        )


async def reconcile_live_agent(
    registry: Any,
    config: Any,
    *,
    market_snapshots: dict[str, dict[str, Any]] | None = None,
    settle_resolved: bool = False,
) -> dict[str, int]:
    """Live fill confirmation, plus resolution for an agent with no book worker.

    - A resting take-profit SELL the exchange filled is booked at its fill.
    - A ``pending`` entry the wallet proves filled is confirmed, and its
      take-profit SELL is placed.
    - ``settle_resolved`` (a non-Active agent's page reload only): a position
      whose market resolved is redeemed and booked at the resolution price.

    Nothing else closes a live row here. Returns counts; never raises.
    """
    out = {"closed": 0, "deferred": 0, "kept": 0, "skipped": 0, "confirmed": 0}
    if normalize_trading_mode(getattr(config, "trading_mode", "paper")) != "live":
        return out
    try:
        positions = registry.list_simulated_positions(
            agent_id=config.agent_id, status="open"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("live reconcile list failed agent_id=%s: %s", config.agent_id, exc)
        return out

    remaining: list[SimulatedPosition] = []
    for position in positions:
        if _lower(position.live_order_status) == "closing":
            from trading.executor import LocalExecutor
            from trading.settlement import apply_exit_outcome, exit_outcome

            try:
                record = await LocalExecutor(registry).get_order(config, position.exchange_order_id)
                if record is not None and record.fill_price is not None and record.filled_size > 0:
                    apply_exit_outcome(position, exit_outcome(record, position.side))
                    registry.save_simulated_position(position)
                    out["confirmed"] += 1
                    if position.status == "closed":
                        out["closed"] += 1
                        _notify_close(position, config, source="live_exit")
                        continue
            except Exception as exc:  # noqa: BLE001
                logger.warning("exit price reconcile failed position=%s: %s", position.position_id, exc)
        from trading.settlement import awaiting_entry_stop

        if awaiting_entry_stop(position):
            if await _finish_entry_stop(registry, config, position):
                out["closed"] += 1
                _notify_close(position, config, source="live_exit")
            continue
        if await _book_take_profit_fill(registry, config, position):
            out["closed"] += 1
            _notify_close(position, config, source="take_profit")
        else:
            remaining.append(position)
    if settle_resolved:
        remaining = await _settle_resolved_live(
            registry, config, remaining, market_snapshots or {}, out
        )
    await _confirm_wallet_fills(registry, config, remaining, out)
    await _restore_take_profits(registry, config, remaining)

    if out["closed"] or out["deferred"] or out["confirmed"]:
        logger.info(
            "live reconcile agent_id=%s closed=%s deferred=%s confirmed=%s kept=%s",
            config.agent_id,
            out["closed"],
            out["deferred"],
            out["confirmed"],
            out["kept"],
        )
    return out


async def _restore_take_profits(
    registry: Any, config: Any, positions: list[SimulatedPosition]
) -> None:
    """Place the sell behind any held target that has none. Never raises."""
    from trading.intent_processor import restore_take_profit

    for position in positions:
        try:
            await restore_take_profit(registry, config, position)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "take-profit restore failed position_id=%s: %s", position.position_id, exc
            )


async def _book_take_profit_fill(registry: Any, config: Any, position: SimulatedPosition) -> bool:
    """Book a position whose resting take-profit SELL the exchange fully filled."""
    from trading.executor import LocalExecutor
    from trading.pricing import yes_price_from_outcome
    from trading.sizing import normalize_side

    order_id = str(position.target_sell_order_id or "").strip()
    if not order_id:
        return False
    try:
        record = await LocalExecutor(registry).get_order(config, order_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "take-profit fill check failed position_id=%s order_id=%s: %s",
            position.position_id,
            order_id,
            exc,
        )
        return False
    if record is None or not record.fully_filled or record.fill_price is None:
        return False
    from trading.settlement import (
        EXIT_CLOSED,
        ExitOutcome,
        apply_exit_outcome,
        cancel_entry_remainder,
    )

    # Also adds any fills the buy made since the row was saved, so a sell of
    # the old count leaves those shares open instead of closing over them.
    leftover = await cancel_entry_remainder(LocalExecutor(registry), config, position)
    if leftover:
        logger.warning("take-profit close position_id=%s: %s", position.position_id, leftover)
    exit_yes = float(yes_price_from_outcome(record.fill_price, normalize_side(position.side)))
    before = (position.exit_reason, position.exit_criteria_met)
    position.exit_reason = "take_profit"
    position.exit_criteria_met = [
        {
            "type": "take_profit",
            "summary": "Resting take-profit sell filled on the exchange",
            "exit_price": exit_yes,
            "order_id": order_id,
        }
    ]
    # Closes the row only when the sell covered every share and the buy is
    # confirmed stopped; otherwise books the sale and keeps the row open.
    still_open, _ = apply_exit_outcome(position, ExitOutcome(
        status=EXIT_CLOSED, exit_price_yes=exit_yes, exit_order_id=order_id,
        filled_shares=float(record.filled_size), entry_open=leftover,
    ))
    if still_open:
        # Still open: a later close has its own reason, so none is saved with
        # the row. A sold-out row's event keeps the one it needs.
        position.exit_reason, position.exit_criteria_met = before
    try:
        registry.save_simulated_position(position)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "take-profit close persist failed position_id=%s: %s", position.position_id, exc
        )
        return False
    if still_open:
        logger.warning("take-profit booked position_id=%s: %s", position.position_id, still_open)
    return not still_open


async def _finish_entry_stop(registry: Any, config: Any, position: SimulatedPosition) -> bool:
    """Close a row that sold out while its buy still rested, once that buy stops.

    Any shares the buy filled meanwhile are sold first. True when it closed.
    """
    from trading.settlement import book_live_exit, sold_out_event

    before = (position.exit_reason, position.exit_criteria_met)
    sale = sold_out_event(position) or {}
    if not position.exit_reason:
        position.exit_reason = sale.get("exit_reason") or None
        position.exit_criteria_met = list(sale.get("exit_criteria_met") or [])
    try:
        reason, _ = await book_live_exit(registry, config, position)
        if reason:  # shares the buy added are still held: that exit is not this one
            position.exit_reason, position.exit_criteria_met = before
        registry.save_simulated_position(position)
    except Exception as exc:  # noqa: BLE001 - one row must not stop the others
        logger.warning("entry-stop exit failed position_id=%s: %s", position.position_id, exc)
        return False
    if reason:
        logger.info("position_id=%s still open: %s", position.position_id, reason)
    return not reason


async def _settle_resolved_live(
    registry: Any,
    config: Any,
    positions: list[SimulatedPosition],
    snapshots: dict[str, dict[str, Any]],
    out: dict[str, int],
) -> list[SimulatedPosition]:
    """Redeem a paused agent's resolved positions. Returns the ones still open."""
    from trading.settlement import book_live_exit

    by_cid = {k.lower(): v for k, v in snapshots.items()}
    still_open: list[SimulatedPosition] = []
    for position in positions:
        row = by_cid.get(_lower(position.condition_id))
        resolved = resolution(position, row) if isinstance(row, dict) else None
        if resolved is None:
            note_if_overdue(position, row)
            still_open.append(position)
            continue
        reason, exit_price, criteria = resolved
        position.exit_reason = reason
        # Never filled: nothing was won or lost, so book it flat at entry.
        position.exit_price = (
            exit_price if float(position.shares or 0.0) else position.entry_price
        )
        position.exit_criteria_met = criteria
        deferred, _ = await book_live_exit(registry, config, position)
        try:
            registry.save_simulated_position(position)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "live resolution persist failed position_id=%s: %s", position.position_id, exc
            )
            out["skipped"] += 1
            continue
        if deferred:
            out["deferred"] += 1
        else:
            out["closed"] += 1
            _notify_close(position, config, source="reconcile")
    return still_open


async def _polymarket_wallet_items(registry: Any, config: Any) -> list[dict[str, Any]]:
    """The Deposit Wallet's Predexon position rows, or [] when unreadable."""
    # One wallet per owner, shared by all their agents. Resolved here rather
    # than read off the agent row: the control plane signs with this row, so
    # reconciling against anything else can only disagree with the venue.
    try:
        wallet = registry.load_user_wallet() or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "wallet reconcile skipped agent_id=%s: wallet read failed: %s",
            getattr(config, "agent_id", ""),
            exc,
        )
        return []
    address = str(wallet.get("wallet_address") or "").strip()
    if not address:
        logger.warning(
            "wallet reconcile skipped agent_id=%s: owner has no trading wallet",
            getattr(config, "agent_id", ""),
        )
        return []
    try:
        return await resolve_wallet_position_items(address, fresh=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "wallet reconcile fetch failed agent_id=%s: %s",
            getattr(config, "agent_id", ""),
            exc,
        )
        return []


async def _confirm_wallet_fills(
    registry: Any,
    config: Any,
    positions: list[SimulatedPosition],
    out: dict[str, int],
) -> None:
    """Confirm ``pending`` entries the owner's wallet proves filled."""
    from types import SimpleNamespace

    from trading.executor import LocalExecutor
    from trading.live import _maybe_place_target_sell
    from trading.sizing import take_profit_price

    if not any(_lower(p.live_order_status) == "pending" for p in positions):
        out["kept"] += len(positions)
        return
    items = await _polymarket_wallet_items(registry, config)
    # Empty payload: wrong address or a hole, not a flat book.
    if not items:
        return
    open_cids = open_condition_ids(items)
    open_by_cid = open_items_by_condition(items)
    for position in positions:
        decision = classify_against_wallet(
            position, open_cids=open_cids, open_by_cid=open_by_cid
        )
        if decision.action != ACTION_CONFIRM:
            out["kept"] += 1
            continue
        apply_decision(position, decision)
        # The entry filled after the order rested, so its take-profit could not
        # be placed at entry time. Place it now, against the confirmed shares.
        if take_profit_price(position.exit_plan) is not None and not str(
            position.target_sell_order_id or ""
        ).strip():
            position.target_sell_order_id = await _maybe_place_target_sell(
                SimpleNamespace(config=config), LocalExecutor(registry), position
            )
        try:
            registry.save_simulated_position(position)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "wallet reconcile persist failed position_id=%s: %s",
                position.position_id,
                exc,
            )
            out["skipped"] += 1
            continue
        out["confirmed"] += 1


def open_positions_by_agent(registry: Any) -> dict[str, list[SimulatedPosition]] | None:
    """Every open position this user holds, grouped by agent, in ONE read.

    ``None`` when the read failed, so a caller can fall back to per-agent reads
    rather than treat an outage as "no open positions".
    """
    try:
        rows = registry.list_simulated_positions(status="open")
    except Exception as exc:  # noqa: BLE001
        logger.warning("reconcile open-positions read failed: %s", exc)
        return None
    grouped: dict[str, list[SimulatedPosition]] = {}
    for position in rows:
        grouped.setdefault(str(position.agent_id or ""), []).append(position)
    return grouped


def condition_ids_of(positions: list[SimulatedPosition]) -> list[str]:
    """Unique lowercase condition ids, first-seen order."""
    ids: list[str] = []
    seen: set[str] = set()
    for position in positions:
        cid = str(position.condition_id or "").strip().lower()
        if cid and cid not in seen:
            seen.add(cid)
            ids.append(cid)
    return ids


def _open_condition_ids_for(registry: Any, agent_id: str) -> list[str]:
    try:
        open_rows = registry.list_simulated_positions(
            agent_id=agent_id, status="open"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("reconcile list failed agent_id=%s: %s", agent_id, exc)
        return []
    ids: list[str] = []
    seen: set[str] = set()
    for position in open_rows:
        cid = str(position.condition_id or "").strip().lower()
        if cid and cid not in seen:
            seen.add(cid)
            ids.append(cid)
    return ids


def _paper_exit_decision(
    position: SimulatedPosition,
    row: dict[str, Any],
    policy: Any,
) -> tuple[str, float, Any, float] | None:
    """``(reason, exit_price, criteria, cost_bps)`` if this row should close now."""
    resolved = resolution(position, row)
    if resolved is not None:
        reason, exit_price, criteria = resolved
        return reason, exit_price, criteria, entry_leg_cost_bps(policy)
    crossed = level_crossed(position, row)
    if crossed is None:
        return None
    reason, exit_price, criteria = crossed
    return reason, exit_price, criteria, round_trip_cost_bps(policy)


def _still_open(registry: Any, position: SimulatedPosition) -> SimulatedPosition | None:
    """The stored row for ``position`` if it is still the open one, else ``None``.

    Positions handed in by a caller were read before the snapshot fetch, so a
    stop exit or a manual close may have landed since. Closing from that stale
    copy would book the P&L twice; re-reading just before the write — rare, only
    when a close is actually about to happen — keeps the check as fresh as the
    per-agent read this replaced.
    """
    try:
        fresh = registry.find_simulated_position(
            agent_id=position.agent_id, condition_id=position.condition_id
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "paper reconcile recheck failed position_id=%s: %s", position.position_id, exc
        )
        return None
    if (
        fresh is None
        or _lower(fresh.status) != "open"
        or str(fresh.position_id or "") != str(position.position_id or "")
    ):
        return None
    return fresh


async def reconcile_paper_agent(
    registry: Any,
    config: Any,
    *,
    market_snapshots: dict[str, dict[str, Any]] | None = None,
    positions: list[SimulatedPosition] | None = None,
) -> dict[str, int]:
    """Close a non-Active paper agent's rows on page reload.

    Resolution closes at the resolution price, charged the entry leg. A
    take-profit or stop-loss the current price has crossed closes at that
    level, not at the current price, charged the full round trip. Unreadable
    prices leave the row open; still-open rows are not written.
    """
    out = {"closed": 0, "deferred": 0, "kept": 0, "skipped": 0}
    if normalize_trading_mode(getattr(config, "trading_mode", "paper")) != "paper":
        return out
    snapshots = {k.lower(): v for k, v in (market_snapshots or {}).items()}
    policy = getattr(config, "scoring_policy", None)

    supplied = positions is not None
    if positions is None:
        try:
            positions = registry.list_simulated_positions(
                agent_id=config.agent_id, status="open"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("paper reconcile list failed: %s", exc)
            return out

    for position in positions:
        row = snapshots.get(_lower(position.condition_id))
        if not isinstance(row, dict):
            out["kept"] += 1
            continue
        decision = _paper_exit_decision(position, row, policy)
        if decision is None:
            note_if_overdue(position, row)
            out["kept"] += 1
            continue
        if supplied:
            fresh = _still_open(registry, position)
            if fresh is None:
                out["skipped"] += 1
                continue
            position = fresh
            decision = _paper_exit_decision(position, row, policy)
            if decision is None:
                out["kept"] += 1
                continue
        reason, exit_price, criteria, cost_bps = decision
        close_position(
            position,
            exit_price=exit_price,
            exit_reason=reason,
            exit_criteria_met=criteria,
            cost_bps=cost_bps,
        )
        try:
            registry.save_simulated_position(position)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "paper reconcile persist failed position_id=%s: %s",
                position.position_id,
                exc,
            )
            out["skipped"] += 1
            continue
        out["closed"] += 1
        _notify_close(position, config, source="reconcile")
    if out["closed"]:
        logger.info(
            "paper reconcile agent_id=%s closed=%s kept=%s",
            config.agent_id,
            out["closed"],
            out["kept"],
        )
    return out


def _reconcile_key(config: Any) -> str:
    return f"{getattr(config, 'user_id', '')}:{getattr(config, 'agent_id', '')}"


async def _reconcile_agent_body(
    registry: Any,
    config: Any,
    *,
    market_snapshots: dict[str, dict[str, Any]] | None = None,
    positions: list[SimulatedPosition] | None = None,
) -> dict[str, int]:
    mode = normalize_trading_mode(getattr(config, "trading_mode", "paper"))
    if mode == "live":
        return await reconcile_live_agent(
            registry, config, market_snapshots=market_snapshots, settle_resolved=True
        )
    return await reconcile_paper_agent(
        registry,
        config,
        market_snapshots=market_snapshots,
        positions=positions,
    )


def book_worker_runs(config: Any) -> bool:
    """Whether this agent is dispatchable, so its reserved book worker owns its book.

    The same test the dispatcher's pause fence uses: ``status`` Active.
    ``trading_paused`` does not stop wakes, so it does not count here.
    """
    from agents.config import normalize_status_value

    return normalize_status_value(getattr(config, "status", "Active")) == "Active"


async def reconcile_agent(
    registry: Any,
    config: Any,
    *,
    market_snapshots: dict[str, dict[str, Any]] | None = None,
    positions: list[SimulatedPosition] | None = None,
) -> dict[str, int]:
    """Reconcile one agent (page reload or sweep). Rebuild the GET after this.

    Does nothing for an Active agent (see the module docstring). Simultaneous
    ``/state`` and ``/open-markets`` polls for the same user/agent share one run
    rather than independently saving the same rows.

    ``positions`` are the agent's open rows when the caller already read them
    (one read for every agent, instead of one per agent). Only a paper agent
    uses them, and re-reads a row just before closing it; a live agent's
    reconcile touches the exchange and always reads its own rows.
    """
    if book_worker_runs(config):
        return {"closed": 0, "deferred": 0, "kept": 0, "skipped": 0}
    key = _reconcile_key(config)
    async with _reconcile_guard:
        task = _reconcile_inflight.get(key)
        if task is None or task.done():
            task = asyncio.create_task(
                _reconcile_agent_body(
                    registry,
                    config,
                    market_snapshots=market_snapshots,
                    positions=positions,
                )
            )
            _reconcile_inflight[key] = task
    try:
        return await task
    finally:
        async with _reconcile_guard:
            current = _reconcile_inflight.get(key)
            if current is task and task.done():
                _reconcile_inflight.pop(key, None)


async def reconcile_registry(registry: Any) -> None:
    """Page-reload reconcile for every non-Active agent on this registry. Fail-open.

    Skips an agent reconciled recently (``reconcile_due``) before any read or
    snapshot fetch, and reads every due agent's open positions in one query. If
    that read fails each agent reads its own, and one whose rows cannot be read
    is left alone rather than treated as holding nothing.
    """
    try:
        agents = registry.list_agents()
    except Exception as exc:  # noqa: BLE001
        logger.warning("wallet reconcile list_agents failed: %s", exc)
        return
    due = [c for c in agents if not book_worker_runs(c) and reconcile_due(c)]
    if not due:
        return
    from agents.live_marks import fetch_market_rows_by_condition_id

    by_agent = open_positions_by_agent(registry)
    for config in due:
        if by_agent is not None:
            positions = by_agent.get(config.agent_id, [])
        else:
            try:
                positions = registry.list_simulated_positions(
                    agent_id=config.agent_id, status="open"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "reconcile list failed agent_id=%s: %s", config.agent_id, exc
                )
                continue
        ids = condition_ids_of(positions)
        snapshots: dict[str, dict[str, Any]] = {}
        if ids:
            try:
                snapshots = await fetch_market_rows_by_condition_id(ids)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "reconcile snapshots failed agent_id=%s: %s",
                    getattr(config, "agent_id", ""),
                    exc,
                )
        result = await reconcile_agent(
            registry, config, market_snapshots=snapshots, positions=positions
        )
        mark_checked(config, result, ids=ids, snapshots=snapshots)
