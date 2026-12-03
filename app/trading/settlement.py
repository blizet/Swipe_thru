"""Venue-side unwind of one live position: cancel, then sell or redeem.

Every live close goes through ``book_live_exit``: the book worker's exits and
settlement exits (``trading.intent_processor``), the owner's close button
(``agents.settle_agent.close_position_on_demand``), and a paused agent's page
reload (``agents.wallet_reconcile``). One path means they all agree on when a
close is real.

A resolved market stops accepting orders, so the old "sell it with a FAK"
assumption could never fill. Proceeds on a resolved market are claimed by
redemption; when the installed SDK cannot redeem, the position stays open and
flagged rather than being booked at a price nobody paid.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from trading.domain.models import MarketNotTradableError, OrderRequest
from trading.pricing import (
    PriceOutOfRangeError,
    outcome_price,
    round_to_tick,
    yes_price_from_outcome,
)
from trading.sizing import normalize_side, polymarket_size

logger = logging.getLogger(__name__)

#: Booked and closed.
EXIT_CLOSED = "closed"
#: Filled, but the venue withheld the price — finish on a later reconcile.
EXIT_CLOSING = "closing"
#: Nothing safe to book. The position stays open, awaiting settlement.
EXIT_DEFERRED = "deferred"
#: Starts a deferral's reason when only a check on the venue can move it on.
NEEDS_RECONCILIATION = "exit requires venue reconciliation"
#: Refused sells one exit sends before it stops, and the wait between them.
_EXIT_MAX_ATTEMPTS = 100
_EXIT_RETRY_WAIT_S = 30.0


@dataclass
class ExitOutcome:
    status: str
    exit_price_yes: float | None = None
    exit_order_id: str = ""
    filled_shares: float | None = None
    reason: str = ""
    #: Why the entry buy may still add shares: it could not be confirmed stopped.
    #: The sell still books, but the row stays open to track that buy.
    entry_open: str = ""

    @property
    def is_closed(self) -> bool:
        return self.status == EXIT_CLOSED


def _deferred(reason: str) -> ExitOutcome:
    return ExitOutcome(status=EXIT_DEFERRED, reason=reason)


def clear_target(position: Any) -> None:
    """Empty the position's take-profit id, and have its next save write that."""
    clear = getattr(position, "clear_target_sell", None)
    if clear is not None:
        clear()
    else:
        position.target_sell_order_id = ""


def _sellable(shares: Any) -> bool:
    """Whether any of ``shares`` can be sent: the CLOB floors a size to its grid.

    What is left under one step after a sale is not inventory; no order can
    ever move it.
    """
    return polymarket_size(Decimal(str(shares or 0))) > 0


async def cancel_resting_sell(executor: Any, config: Any, position: Any) -> str:
    """Pull the take-profit order. Returns "" on success, else a reason."""
    order_id = str(getattr(position, "target_sell_order_id", "") or "")
    if not order_id:
        return ""
    try:
        result = await executor.cancel_order(config, order_id)
    except Exception as exc:  # noqa: BLE001
        return f"resting sell {order_id} could not be cancelled: {exc}"
    if not result.success:
        return f"resting sell {order_id} could not be cancelled: {result.message}"
    clear_target(position)
    await _journal_cancelled_sell(config, position, order_id)
    return ""


async def _journal_cancelled_sell(config: Any, position: Any, order_id: str) -> None:
    """Mark the cancelled sell in the journal, so its target can be placed again."""
    from fleet.route_store import get_route_store
    from trading.domain.order_state import OrderStatus

    try:
        store = get_route_store()
        if store is None:
            return
        rows = await asyncio.to_thread(
            store.list_target_submissions, position.position_id,
            user_id=config.user_id, agent_id=config.agent_id,
        )
        for row in rows:
            record = row.get("record") or {}
            if record.get("exchange_order_id") == order_id:
                # Flagged: a sell we pulled on purpose is not a refused attempt,
                # and must not count against the restore budget.
                await asyncio.to_thread(
                    store.record_order_cancelled, row["idempotency_key"],
                    {**record, "status": OrderStatus.CANCELLED.value,
                     "raw": {**(record.get("raw") or {}), "cancelled_by_us": True}},
                )
    except Exception as exc:  # noqa: BLE001 - the venue's own answer is checked later too
        logger.warning("could not journal cancelled sell order_id=%s: %s", order_id, exc)


