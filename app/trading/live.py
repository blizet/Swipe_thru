"""Live position helpers for the control plane: status vocabulary, fills, take-profit.

Every live order is placed by the control plane — entries and exits arrive as
the book and research workers' execution intents (``trading.intent_processor``),
closes go through ``trading.settlement.book_live_exit``. This module holds the
pieces those share: the lifecycle statuses of a live row, folding a venue fill
into the row, and resting the take-profit SELL.

Two conventions matter here and are easy to conflate:

* An **order** is priced in the token being traded. A NO token trades at
  ``1 - yes``.
* A **position row** stores ``entry_price`` / ``exit_price`` as the YES
  probability, because ``simulation.simulate_pnl`` and the exit-threshold
  helpers do the ``1 - price`` conversion themselves.

Every crossing between the two goes through ``trading.pricing``.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from trading.domain.models import OrderRecord, OrderRequest
from trading.pricing import yes_price_from_outcome
from trading.remote import OrderExecutor
from trading.sizing import normalize_side, take_profit_price

logger = logging.getLogger(__name__)

# Lifecycle of a live position row. ``pending`` means submitted with nothing
# confirmed, ``partial`` means some confirmed inventory and a live remainder,
# ``closing`` means the exit is filled but the venue has not told us the price
# yet, and ``pending_settlement`` means the market stopped trading before we
# could exit and the proceeds must be redeemed.
STATUS_SUBMITTING = "submitting"
STATUS_PENDING = "pending"
STATUS_PARTIAL = "partial"
STATUS_MATCHED = "matched"
STATUS_CLOSING = "closing"
STATUS_CLOSED = "closed"
STATUS_PENDING_SETTLEMENT = "pending_settlement"


def _position_side(position: Any) -> str:
    return normalize_side(getattr(position, "side", "yes"))


def _apply_fill(position: Any, record: OrderRecord, *, requested: Decimal) -> str:
    """Fold a submission response into the row and return its live status.

    An acknowledgement is not inventory. Only a reported ``filled_size`` is
    allowed to set the share count, otherwise a 10-share fill on a 100-share
    order would be booked, marked, and later sold as if all 100 existed.
    """
    position.exchange_order_id = str(record.exchange_order_id or "")
    if record.filled_size > 0:
        position.shares = float(record.filled_size)
        return STATUS_MATCHED if record.fully_filled else STATUS_PARTIAL
    position.shares = 0.0
    return STATUS_PENDING


def _record_entry_fill(position: Any, record: OrderRecord) -> None:
    """Overwrite the quoted entry with what the fill actually cost."""
    fill = record.fill_price
    if fill is None:
        return
    try:
        position.entry_price = float(yes_price_from_outcome(fill, _position_side(position)))
        if record.filled_size > 0:
            position.stake_usd = float(record.filled_size * fill)
    except (ArithmeticError, TypeError, ValueError) as exc:
        logger.warning("could not fold entry fill %s into YES terms: %s", fill, exc)


def target_sell_key(position: Any, target: float) -> str:
    """The submission key of a take-profit first placed for these shares."""
    return (
        f"{position.position_id}:target:{Decimal(str(target)).normalize()}:"
        f"{Decimal(str(position.shares)).normalize()}"
    )


async def _maybe_place_target_sell(
    state: Any,
    executor: OrderExecutor,
    position: Any,
    *,
    submission_key: str | None = None,
    on_refused: Callable[[OrderRecord], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
) -> str:
    """Rest a take-profit sell, but only against confirmed inventory.

    Returns "" when nothing rests. ``on_refused`` receives the record when the
    venue ended the sell unfilled, for a caller that has to report it.
    """
    target = take_profit_price(getattr(position, "exit_plan", None))
    if target is None:
        return ""
    token_id = str(getattr(position, "token_id", "") or "")
    shares = getattr(position, "shares", None)
    status = str(getattr(position, "live_order_status", "") or "")
    if not token_id or not shares or shares <= 0:
        return ""
    if str(getattr(position, "target_sell_order_id", "") or "").strip():
        # A partial row is revisited on every wake. A known resting sell needs
        # no new submission; missing IDs are recovered through the journal.
        return ""
    if status not in {STATUS_MATCHED, STATUS_PARTIAL}:
        # Selling against an unconfirmed buy would be a naked short.
        return ""
    try:
        record = await executor.execute_order(
            state.config,
            OrderRequest(
                token_id=token_id,
                condition_id=position.condition_id,
                side="SELL",
                # ``take_profit`` thresholds are already stated in the entered
                # outcome's own price, so this needs no YES/NO conversion.
                price=Decimal(str(target)),
                size=Decimal(str(shares)),
                order_type="GTC",
                idempotency_key=submission_key or target_sell_key(position, target),
            ),
            # A SELL of shares already owned returns pUSD; it does not claim
            # any. Reserving its notional against the wallet both starved the
            # shared pool while it rested and — because a GTC sell rests, and
            # nothing releases a resting hold — leaked that hold permanently.
            stake_usd=None,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "target sell failed agent_id=%s position_id=%s: %s",
            state.config.agent_id,
            position.position_id,
            exc,
        )
        if on_error is not None:
            on_error(exc)
        return ""
    if record.ended_unfilled:
        # A dead order's id must never be booked as the resting sell.
        logger.warning(
            "target sell refused agent_id=%s position_id=%s: %s",
            state.config.agent_id,
            position.position_id,
            record.refusal_message,
        )
        if on_refused is not None:
            on_refused(record)
        return ""
    return str(record.exchange_order_id or "")

