"""DTOs for live CLOB orders. Size is share count, not USD."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

from trading.domain.ids import new_correlation_id
from trading.domain.order_state import OrderStatus

Side = Literal["BUY", "SELL"]
OrderType = Literal["GTC", "GTD", "FAK", "FOK"]


class TokenUnresolvedError(Exception):
    """Raised when a market cannot resolve a CLOB token id."""


class MarketNotTradableError(Exception):
    """The venue is not accepting orders for this market right now."""


class MarketInfo(BaseModel):
    market_id: str
    slug: str | None = None
    condition_id: str | None = None
    question: str | None = None
    yes_token_id: str | None = None
    no_token_id: str | None = None
    tick_size: Decimal | None = None
    min_order_size: Decimal | None = None
    closed: bool | None = None
    accepting_orders: bool | None = None
    #: Platform taker-fee coefficient and curve exponent (``feeSchedule`` on the
    #: Gamma market). ``0`` is a fee-free market; ``None`` is "not reported".
    fee_rate: Decimal | None = None
    fee_exponent: Decimal | None = None
    raw: dict[str, Any] = Field(default_factory=dict)

    def require_token_id(self, outcome: Literal["yes", "no"] = "yes") -> str:
        token_id = self.yes_token_id if outcome == "yes" else self.no_token_id
        if not token_id:
            raise TokenUnresolvedError(
                f"Market {self.market_id!r} has no {outcome} token_id; "
                "orders must resolve token IDs before submission."
            )
        return token_id

    @property
    def tradable(self) -> bool:
        """False only when the venue explicitly says so.

        ``None`` means the SDK did not report the flag, which must not be read
        as "closed" or every order would be refused on a partial payload.
        """
        if self.closed is True:
            return False
        return self.accepting_orders is not False

    def assert_tradable(self) -> None:
        if not self.tradable:
            raise MarketNotTradableError(
                f"Market {self.market_id!r} is not accepting orders "
                f"(closed={self.closed}, accepting_orders={self.accepting_orders})"
            )


class ExecutionMarket(BaseModel):
    """Token plus the venue constraints the caller needs before sizing.

    The sandbox cannot reach the CLOB, so the control plane resolves this once
    and hands back everything required to build a compliant order.
    """

    token_id: str
    condition_id: str | None = None
    market_id: str | None = None
    outcome: Literal["yes", "no"] = "yes"
    tick_size: Decimal | None = None
    min_order_size: Decimal | None = None
    accepting_orders: bool | None = None
    closed: bool | None = None
    #: See ``MarketInfo``: the taker-fee coefficient and exponent, if reported.
    fee_rate: Decimal | None = None
    fee_exponent: Decimal | None = None
    question: str | None = None
    slug: str | None = None

    @property
    def tradable(self) -> bool:
        if self.closed is True:
            return False
        return self.accepting_orders is not False

    def assert_tradable(self) -> None:
        if not self.tradable:
            raise MarketNotTradableError(
                f"Token {self.token_id!r} is not accepting orders "
                f"(closed={self.closed}, accepting_orders={self.accepting_orders})"
            )

    @classmethod
    def from_market_info(
        cls, info: MarketInfo, *, outcome: Literal["yes", "no"]
    ) -> ExecutionMarket:
        return cls(
            token_id=info.require_token_id(outcome),
            condition_id=info.condition_id,
            market_id=info.market_id,
            outcome=outcome,
            tick_size=info.tick_size,
            min_order_size=info.min_order_size,
            accepting_orders=info.accepting_orders,
            closed=info.closed,
            fee_rate=info.fee_rate,
            fee_exponent=info.fee_exponent,
            question=info.question,
            slug=info.slug,
        )


class OrderExpiredError(Exception):
    """The intent's deadline passed before the control plane submitted it.

    Distinct from the venue's own ``expiration`` (a CLOB order parameter):
    this is the sandbox→control-plane hop. An order that could not be
    submitted inside its window would execute at a price the agent never saw,
    so it dies instead.
    """


class OrderRequest(BaseModel):
    token_id: str
    condition_id: str | None = None
    market_id: str | None = None
    side: Side
    price: Decimal | None = None
    size: Decimal
    order_type: OrderType = "GTC"
    post_only: bool = False
    expiration: int | None = None
    #: Deadline for this intent, epoch seconds. The sandbox-side transport
    #: stamps it when the agent's decision leaves for the control plane, which
    #: refuses an intent past it rather than submitting a stale decision.
    expires_at: int | None = None
    correlation_id: str = Field(default_factory=new_correlation_id)
    idempotency_key: str | None = None


class OrderRecord(BaseModel):
    id: str
    exchange_order_id: str | None = None
    token_id: str
    condition_id: str | None = None
    market_id: str | None = None
    side: Side
    #: The limit price submitted, echoed back. Never a fill price — a market
    #: order carries no price at all, so read ``avg_fill_price`` for economics.
    price: Decimal | None = None
    size: Decimal
    filled_size: Decimal = Decimal(0)
    #: Volume-weighted price the venue actually reported, when it reported one.
    avg_fill_price: Decimal | None = None
    order_type: OrderType = "GTC"
    status: OrderStatus = OrderStatus.CREATED
    correlation_id: str
    mode: Literal["LIVE"] = "LIVE"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    raw: dict[str, Any] = Field(default_factory=dict)

    @property
    def matched(self) -> bool:
        """Any confirmed inventory. Not the same as a complete fill."""
        if self.status in {OrderStatus.MATCHED, OrderStatus.FILLED}:
            return True
        return self.filled_size > 0

    @property
    def fully_filled(self) -> bool:
        if self.size <= 0:
            return False
        return self.filled_size >= self.size - Decimal("0.000001")

    @property
    def ended_unfilled(self) -> bool:
        """Failed or cancelled with no inventory: nothing happened and nothing will."""
        return self.status in {OrderStatus.FAILED, OrderStatus.CANCELLED} and self.filled_size <= 0

    @property
    def refusal_message(self) -> str:
        """Why an ``ended_unfilled`` order is dead, in the venue's words if it gave any."""
        reason = str(self.raw.get("message") or self.raw.get("errorMsg") or "").strip()
        message = f"venue returned the order {self.status.value} with no fill"
        return f"{message}: {reason}" if reason else message

    @property
    def partially_filled(self) -> bool:
        return self.filled_size > 0 and not self.fully_filled

    @property
    def remaining_size(self) -> Decimal:
        remaining = self.size - self.filled_size
        return remaining if remaining > 0 else Decimal(0)

    @property
    def fill_price(self) -> Decimal | None:
        """Price to book P&L against, or None when the venue never said."""
        if self.avg_fill_price is not None and self.avg_fill_price > 0:
            return self.avg_fill_price
        return None


class CancelResult(BaseModel):
    order_id: str
    success: bool
    message: str | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class KillSwitchActiveError(Exception):
    def __init__(self) -> None:
        super().__init__("TRADING_KILL_SWITCH=true — rejecting new order mutation")