async def cancel_entry_remainder(executor: Any, config: Any, position: Any) -> str:
    """Pull what is left of the entry buy. "" when none of it rests, else a reason.

    A position can close while part of its buy still rests; a later fill would be
    shares no row tracks. The buy may also have filled more since the row was
    saved, so its final fills are read and added to ``position.shares`` before
    anything is sold or booked against them.
    """
    from trading.domain.order_state import OrderStatus

    order_id = str(getattr(position, "exchange_order_id", "") or "")
    # ``matched`` has nothing left; ``closing`` holds the exit's order id here.
    status = str(getattr(position, "live_order_status", "") or "")
    if not order_id or status in {"matched", "closing", "closed"}:
        return ""
    result = None
    failure = ""
    try:
        result = await executor.cancel_order(config, order_id)
    except Exception as exc:  # noqa: BLE001
        failure = str(exc)
    # No reply body: the gateway reports a call that never got an answer, or the
    # venue turned the cancel away with an error (as it may for an order that is
    # already filled). The order itself says which.
    unanswered = result is None or (not result.success and not result.raw)
    message = failure or (result.message if result is not None else "") or ""
    # Cancelled, refused, or never answered: read what the buy has in the end. A
    # buy that could not be pulled may still have filled since the row was saved.
    try:
        record = await executor.get_order(config, order_id)
    except Exception as exc:  # noqa: BLE001
        return f"entry order {order_id} could not be cancelled: {failure or exc}"
    if record is None:
        # The cancel just went through, so the order exists and its last fills
        # are only unread. Read again on the next pass. (Unreadable after a
        # refused cancel is taken as gone, as before: nothing more is known.)
        if result is not None and result.success:
            return f"entry order {order_id} was cancelled but its final fills could not be read"
        if unanswered:
            return f"entry order {order_id} could not be cancelled: {message}"
        return ""
    unbooked = fold_entry_fills(position, record)
    if record.status in {OrderStatus.LIVE, OrderStatus.SUBMITTED}:
        return f"entry order {order_id} is still resting: {message}"
    if not (result is not None and result.success) and not _entry_over(record):
        # The cancel did not go through, and the read does not say the order is
        # finished (CREATED, UNKNOWN): it may still rest.
        return f"entry order {order_id} could not be cancelled and reads {record.status.value}: {message}"
    if unbooked:
        return f"entry order {order_id} {unbooked}"
    if float(getattr(position, "shares", None) or 0) > 0:
        position.live_order_status = "matched"  # stopped: nothing of the buy is left
    return ""


def _entry_over(record: Any) -> bool:
    """Whether a read order is finished: filled, cancelled or failed, whatever its label."""
    from trading.domain.order_state import OrderStatus

    return record.fully_filled or record.status in {
        OrderStatus.FILLED, OrderStatus.MATCHED, OrderStatus.CANCELLED, OrderStatus.FAILED,
    }


def _limit_price(record: Any) -> Decimal | None:
    """The order's limit: the most a buy can have paid per share.

    A record read back from the venue carries it only in the venue's own reply.
    """
    value = getattr(record, "price", None) or (getattr(record, "raw", None) or {}).get("price")
    try:
        price = Decimal(str(value))
    except ArithmeticError:
        return None
    return price if price.is_finite() and 0 < price <= 1 else None


