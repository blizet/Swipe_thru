"""Outcome-side pricing and venue constraints. Pure — no I/O.

Polymarket quotes a binary market as a single YES probability. The NO token is
a distinct asset that trades at ``1 - yes``, so anything that signs an order for
the NO token must invert the quote first. Sizing then has to run against the
tick-rounded limit price, not the raw quote, or the submitted notional drifts
from the agent's intended stake.
"""
from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_UP, Decimal

# One default, shared with the worker's venue-minimum floor.
from contracts.order_minimum import DEFAULT_MAX_SLIPPAGE_BPS

DEFAULT_TICK = Decimal("0.01")
MIN_TRADABLE_PRICE = Decimal("0.001")
MAX_TRADABLE_PRICE = Decimal("0.999")


class PriceOutOfRangeError(ValueError):
    """A derived outcome price falls outside the tradable band."""


class SlippageExceededError(Exception):
    """A fill came back worse than the agent's bounded-slippage policy allows."""


def outcome_price(yes_price: float | Decimal, side: str) -> Decimal:
    """Quoted YES probability → price of the token actually being traded."""
    price = Decimal(str(yes_price))
    if str(side or "").strip().lower() == "no":
        price = Decimal(1) - price
    if price < MIN_TRADABLE_PRICE or price > MAX_TRADABLE_PRICE:
        raise PriceOutOfRangeError(
            f"{side} price {price} is outside the tradable band "
            f"[{MIN_TRADABLE_PRICE}, {MAX_TRADABLE_PRICE}]"
        )
    return price


def yes_price_from_outcome(price: float | Decimal, side: str) -> Decimal:
    """Inverse of :func:`outcome_price`.

    Positions persist ``entry_price`` / ``exit_price`` as the YES probability —
    ``simulation.simulate_pnl`` and the exit-threshold helpers all convert with
    ``1 - price`` for NO — so a NO token fill has to be folded back into that
    convention before it is written to the book.
    """
    value = Decimal(str(price))
    if str(side or "").strip().lower() == "no":
        value = Decimal(1) - value
    return value


def round_to_tick(
    price: float | Decimal,
    tick_size: Decimal | float | None,
    *,
    side: str = "BUY",
) -> Decimal:
    """Snap a limit price onto the venue grid without crossing the intent.

    A BUY rounds down and a SELL rounds up so rounding never makes the order
    more aggressive than the agent asked for.
    """
    value = Decimal(str(price))
    tick = Decimal(str(tick_size)) if tick_size else DEFAULT_TICK
    if tick <= 0:
        tick = DEFAULT_TICK
    rounding = ROUND_UP if str(side or "").strip().upper() == "SELL" else ROUND_DOWN
    steps = (value / tick).to_integral_value(rounding=rounding)
    snapped = (steps * tick).quantize(tick)
    if snapped < tick:
        snapped = tick
    ceiling = Decimal(1) - tick
    if snapped > ceiling:
        snapped = ceiling
    if snapped < MIN_TRADABLE_PRICE or snapped > MAX_TRADABLE_PRICE:
        raise PriceOutOfRangeError(
            f"tick-rounded price {snapped} is outside the tradable band"
        )
    return snapped


def max_slippage_bps(configured: int | float | None = None) -> int:
    if configured is None:
        return DEFAULT_MAX_SLIPPAGE_BPS
    try:
        return max(0, int(configured))
    except (TypeError, ValueError):
        return DEFAULT_MAX_SLIPPAGE_BPS


def slippage_bps(expected: Decimal | float, actual: Decimal | float, *, side: str) -> int:
    """Adverse deviation in basis points. Favourable fills report zero."""
    want = Decimal(str(expected))
    got = Decimal(str(actual))
    if want <= 0:
        return 0
    delta = got - want if str(side or "").strip().upper() == "BUY" else want - got
    if delta <= 0:
        return 0
    return int((delta / want) * Decimal(10000))


def assert_within_slippage(
    *,
    expected: Decimal | float,
    actual: Decimal | float,
    side: str,
    limit_bps: int | float | None = None,
) -> None:
    ceiling = max_slippage_bps(limit_bps)
    observed = slippage_bps(expected, actual, side=side)
    if observed > ceiling:
        raise SlippageExceededError(
            f"{side} filled at {actual} against an expected {expected} "
            f"({observed} bps adverse, limit {ceiling} bps)"
        )
