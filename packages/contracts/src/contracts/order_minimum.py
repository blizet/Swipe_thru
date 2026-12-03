"""Pure order-budget floor shared by research and execution.

Every input is the venue's own per-market data (``minimum_order_size`` and the
market's fee terms). Nothing here is a default: a caller that does not have
them cannot ask for a floor, and must treat the market as one it cannot size.
"""

from decimal import ROUND_UP, Decimal, InvalidOperation

#: How far above the best ask a taker entry may be bid, in basis points. This is
#: control-plane policy, not a venue term: the CP bids at ``ask * (1 + this)``,
#: and the worker prices its venue-minimum floor at the same bid, so both read
#: the one default and the one parse rule from here.
DEFAULT_MAX_SLIPPAGE_BPS = 250


def slippage_allowance_bps(raw=None) -> int:
    """The configured allowance (``TRADING_MAX_SLIPPAGE_BPS``); the default if unset or invalid."""
    if raw is None or not str(raw).strip():
        return DEFAULT_MAX_SLIPPAGE_BPS
    try:
        value = int(str(raw).strip())
    except ValueError:
        return DEFAULT_MAX_SLIPPAGE_BPS
    return value if value >= 0 else DEFAULT_MAX_SLIPPAGE_BPS


_SIZE_QUANTUM = Decimal("0.01")  # the CLOB keeps two decimals in a share size
_FEE_QUANTUM = Decimal("0.00001")  # the exchange rounds a fee to 5 decimals
_STAKE_QUANTUM = Decimal("0.01")


def _decimal(name: str, value) -> Decimal:
    """``value`` as a Decimal, or a ValueError naming what the venue did not report."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{name} was not reported")
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{name} is not a number: {value!r}") from exc


def min_viable_stake_usd(limit_price, *, min_order_size, fee_rate, fee_exponent=None, ask=None) -> Decimal:
    """Smallest USD budget that buys the market's minimum order at ``limit_price``.

    ``min_order_size`` shares at the price plus the taker fee on them
    (``shares * rate * (p * (1 - p)) ** exponent``), rounded up to a cent so a
    displayed minimum never undershoots. When an ask is available, budget the
    larger fee at the ask or limit, matching live share sizing. Above 0.5 the
    lower ask can have the larger fee. An omitted ask uses the limit alone.

    ``fee_exponent`` is required whenever ``fee_rate`` is above zero.
    """
    price = _decimal("limit_price", limit_price)
    minimum = _decimal("min_order_size", min_order_size)
    rate = _decimal("fee_rate", fee_rate)
    if not (price.is_finite() and 0 < price < 1):
        raise ValueError("limit_price must be finite and in (0, 1)")
    ask_price = _decimal("ask", ask) if ask is not None else price
    if not (ask_price.is_finite() and 0 < ask_price < 1):
        raise ValueError("ask must be finite and in (0, 1)")
    if not (minimum.is_finite() and minimum > 0):
        raise ValueError("min_order_size must be a positive number the venue reported")
    if not (rate.is_finite() and rate >= 0):
        raise ValueError("fee_rate must be a non-negative number the venue reported")
    fee_per_share = Decimal(0)
    if rate > 0:
        if fee_exponent is None:
            raise ValueError("fee_exponent is required when the market charges a fee")
        exponent = _decimal("fee_exponent", fee_exponent)
        if not (exponent.is_finite() and exponent > 0):
            raise ValueError("fee_exponent must be a positive number the venue reported")
        fee_per_share = rate * (price * (1 - price)) ** exponent
        fee_per_share = max(fee_per_share, rate * (ask_price * (1 - ask_price)) ** exponent)
    shares = minimum.quantize(_SIZE_QUANTUM, rounding=ROUND_UP)
    fee = (shares * fee_per_share).quantize(_FEE_QUANTUM, rounding=ROUND_UP)
    return (shares * price + fee).quantize(_STAKE_QUANTUM, rounding=ROUND_UP)