def fold_entry_fills(position: Any, record: Any) -> str:
    """Add entry fills the row has not booked yet. Never removes shares.

    The row's shares were set from the buy's fills when it was saved; shares
    sold since are in its ``partial_exit`` events. Anything the buy filled
    beyond both is new inventory. The venue's average is over the WHOLE buy, so
    the new shares cost the buy's total value less what the row already booked
    for it, held and sold shares alike (4 at 0.40 then 4 at 0.60 average 0.50,
    but the last 4 cost 2.40, not 2.00). With no average the limit, the most a
    share can have cost, stands in. Returns "" once the row holds every fill,
    else why it cannot.
    """
    from trading.pricing import yes_price_from_outcome

    sales = [
        e for e in getattr(position, "lifecycle_events", None) or []
        if e.get("type") == "partial_exit"
    ]
    sold = sum(Decimal(str(e.get("shares") or 0)) for e in sales)
    held = Decimal(str(position.shares or 0))
    extra = Decimal(str(record.filled_size)) - held - sold
    if extra <= Decimal("0.000001"):
        return ""
    fill = record.fill_price
    price = fill or _limit_price(record)
    if price is None:
        return f"bought {extra} more shares at no readable price"
    shares = held + extra
    # With nothing held the row's stake is the budget asked for, not a cost.
    basis = Decimal(str(position.stake_usd or 0)) if held > 0 else Decimal(0)
    cost = extra * Decimal(str(price))
    if fill is not None:
        booked = basis + sum(Decimal(str(e.get("cost_usd") or 0)) for e in sales)
        remainder = Decimal(str(fill)) * Decimal(str(record.filled_size)) - booked
        if remainder > 0:  # not, when the books disagree with the venue: keep the plain price
            cost = remainder
    stake = basis + cost
    logger.warning(
        "entry filled %s more shares since it was booked position_id=%s",
        extra, getattr(position, "position_id", ""),
    )
    position.shares = float(shares)
    position.stake_usd = float(stake)
    # P&L reads shares as stake / entry, so the entry is the average paid.
    position.entry_price = float(
        yes_price_from_outcome(stake / shares, normalize_side(position.side))
    )
    return ""


def _row_age_s(row: dict[str, Any]) -> float | None:
    stamp = str(row.get("updated_at") or row.get("created_at") or "")
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return time.time() - parsed.timestamp()


async def exit_live_position(
    executor: Any,
    config: Any,
    position: Any,
) -> ExitOutcome:
    """Unwind one live position against the venue.

    ``position.exit_price`` is read as the intended exit in YES terms (the
    resolution price for a settled market, the agent's target otherwise) and is
    used both as the slippage reference and as the booked price when the exit
    needs no order.
    """
    leftover = await cancel_entry_remainder(executor, config, position)
    if leftover:
        # With nothing held, closing the row would orphan the resting buy. With
        # shares held, getting out of them comes first, and the row stays open
        # on that buy until it is confirmed stopped (``ExitOutcome.entry_open``).
        if not _sellable(getattr(position, "shares", None)):
            return _deferred(leftover)
        logger.warning("exit proceeds position_id=%s: %s", position.position_id, leftover)
    outcome = await _sell_or_redeem(executor, config, position)
    if leftover and outcome.status != EXIT_DEFERRED:
        # Closed by a sale or a redemption alike, or filled unpriced: the buy may
        # still add shares, so the row is not closed over it.
        outcome.entry_open = leftover
    return outcome


def _exit_key(position: Any) -> str:
    """The exit sell's submission key for the shares held now.

    The shape a sell was journalled under must not change, or one sent but not
    yet booked would be sent again: ``exit:<shares>``, plus ``after:<n>`` once
    ``n`` sales emptied the row while its buy rested. A suffix is added only
    where that key would repeat: the same count can come round again while the
    buy still fills (sell 4 of 8, receive 4 more, 8 held again), and the first
    sale's record would be replayed instead of a new sell sent. Sales booked
    before ``held_before`` was recorded add nothing, so their keys are unchanged.
    """
    shares = Decimal(str(getattr(position, "shares", None) or 0)).normalize()
    events = getattr(position, "lifecycle_events", None) or []
    drained = sum(1 for e in events if e.get("entry_order_open"))
    key = f"{position.position_id}:exit:{shares}" + (f":after:{drained}" if drained else "")
    sold_at_this_count = sum(
        1 for e in events
        if e.get("type") == "partial_exit" and not e.get("entry_order_open")
        and e.get("held_before") is not None
        and Decimal(str(e["held_before"])).normalize() == shares
    )
    return key + (f":resold:{sold_at_this_count}" if sold_at_this_count else "")


