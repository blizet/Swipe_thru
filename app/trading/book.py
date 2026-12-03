"""Order-book parsing and VWAP for pre-trade slippage checks. Pure — no I/O.

A market order carries no price, so the only place to bound its cost is before
submission: walk the resting depth, work out what the requested size would
actually pay, and refuse the order when that is worse than policy allows.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class Level:
    price: Decimal
    size: Decimal


@dataclass(frozen=True)
class BookQuote:
    """What ``size`` would pay against the resting side of the book."""

    vwap: Decimal | None
    fillable_size: Decimal
    best_price: Decimal | None
    requested_size: Decimal

    @property
    def depth_sufficient(self) -> bool:
        if self.requested_size <= 0:
            return False
        return self.fillable_size >= self.requested_size - Decimal("0.000001")


def _dec(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return None


def _field(item: Any, names: tuple[str, ...]) -> Any:
    for name in names:
        if isinstance(item, dict):
            value = item.get(name)
        else:
            value = getattr(item, name, None)
        if value not in (None, ""):
            return value
    return None


def _levels(raw: Any) -> list[Level]:
    out: list[Level] = []
    for item in raw or []:
        price = _dec(_field(item, ("price", "p")))
        size = _dec(_field(item, ("size", "quantity", "amount", "s")))
        if price is None or size is None or price <= 0 or size <= 0:
            continue
        out.append(Level(price=price, size=size))
    return out


def resting_levels(book: Any, *, side: str) -> list[Level]:
    """Levels a taker would consume, sorted best price first.

    A BUY lifts the asks (cheapest first); a SELL hits the bids (highest first).
    """
    taker = str(side or "").strip().upper()
    if taker == "BUY":
        raw = _field(book, ("asks", "sells", "sell"))
        levels = _levels(raw)
        return sorted(levels, key=lambda level: level.price)
    raw = _field(book, ("bids", "buys", "buy"))
    levels = _levels(raw)
    return sorted(levels, key=lambda level: level.price, reverse=True)


def quote_for_size(book: Any, *, side: str, size: Decimal | float) -> BookQuote:
    wanted = Decimal(str(size))
    levels = resting_levels(book, side=side)
    if not levels or wanted <= 0:
        return BookQuote(
            vwap=None,
            fillable_size=Decimal(0),
            best_price=levels[0].price if levels else None,
            requested_size=wanted if wanted > 0 else Decimal(0),
        )
    remaining = wanted
    notional = Decimal(0)
    filled = Decimal(0)
    for level in levels:
        if remaining <= 0:
            break
        take = level.size if level.size < remaining else remaining
        notional += take * level.price
        filled += take
        remaining -= take
    vwap = (notional / filled) if filled > 0 else None
    return BookQuote(
        vwap=vwap,
        fillable_size=filled,
        best_price=levels[0].price,
        requested_size=wanted,
    )
