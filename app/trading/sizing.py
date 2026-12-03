"""USD → shares and take-profit helpers. Pure — no I/O."""
from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

# The share minimum and the fee are the market's own, read per market from the
# venue (``min_order_size`` / ``fee_rate``); this module holds no default for
# either. The smallest stake that clears them is ``contracts.order_minimum``.
from contracts.order_minimum import min_viable_stake_usd as min_viable_stake_usd
_SHARE_QUANTUM = Decimal("0.000001")
# Decimals the CLOB keeps in an order's share size, for every tick size the docs
# list (docs.polymarket.com/trading/place-orders). The SDK floors to this before
# signing, so an unrounded request books shares the venue never received.
POLYMARKET_SIZE_DECIMALS = 2


_FEE_QUANTUM = Decimal("0.00001")  # the exchange rounds a fee to 5 decimals


def taker_fee_per_share(price: Decimal, *, rate: Decimal, exponent: Decimal = Decimal(1)) -> Decimal:
    """Platform taker fee on one share: ``rate * (p * (1 - p)) ** exponent``.

    ``docs.polymarket.com/trading/fees``: ``fee = shares * feeRate * price * (1 - price)``,
    charged ON TOP of the order for the part that takes liquidity; makers pay nothing.
    The same arithmetic is the SDK's ``adjust_buy_amount_for_fees``.
    """
    p = Decimal(price)
    return Decimal(rate) * ((p * (Decimal(1) - p)) ** Decimal(exponent))


def polymarket_shares_within_budget(
    *,
    stake_usd: float,
    price: Decimal,
    ask: Decimal | None,
    fee_rate: Decimal,
    fee_exponent: Decimal = Decimal(1),
) -> Decimal:
    """Most shares whose notional PLUS taker fee fits ``stake_usd``, on the venue's size grid.

    The exchange asks the wallet for ``notional + fee`` and rejects with "not
    enough balance" when that exceeds it, so a stake sized as notional alone was
    short by the fee (about 4.8% on a 0.036 share at a 0.05 coefficient). The fee
    is taken at the worse of the limit price and the ask it will fill at, and
    rounded UP to the exchange's 5 decimals, so the all-in cost never exceeds
    the stake. Resting makers pay no fee, so this under-spends slightly when an
    order rests; never when it takes.
    """
    stake = Decimal(str(stake_usd))
    p = Decimal(price)
    if stake <= 0 or p <= 0:
        raise ValueError("stake and price must be positive")
    fee_ps = taker_fee_per_share(p, rate=fee_rate, exponent=fee_exponent)
    if ask is not None:
        fee_ps = max(fee_ps, taker_fee_per_share(Decimal(ask), rate=fee_rate, exponent=fee_exponent))
    shares = polymarket_size(stake / (p + fee_ps))
    step = Decimal(1).scaleb(-POLYMARKET_SIZE_DECIMALS)
    while shares > 0 and shares * p + (shares * fee_ps).quantize(_FEE_QUANTUM, rounding=ROUND_UP) > stake:
        shares -= step
    if shares <= 0:
        raise ValueError("sized share count is zero")
    return shares


def floor_to_step(size: Decimal, step: Decimal | None) -> Decimal:
    """``size`` floored onto a share grid of ``step``. Never rounds up into money."""
    value = Decimal(str(size))
    if step is None or step <= 0:
        return value
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def polymarket_size(shares: Decimal) -> Decimal:
    """``shares`` floored onto the size grid the CLOB actually receives."""
    return floor_to_step(shares, Decimal(1).scaleb(-POLYMARKET_SIZE_DECIMALS))


def normalize_side(value: str) -> str:
    return "no" if str(value or "").strip().upper() == "NO" else "yes"


def take_profit_price(exit_plan: list[dict[str, Any]] | None) -> float | None:
    for rule in exit_plan or []:
        if not isinstance(rule, dict):
            continue
        if str(rule.get("type") or "").strip().lower() != "take_profit":
            continue
        raw = rule.get("threshold")
        if raw in (None, ""):
            continue
        try:
            price = float(raw)
        except (TypeError, ValueError):
            continue
        if 0.0 < price < 1.0:
            return price
    return None


def shares_from_stake(
    *,
    stake_usd: float,
    limit_price: float,
    min_order_size: Decimal | float | None = None,
) -> Decimal:
    """``shares = stake_usd / limit_price``, floored to the share quantum.

    ``min_order_size`` is a floor, not a step. Snapping $1.04 at 12¢ down to
    5 shares turned a legal ~$1.04 ticket into a $0.60 marketable BUY, which
    the CLOB rejects. Spend the stake; refuse only when even that is under
    the venue minimum.
    """
    if limit_price <= 0:
        raise ValueError("limit_price must be positive")
    if stake_usd <= 0:
        raise ValueError("stake_usd must be positive")
    shares = (Decimal(str(stake_usd)) / Decimal(str(limit_price))).quantize(
        _SHARE_QUANTUM, rounding=ROUND_DOWN
    )
    minimum = Decimal(str(min_order_size or "0"))
    if minimum > 0 and shares < minimum:
        raise ValueError(
            f"stake ${stake_usd} at {limit_price} is below min order size {minimum}"
        )
    if shares <= 0:
        raise ValueError("sized share count is zero")
    return shares


def clob_status_is_matched(status: str, filled_size: Any = None) -> bool:
    raw = str(status or "").strip().lower()
    if raw in {"matched", "filled"}:
        return True
    try:
        return Decimal(str(filled_size or 0)) > 0
    except Exception:
        return False