def unresolved_entry_order(position: Any) -> str:
    """The entry buy an unpriced exit left unconfirmed and nothing has settled since."""
    pending = ""
    for event in getattr(position, "lifecycle_events", None) or []:
        if event.get("type") == "entry_unconfirmed":
            pending = str(event.get("order_id") or "")
        elif "entry_order_open" in event:
            pending = ""  # a sale since kept the row open on its buy
    return pending


def sold_out_event(position: Any) -> dict[str, Any] | None:
    """The sale that emptied this row while its buy rested, with its price and reason."""
    for event in reversed(getattr(position, "lifecycle_events", None) or []):
        if event.get("entry_order_open"):
            return event
    return None


def _sold_out_price(position: Any) -> float | None:
    """The YES price of the sale that emptied this row while its buy rested."""
    event = sold_out_event(position)
    return None if event is None else event.get("exit_price_yes")


async def _sell_or_redeem(executor: Any, config: Any, position: Any) -> ExitOutcome:
    from fleet.route_store import get_route_store
    from trading.submissions import SubmissionUncertain, replay_submission

    shares = getattr(position, "shares", None) or 0
    submission_key = _exit_key(position)
    store = get_route_store()
    if store is not None:
        from trading.domain.order_state import OrderStatus

        # A positively refused, zero-fill attempt may be retried. Follow a
        # deterministic chain so concurrent callers claim the same next attempt.
        refused: dict[str, Any] | None = None
        for _ in range(_EXIT_MAX_ATTEMPTS):
            prior = await asyncio.to_thread(store.get_order_submission, submission_key)
            if prior is None:
                age = None if refused is None else _row_age_s(refused)
                if age is not None and age < _EXIT_RETRY_WAIT_S:
                    return _deferred("waiting before retrying a refused exit sell")
                break
            try:
                request = OrderRequest.model_validate(prior["request"])
                record = await replay_submission(store, user_id=config.user_id,
                                                 agent_id=config.agent_id, request=request)
                if record.fill_price is None and record.exchange_order_id:
                    refreshed = await executor.get_order(config, record.exchange_order_id)
                    if refreshed is not None:
                        record = refreshed
            except SubmissionUncertain as exc:
                return _deferred(f"{NEEDS_RECONCILIATION}: {exc}")
            except Exception as exc:
                return _deferred(f"exit order lookup failed: {exc}")
            if record.filled_size == 0 and record.status in {OrderStatus.FAILED, OrderStatus.CANCELLED}:
                submission_key = f"{_exit_key(position)}:retry:{record.id}"
                refused = prior
                continue
            return exit_outcome(record, normalize_side(position.side))
        else:
            return _deferred(f"{NEEDS_RECONCILIATION}: {_EXIT_MAX_ATTEMPTS} sells were refused")
    failure = await cancel_resting_sell(executor, config, position)
    if failure:
        return _deferred(failure)

    token_id = str(getattr(position, "token_id", "") or "")
    shares = getattr(position, "shares", None) or 0
    side = normalize_side(getattr(position, "side", "yes"))
    intended = getattr(position, "exit_price", None)

    if not token_id or not _sellable(shares):
        # Nothing to unwind: never confirmed on the venue, or sold out earlier,
        # in which case the row closes at what that sale got.
        price = _sold_out_price(position)
        if price is None:
            price = intended
        if price is None:
            return _deferred("no confirmed inventory and no price to book")
        return ExitOutcome(status=EXIT_CLOSED, exit_price_yes=float(price))

    try:
        market = await executor.resolve_market(
            config, condition_id=position.condition_id, side=side
        )
    except Exception as exc:  # noqa: BLE001
        return _deferred(f"market lookup failed: {exc}")

    if not market.tradable:
        return await redeem_position(executor, config, position)

    reference: Decimal | None = None
    if intended is not None:
        try:
            reference = round_to_tick(
                outcome_price(intended, side), market.tick_size, side="SELL"
            )
        except PriceOutOfRangeError as exc:
            logger.warning(
                "exit reference unusable position_id=%s: %s",
                getattr(position, "position_id", ""),
                exc,
            )

    try:
        record = await executor.execute_order(
            config,
            OrderRequest(
                token_id=token_id,
                condition_id=position.condition_id,
                market_id=market.market_id,
                side="SELL",
                # A FAK is submitted without a price, so this reference is the
                # only thing bounding its slippage. See TradingService.
                price=reference,
                size=Decimal(str(shares)),
                order_type="FAK",
                # All callers closing this inventory use the same key, including
                # a retry after a lost venue response or failed database write.
                idempotency_key=submission_key,
            ),
            # Selling returns pUSD rather than claiming it — see the target
            # sell in ``live.py``. No reservation.
            stake_usd=None,
        )
    except MarketNotTradableError:
        return await redeem_position(executor, config, position)
    except Exception as exc:  # noqa: BLE001
        return _deferred(f"FAK exit failed: {exc}")

    return exit_outcome(record, side)


