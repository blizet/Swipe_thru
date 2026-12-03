"""Research-side adapter for the shared order-budget floor.

Reads the venue's own terms off a market row (``min_order_size``, ``fee_rate``,
``fee_exponent``, set by the Polymarket quote enrichment). It supplies no
default: a row that does not state them has no known minimum, and the caller
vetoes the entry instead of guessing.
"""

from __future__ import annotations

import math
import os
from typing import Any

from contracts.order_minimum import min_viable_stake_usd, slippage_allowance_bps

#: The control plane's adverse-price allowance on a taker bid; the worker reads
#: the same variable so its floor matches the bid the order is actually sent at.
_SLIPPAGE_ENV = "TRADING_MAX_SLIPPAGE_BPS"


def _number(*values: Any) -> float | None:
    """First value that is a finite number. Zero counts: a zero fee is an answer."""
    for value in values:
        if value is None or isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            return number
    return None


def venue_terms(market: dict[str, Any]) -> dict[str, float] | None:
    """The market's stated minimum order size and fee terms, or None if any is missing."""
    size = _number(market.get("min_order_size"), market.get("orderMinSize"))
    rate = _number(market.get("fee_rate"), market.get("feeRate"))
    if size is None or size <= 0 or rate is None or rate < 0:
        return None
    exponent = _number(market.get("fee_exponent"), market.get("feeExponent"))
    if rate > 0 and (exponent is None or exponent <= 0):
        return None
    return {
        "min_order_size": size,
        "fee_rate": rate,
        # With no fee the exponent changes nothing; it is not a venue minimum.
        "fee_exponent": exponent if exponent is not None and exponent > 0 else 1.0,
    }


def market_minimum_stake(market: dict[str, Any], price: float, *, ask: float | None = None) -> float | None:
    """Smallest stake that buys the market's minimum order at ``price``; None if unknown."""
    terms = venue_terms(market)
    if terms is None:
        return None
    return float(min_viable_stake_usd(price, ask=ask, **terms))


def expected_entry_price(
    side_price: float, max_entry_price: float | None, *, live: bool
) -> float:
    """The price an entry on this side is expected to be bid at.

    Paper books at the ask. A live taker entry is bid at the ask plus the
    control plane's slippage allowance (``TRADING_MAX_SLIPPAGE_BPS``, read the
    same way), never past the entry's own ``max_entry_price``. The control plane
    rounds a buy DOWN onto the tick, so this is never below what it will bid.
    The cap only ever lowers the price; it is not a price in itself, so a
    generous cap does not inflate the floor.
    """
    price = side_price
    if live:
        price = side_price * (1 + slippage_allowance_bps(os.environ.get(_SLIPPAGE_ENV)) / 10_000)
    if max_entry_price is not None and max_entry_price > 0:
        price = min(price, float(max_entry_price))
    price = max(price, side_price)  # a cap under the ask is its own veto, not a cheaper floor
    # A bid at or past 1 is not a price; the ask itself (already inside 0..1) is.
    return price if 0 < price < 1 else side_price


def entry_minimum_stake(
    market: dict[str, Any], side: str, max_entry_price: float | None, *, live: bool = False
) -> tuple[float | None, float | None]:
    """``(floor, side_price)`` for entering ``side`` of ``market``.

    The floor is the smallest stake that buys the market's minimum order at the
    price the entry is expected to be bid at (:func:`expected_entry_price`).
    ``floor`` is None only when the venue's terms are not on the row, so a None
    always means "terms not reported"; ``side_price`` is None when nothing is
    offered on the side.
    """
    from contracts.markets import executable_yes_price, held_side_price

    ask = executable_yes_price(market, side)
    if ask is None:
        return None, None
    side_price = round(held_side_price(ask, side), 6)
    price = expected_entry_price(side_price, max_entry_price, live=live)
    return market_minimum_stake(market, price, ask=side_price), side_price
