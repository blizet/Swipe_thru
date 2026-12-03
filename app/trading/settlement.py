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

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from trading.domain.models import MarketNotTradableError, OrderRequest
from trading.pricing import (
    PriceOutOfRangeError,
    outcome_price,
    round_to_tick,
    yes_price_from_outcome,
)
from trading.sizing import normalize_side

logger = logging.getLogger(__name__)

#: Booked and closed.
EXIT_CLOSED = "closed"
#: Filled, but the venue withheld the price — finish on a later reconcile.
EXIT_CLOSING = "closing"
#: Nothing safe to book. The position stays open, awaiting settlement.
EXIT_DEFERRED = "deferred"


@dataclass
class ExitOutcome:
    status: str
    exit_price_yes: float | None = None
    exit_order_id: str = ""
    filled_shares: float | None = None
    reason: str = ""

    @property
    def is_closed(self) -> bool:
        return self.status == EXIT_CLOSED


def _deferred(reason: str) -> ExitOutcome:
    return ExitOutcome(status=EXIT_DEFERRED, reason=reason)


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
    position.target_sell_order_id = ""
    return ""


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
    from fleet.route_store import get_route_store
    from trading.submissions import replay_submission

    shares = getattr(position, "shares", None) or 0
    submission_key = f"{position.position_id}:exit:{Decimal(str(shares)).normalize()}"
    store = get_route_store()
    if store is not None:
        import asyncio
        from trading.domain.order_state import OrderStatus

        # A positively refused, zero-fill attempt may be retried. Follow a
        # deterministic chain so concurrent callers claim the same next attempt.
        for _ in range(100):
            prior = await asyncio.to_thread(store.get_order_submission, submission_key)
            if prior is None:
                break
            try:
                request = OrderRequest.model_validate(prior["request"])
                record = await replay_submission(store, user_id=config.user_id,
                                                 agent_id=config.agent_id, request=request)
                if record.fill_price is None and record.exchange_order_id:
                    refreshed = await executor.get_order(config, record.exchange_order_id)
                    if refreshed is not None:
                        record = refreshed
            except Exception as exc:
                return _deferred(f"exit requires venue reconciliation: {exc}")
            if record.filled_size == 0 and record.status in {OrderStatus.FAILED, OrderStatus.CANCELLED}:
                submission_key = f"{position.position_id}:exit:{Decimal(str(shares)).normalize()}:retry:{record.id}"
                continue
            return exit_outcome(record, normalize_side(position.side))
        else:
            return _deferred("exit retry chain requires venue reconciliation")
    failure = await cancel_resting_sell(executor, config, position)
    if failure:
        return _deferred(failure)

    token_id = str(getattr(position, "token_id", "") or "")
    shares = getattr(position, "shares", None) or 0
    side = normalize_side(getattr(position, "side", "yes"))
    intended = getattr(position, "exit_price", None)

    if not token_id or float(shares) <= 0:
        # Never confirmed on the venue, so there is nothing to unwind.
        if intended is None:
            return _deferred("no confirmed inventory and no price to book")
        return ExitOutcome(status=EXIT_CLOSED, exit_price_yes=float(intended))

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
        return _deferred(f"FAK exit {order_id or '?'} returned no fill")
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
        if outcome.filled_shares and outcome.filled_shares < float(position.shares or 0):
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
        position.target_sell_order_id = ""
        return "", outcome.exit_order_id or ""
    if outcome.status == EXIT_CLOSING:
        position.exchange_order_id = outcome.exit_order_id
        position.live_order_status = STATUS_CLOSING
        return "exit filled without a reported price; awaiting reconcile", outcome.exit_order_id or ""
    position.live_order_status = STATUS_PENDING_SETTLEMENT
    return outcome.reason or "live exit deferred", ""


def book_partial_exit(position: Any, outcome: ExitOutcome) -> None:
    """Debit sold shares and their cost, preserving the unsold position."""
    from trading.pricing import outcome_price

    if outcome.exit_order_id and any(
        e.get("type") == "partial_exit" and e.get("order_id") == outcome.exit_order_id
        for e in position.lifecycle_events
    ):
        return
    held = Decimal(str(position.shares))
    sold = Decimal(str(outcome.filled_shares))
    if not 0 < sold < held or outcome.exit_price_yes is None:
        raise ValueError("partial exit requires a priced fill smaller than inventory")
    cost = Decimal(str(position.stake_usd)) * sold / held
    proceeds = sold * outcome_price(outcome.exit_price_yes, normalize_side(position.side))
    position.lifecycle_events = [*position.lifecycle_events, {
        "type": "partial_exit", "order_id": outcome.exit_order_id,
        "shares": float(sold), "cost_usd": float(cost), "proceeds_usd": float(proceeds),
    }]
    position.realized_pnl_usd = float(Decimal(str(position.realized_pnl_usd or 0)) + proceeds - cost)
    position.stake_usd = float(Decimal(str(position.stake_usd)) - cost)
    position.shares = float(held - sold)
    position.live_order_status = "partial"
    position.exit_price = None
    position.target_sell_order_id = ""