def exit_outcome(record: Any, side: str) -> ExitOutcome:
    order_id = str(record.exchange_order_id or "")
    if record.filled_size <= 0:
        why = f": {record.refusal_message}" if record.ended_unfilled else ""
        return _deferred(f"FAK exit {order_id or '?'} returned no fill{why}")
    if record.partially_filled:
        logger.warning(
            "exit partially filled order_id=%s filled=%s of %s",
            order_id,
            record.filled_size,
            record.size,
        )
    fill = record.fill_price
    if fill is None:
        logger.warning(
            "exit order %s filled without a reported price; deferring the close",
            order_id,
        )
        return ExitOutcome(
            status=EXIT_CLOSING,
            exit_order_id=order_id,
            filled_shares=float(record.filled_size),
        )
    return ExitOutcome(
        status=EXIT_CLOSED,
        exit_price_yes=float(yes_price_from_outcome(fill, side)),
        exit_order_id=order_id,
        filled_shares=float(record.filled_size),
    )


async def redeem_position(executor: Any, config: Any, position: Any) -> ExitOutcome:
    """Claim proceeds on a market that no longer trades."""
    try:
        redeemed = await executor.redeem(config, condition_id=position.condition_id)
    except Exception as exc:  # noqa: BLE001
        return _deferred(f"redeem failed: {exc}")
    if not redeemed:
        return _deferred("market is closed and redemption is unavailable")
    intended = getattr(position, "exit_price", None)
    if intended is None:
        return _deferred("redeemed but no settlement price is known yet")
    return ExitOutcome(status=EXIT_CLOSED, exit_price_yes=float(intended))


async def book_live_exit(registry: Any, config: Any, position: Any) -> tuple[str, str]:
    """Unwind one live position on the venue, then book it on ``position``.

    Returns ``(reason, exit_order_id)``: reason is "" when the position closed,
    otherwise why it is still open. The caller persists ``position``. The
    order id lets a caller report the fill that closed the row; "" when unknown.
    ``position.exit_price`` is the intended YES exit — see ``exit_live_position``.
    """
    from trading.executor import LocalExecutor

    outcome = await exit_live_position(LocalExecutor(registry), config, position)
    return apply_exit_outcome(position, outcome)


