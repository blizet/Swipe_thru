"""Per-call live gateway. Arming is worker-level, not process TRADING_MODE."""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any
from uuid import uuid4

from trading.config import assert_live_armed, trading_kill_switch
from trading.clients.polymarket_adapter import PolymarketTrader
from trading.domain.models import (
    CancelResult,
    KillSwitchActiveError,
    OrderRecord,
    OrderRequest,
)
from trading.domain.order_state import OrderStatus

logger = logging.getLogger(__name__)


#: Field names seen across CLOB order payloads for a volume-weighted fill price.
_AVG_PRICE_FIELDS = (
    "average_price",
    "avg_price",
    "average_fill_price",
    "avg_fill_price",
    "matched_price",
    "price_matched",
)
#: Notional/size pairs to divide when no average price is reported directly.
_NOTIONAL_FIELDS = ("notional_matched", "matched_amount", "amount_matched")


def _dec(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    return Decimal(str(value))


def _opt_dec(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        parsed = Decimal(str(value))
        return parsed if parsed.is_finite() else None
    except (ArithmeticError, TypeError, ValueError):
        return None


def _pick(response: Any, raw: dict[str, Any], names: tuple[str, ...]) -> Any:
    for name in names:
        value = getattr(response, name, None)
        if value in (None, ""):
            value = raw.get(name)
        if value not in (None, ""):
            return value
    return None


def _fill(response: Any, raw: dict[str, Any], req: OrderRequest) -> tuple[Decimal, Decimal | None]:
    """SDK POST amounts are decimal shares/dollars, not signed-order base units.

    An acceptance may echo amounts even while resting. Only a matched status or
    trade IDs proves those amounts executed. GET /order supplies size_matched.
    """
    filled = _opt_dec(_pick(response, raw, ("filled_size", "size_matched", "matched_size")))
    price = _avg_fill_price(response, raw, filled or Decimal(0))
    if filled is None:
        status = str(_pick(response, raw, ("status",)) or "").lower()
        trades = _pick(response, raw, ("trade_ids", "tradeIDs"))
        if status not in {"matched", "filled"} and not trades:
            return Decimal(0), None
        making = _opt_dec(_pick(response, raw, ("making_amount", "makingAmount")))
        taking = _opt_dec(_pick(response, raw, ("taking_amount", "takingAmount")))
        if making is None or taking is None or making <= 0 or taking <= 0:
            return Decimal(0), None
        filled, notional = (taking, making) if req.side == "BUY" else (making, taking)
        price = notional / filled
    if filled < 0 or filled > req.size + Decimal("0.000001"):
        return Decimal(0), None
    if price is not None and not 0 < price <= 1:
        return Decimal(0), None
    return filled, price if filled > 0 else None


def _avg_fill_price(response: Any, raw: dict[str, Any], filled: Decimal) -> Decimal | None:
    """Recover what the fill actually cost, never the submitted limit price."""
    direct = _opt_dec(_pick(response, raw, _AVG_PRICE_FIELDS))
    if direct is not None and direct > 0:
        return direct
    if filled > 0:
        notional = _opt_dec(_pick(response, raw, _NOTIONAL_FIELDS))
        if notional is not None and notional > 0:
            return notional / filled
    return None


def _sdk_status(response: Any, raw: dict[str, Any] | None = None) -> OrderStatus:
    raw = raw or {}
    status = str(_pick(response, raw, ("status",)) or "").strip().lower()
    if _pick(response, raw, ("ok", "success")) is False or status in {"failed", "rejected"}:
        return OrderStatus.FAILED
    if status in {"cancelled", "canceled"}:
        return OrderStatus.CANCELLED
    if status in {"live", "open", "resting"}:
        return OrderStatus.LIVE
    if status in {"matched", "filled"}:
        return OrderStatus.MATCHED
    return OrderStatus.SUBMITTED


def record_from_sdk(response: Any, req: OrderRequest) -> OrderRecord:
    raw: dict[str, Any] = dict(response) if isinstance(response, dict) else {}
    if hasattr(response, "model_dump"):
        try:
            dumped = response.model_dump(mode="json")
            if isinstance(dumped, dict):
                raw = dumped
        except Exception:
            raw = {}
    exchange_id = str(_pick(response, raw, ("order_id", "orderID", "id")) or "") or None
    filled, fill_price = _fill(response, raw, req)
    status = _sdk_status(response, raw)
    if status == OrderStatus.FAILED:
        filled, fill_price = Decimal(0), None
    elif status == OrderStatus.MATCHED and filled <= 0:
        status = OrderStatus.UNKNOWN
    return OrderRecord(
        id=str(uuid4()),
        exchange_order_id=exchange_id,
        token_id=req.token_id,
        condition_id=req.condition_id,
        market_id=req.market_id,
        side=req.side,
        price=req.price,
        size=req.size,
        filled_size=filled,
        avg_fill_price=fill_price,
        order_type=req.order_type,
        status=status,
        correlation_id=req.correlation_id,
        raw=raw,
    )


class LiveGateway:
    """Typed against PolymarketTrader only. Constructed per agent call."""

    mode = "LIVE"

    def __init__(self, trader: PolymarketTrader) -> None:
        assert_live_armed()
        self._trader = trader

    async def submit_order(self, req: OrderRequest) -> OrderRecord:
        if trading_kill_switch():
            raise KillSwitchActiveError()
        if req.order_type in {"FAK", "FOK"}:
            response = await self._trader.place_market_order(
                token_id=req.token_id,
                side=req.side,
                shares=req.size,
                order_type=req.order_type,  # type: ignore[arg-type]
                client_order_id=req.idempotency_key,
            )
        else:
            if req.price is None:
                raise ValueError("limit orders require a price")
            response = await self._trader.place_limit_order(
                token_id=req.token_id,
                price=req.price,
                size=req.size,
                side=req.side,
                post_only=req.post_only,
                expiration=req.expiration,
                client_order_id=req.idempotency_key,
            )
        record = record_from_sdk(response, req)
        logger.info(
            "live.submit token_id=%s side=%s type=%s status=%s filled=%s/%s "
            "avg_price=%s exchange_id=%s",
            req.token_id,
            req.side,
            req.order_type,
            record.status.value,
            record.filled_size,
            record.size,
            record.avg_fill_price,
            record.exchange_order_id,
        )
        return record

    async def redeem(self, condition_id: str) -> Any:
        if trading_kill_switch():
            raise KillSwitchActiveError()
        return await self._trader.redeem_positions(condition_id=condition_id)

    async def cancel_order(self, order_id: str) -> CancelResult:
        if trading_kill_switch():
            raise KillSwitchActiveError()
        try:
            response = await self._trader.cancel_order(order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("live.cancel failed order_id=%s: %s", order_id, exc)
            return CancelResult(order_id=order_id, success=False, message=str(exc))
        raw = response if isinstance(response, dict) else response.model_dump(mode="json")
        cancelled = _pick(response, raw, ("canceled", "cancelled")) or ()
        refused = _pick(response, raw, ("not_canceled", "not_cancelled")) or {}
        return CancelResult(order_id=order_id, success=order_id in cancelled,
                            message=str(refused.get(order_id) or ""), raw=raw)

    async def get_order(self, order_id: str) -> Any:
        return await self._trader.get_order(order_id)

    async def open_orders(self, token_id: str) -> Any:
        return await self._trader.list_open_orders(token_id)

    async def aclose(self) -> None:
        closer = getattr(self._trader, "aclose", None)
        if closer is not None:
            await closer()