def apply_exit_outcome(position: Any, outcome: ExitOutcome) -> tuple[str, str]:
    """Book only observed proceeds; also used to finish an unpriced exit later."""
    from trading.live import STATUS_CLOSED, STATUS_CLOSING, STATUS_PENDING_SETTLEMENT
    from trading.simulation import close_position

    if outcome.is_closed and outcome.exit_price_yes is not None:
        pending_buy = unresolved_entry_order(position)
        if pending_buy and not outcome.entry_open:
            # An earlier unpriced exit left this buy unconfirmed; its id is back.
            outcome.entry_open = f"entry order {pending_buy} was unconfirmed when the exit filled"
            position.exchange_order_id = pending_buy
        held = Decimal(str(position.shares or 0))
        filled = Decimal(str(outcome.filled_shares or 0))
        partial = filled > 0 and _sellable(held - filled)
        if outcome.entry_open and held > 0 and not partial:
            # Everything held is sold, but the buy may still fill: the row stays
            # open on it, with nothing held, until it is confirmed stopped.
            book_partial_exit(position, outcome, entry_order_open=True)
            return f"sold every held share; {outcome.entry_open}", outcome.exit_order_id
        if partial:
            book_partial_exit(position, outcome)
            return "exit partially filled; remaining inventory is still open", outcome.exit_order_id
        prior_pnl = float(position.realized_pnl_usd or 0)
        prior_cost = sum(float(e.get("cost_usd") or 0) for e in position.lifecycle_events
                         if e.get("type") == "partial_exit")
        close_position(
            position,
            exit_price=outcome.exit_price_yes,
            exit_reason=position.exit_reason or "market_closed",
            exit_criteria_met=list(position.exit_criteria_met or []),
        )
        position.realized_pnl_usd = round(prior_pnl + position.realized_pnl_usd, 6)
        position.stake_usd += prior_cost
        position.realized_pnl_pct = (
            round(position.realized_pnl_usd / position.stake_usd * 100, 2)
            if position.stake_usd else 0.0
        )
        position.live_order_status = STATUS_CLOSED
        clear_target(position)
        return "", outcome.exit_order_id or ""
    if outcome.status == EXIT_CLOSING:
        if outcome.entry_open and position.exchange_order_id:
            # ``closing`` keeps the exit's id in this field, so the buy's id
            # goes on an event, and the close that follows keeps the row open
            # on it (see ``unresolved_entry_order``).
            position.lifecycle_events = [*position.lifecycle_events, {
                "type": "entry_unconfirmed", "order_id": position.exchange_order_id,
                "reason": outcome.entry_open,
            }]
        position.exchange_order_id = outcome.exit_order_id
        position.live_order_status = STATUS_CLOSING
        return "exit filled without a reported price; awaiting reconcile", outcome.exit_order_id or ""
    position.live_order_status = STATUS_PENDING_SETTLEMENT
    return outcome.reason or "live exit deferred", ""


def book_partial_exit(
    position: Any, outcome: ExitOutcome, *, entry_order_open: bool = False
) -> None:
    """Debit sold shares and their cost, preserving the unsold position.

    ``entry_order_open``: every held share was sold while the entry buy may
    still fill. The row keeps that buy's id with nothing held. The sale's price
    goes on the event, to close the row with once the buy is confirmed stopped;
    ``exit_price`` is the intended price of the NEXT sale, and shares the buy
    adds later must not be floored at, or redeemed at, an old one.
    """
    from trading.pricing import outcome_price

    if outcome.exit_order_id and any(
        e.get("type") == "partial_exit" and e.get("order_id") == outcome.exit_order_id
        for e in position.lifecycle_events
    ):
        clear_target(position)  # booked already; the sell that filled is gone
        return
    held = Decimal(str(position.shares))
    sold = held if entry_order_open else Decimal(str(outcome.filled_shares))
    if not 0 < sold <= held or (sold == held and not entry_order_open) or outcome.exit_price_yes is None:
        raise ValueError("partial exit requires a priced fill smaller than inventory")
    cost = Decimal(str(position.stake_usd)) * sold / held
    proceeds = sold * outcome_price(outcome.exit_price_yes, normalize_side(position.side))
    event = {
        "type": "partial_exit", "order_id": outcome.exit_order_id,
        "shares": float(sold), "cost_usd": float(cost), "proceeds_usd": float(proceeds),
        "held_before": float(held),
    }
    if entry_order_open:
        event["entry_order_open"] = str(position.exchange_order_id or "")
        event["exit_price_yes"] = outcome.exit_price_yes
        event["exit_reason"] = position.exit_reason
        event["exit_criteria_met"] = list(position.exit_criteria_met or [])
    position.lifecycle_events = [*position.lifecycle_events, event]
    position.realized_pnl_usd = float(Decimal(str(position.realized_pnl_usd or 0)) + proceeds - cost)
    position.stake_usd = float(Decimal(str(position.stake_usd)) - cost)
    position.shares = float(held - sold)
    position.live_order_status = "partial"
    position.exit_price = None
    clear_target(position)


def awaiting_entry_stop(position: Any) -> bool:
    """Sold out while its entry buy could still fill; open until that buy stops."""
    return not _sellable(getattr(position, "shares", None)) and any(
        e.get("entry_order_open") for e in getattr(position, "lifecycle_events", None) or []
    )
