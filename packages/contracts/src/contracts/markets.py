"""How a market row is read — its price, what a buy pays, whether it is over, what it paid.

Shared because both sides must read one row identically: the sandbox prices
its book and notices a resolution from these, and the control plane books that
resolution from the same readers. A resolution the worker reports and one the
control plane books can therefore never disagree about the price.

Pure: no I/O, no clock (``is_market_expired`` takes ``now_ms``).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_unit_probability(value: Any) -> float | None:
    """Normalize a YES probability scalar to (0, 1).

    The open interval is load-bearing, not an oversight: 0 or 1 on a *live*
    market means there is nothing to trade, and reading it as a price would
    size an entry against a book nobody can be filled in. A *resolved* market
    prints exactly that pair, which is why settlement reads it through
    ``settled_yes_price`` instead of relaxing this bound.

    ``mcp.tool_observations._unit_probability`` is the endpoint-inclusive twin
    of this function; it renders prices for the agent to read rather than to
    trade on. Keep them separate.
    """
    if value is None or value == "":
        return None
    try:
        prob = float(value)
    except (TypeError, ValueError):
        return None
    if prob > 1.0:
        if prob <= 100.0:
            prob = prob / 100.0
        else:
            return None
    if not (0.0 < prob < 1.0):
        return None
    return prob


def _yes_probability_from_field(value: Any) -> float | None:
    """Read YES probability from outcomePrices or yes_price-shaped fields."""
    if isinstance(value, list):
        if not value:
            return None
        return _coerce_unit_probability(value[0])
    return _coerce_unit_probability(value)


def _outcome_label(outcome: Any) -> str:
    """The lowercased label of one outcome, dict- or bare-string-shaped."""
    if isinstance(outcome, dict):
        return str(outcome.get("label") or outcome.get("name") or "").strip().lower()
    return str(outcome or "").strip().lower()


def is_binary_yes_no_market(market: dict[str, Any]) -> bool:
    """Reject explicit categorical outcomes from the binary-market pipeline."""
    outcomes = market.get("outcomes")
    if not isinstance(outcomes, list) or not outcomes:
        # Legacy snapshots may expose only a dedicated YES-price field.
        return True
    labels = {_outcome_label(outcome) for outcome in outcomes}
    return len(outcomes) == 2 and labels == {"yes", "no"}


def is_market_resolved(market: dict[str, Any]) -> bool:
    """Whether the row itself says the market is over. Clock-free.

    The only evidence a position may be settled on. A passed ``endDate`` is
    not: plenty of markets keep trading past it and resolve days or weeks
    later, and reading it as a resolution closed a held position at the live
    quote. The worker's ``vetoes._is_closed`` adds an end-date check on top,
    but only to refuse a new entry.

    Traps this encodes, all learned the hard way:

    - ``closed`` is NOT a reliable resolution flag. The upstream normalizer
      derives it as ``status == "closed"``, so every ``status="resolved"`` row
      arrives with ``closed=False, active=True``.
    - The provider emits ``resolved_win`` / ``resolved_loss`` as well as plain
      ``resolved``, hence the prefix match. A status this misses means the
      position never settles and — with no mark either — the agent is vetoed
      ``exit_no_price`` on every attempt to close it by hand.
    """
    if not isinstance(market, dict):
        return False
    if market.get("closed") is True:
        return True
    status = str(market.get("status") or "").strip().lower()
    return status in {"closed", "settled"} or status.startswith("resolved")


def market_end_ms(market: dict[str, Any]) -> int | None:
    """The row's ``endDate`` as epoch milliseconds, or None when absent or unreadable."""
    if not isinstance(market, dict):
        return None
    raw_end = market.get("endDate") or market.get("end_date") or market.get("end_date_iso")
    text = str(raw_end or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def is_market_expired(market: dict[str, Any], now_ms: int) -> bool:
    """Whether the row's ``endDate`` has passed. NOT whether the market resolved.

    A market can keep trading past its endDate and resolve days or weeks later,
    so this never settles a position: only ``is_market_resolved`` does. It is the
    shared answer for what expiry alone may change: refusing a new entry
    (``vetoes._is_closed``) and flagging an overdue position
    (``agents.settlement.days_past_end``).
    """
    end = market_end_ms(market)
    return end is not None and end <= now_ms


# How far a resolved market's outcome prices may sum from 1.0 and still be
# read as a settlement print rather than a data gap. See settled_yes_price.
_SETTLED_SUM_TOLERANCE = 0.01


def settled_yes_price(market: dict[str, Any]) -> float | None:
    """The YES price of a market that has actually RESOLVED, or None.

    Deliberately separate from ``primary_price`` rather than a relaxation of
    it. A *live* market quoting an exact 0 or 1 has no tradeable price, which
    is why ``_coerce_unit_probability`` rejects the endpoints — that bound is
    load-bearing for entry. But a *resolved* market prints its outcome as
    exactly that pair, so the settlement path, and only the settlement path,
    has to read it deliberately.

    Guarded by the sum, which is the whole difficulty: the upstream normalizer
    coerces a missing price to 0.0, so a provider data gap arrives as
    ``[0.0, 0.0]`` — byte-identical to "NO won". A real resolution's outcomes
    sum to 1; a gap sums to 0. Without this check, missing data books the
    holder a total loss.
    """
    if not isinstance(market, dict) or not is_binary_yes_no_market(market):
        return None
    outcomes = market.get("outcomes")
    prices = market.get("outcomePrices") or market.get("outcome_prices")
    if not isinstance(outcomes, list) or not isinstance(prices, list):
        return None

    values: list[float] = []
    for price in prices:
        try:
            values.append(float(price))
        except (TypeError, ValueError):
            return None
    if not values or abs(sum(values) - 1.0) > _SETTLED_SUM_TOLERANCE:
        return None

    for outcome, value in zip(outcomes, values):
        if _outcome_label(outcome) == "yes":
            return max(0.0, min(1.0, value))
    return None


def primary_price(market: dict[str, Any]) -> float | None:
    """Return implied YES probability from normalized or Predexon market rows."""
    if not isinstance(market, dict):
        return None
    if not is_binary_yes_no_market(market):
        return None

    outcomes = market.get("outcomes")
    prices = market.get("outcomePrices") or market.get("outcome_prices")
    if isinstance(outcomes, list) and isinstance(prices, list):
        for outcome, price in zip(outcomes, prices):
            if _outcome_label(outcome) == "yes":
                prob = _coerce_unit_probability(price)
                if prob is not None:
                    return prob

    for key in (
        "outcomePrices",
        "outcome_prices",
        "yes_price",
        "yesPrice",
        "lastTradePrice",
        "last_trade_price",
        "probability",
    ):
        prob = _yes_probability_from_field(market.get(key))
        if prob is not None:
            return prob

    return None


def executable_yes_price(market: dict[str, Any], side: str) -> float | None:
    """What a buy on ``side`` pays, in YES terms, or None when nothing is offered.

    The price a real order fills at, not the mid ``primary_price`` reads: YES
    pays ``yes_ask``; NO pays ``no_ask``, which is ``1 - no_ask`` in YES terms.
    Sizing and paper booking both read this one function, so the edge an entry
    was sized on is the price it is booked at.

    None when that side's ask is missing or outside (0, 1). That means there
    is nothing to buy on the side, and the mid is never a substitute: a mid of
    0.29 over an ask of 0.53 shows an edge a buyer cannot get.
    """
    if not isinstance(market, dict):
        return None
    no_side = str(side or "").strip().lower() == "no"
    try:
        ask = float(market.get("no_ask" if no_side else "yes_ask"))
    except (TypeError, ValueError):
        return None
    if not 0.0 < ask < 1.0:
        return None
    return round(1.0 - ask, 6) if no_side else round(ask, 6)


def simulate_pnl(
    *,
    side: str,
    entry_price: float,
    exit_price: float,
    stake_usd: float,
) -> tuple[float, float]:
    """Return (pnl_usd, pnl_pct) for a binary market simulation."""
    if stake_usd <= 0 or entry_price <= 0:
        return 0.0, 0.0
    side_norm = (side or "yes").strip().lower()
    if side_norm == "no":
        entry = max(1.0 - entry_price, 0.01)
        exit_p = max(1.0 - exit_price, 0.0)
    else:
        entry = entry_price
        exit_p = exit_price
    shares = stake_usd / entry
    pnl_usd = shares * exit_p - stake_usd
    pnl_pct = (pnl_usd / stake_usd) * 100.0
    return round(pnl_usd, 4), round(pnl_pct, 2)


def market_context(snapshot: dict[str, Any]) -> dict[str, Any]:
    """A compact, human-checkable read of the market at the moment an exit fired.

    Mechanical exits are arithmetic, not judgement — no LLM call happens when
    one fires. This is what lets the close still be inspected afterward: the
    market conditions it actually fired against, not just a bare number.
    """
    out: dict[str, Any] = {}
    question = str(snapshot.get("question") or snapshot.get("title") or "").strip()
    if question:
        out["question"] = question
    for key in ("liquidity_usd", "volume_1d", "volume_all_time"):
        value = snapshot.get(key)
        if value is not None:
            out[key] = value
    end_date = snapshot.get("endDate") or snapshot.get("end_date")
    if end_date:
        out["end_date"] = end_date
    return out


def resolution_exit(
    snapshot: dict[str, Any], *, market_closed: bool
) -> tuple[str, float, list[dict[str, Any]]] | None:
    """``(reason, yes_price, criteria)`` for a market that is over, or None.

    ``market_closed`` is ``is_market_resolved``'s answer, never a clock's.
    Predexon reports a market over only as ``closed``, and every closed market
    sampled (600 over 120 days) carried an exact 0/1 price. A closed row whose
    quote is still mid-range has not posted its outcome yet (trading halted,
    resolution pending), so it is waited on: a mid-range quote is a last trade,
    not a settlement, and booking it would fix a wrong P&L for good. A 50/50
    resolution therefore needs a manual close, and ``agents.settlement`` flags
    a position left waiting long past its end date.

    A quote near an extreme is snapped to it (a 99c quote settles at 1.0). Only
    when there is no quote at all is the resolution itself read: see
    ``settled_yes_price`` for why that is a separate reader and not a loosening
    of ``primary_price``.

    None when the market is not over, when it is over but its outcome is not
    posted yet, and when it is over but the outcome is unreadable. Defaulting
    to 0.0 there is what silently booked every YES holder a total loss and
    every NO holder a full win on resolution, whichever way the market went. A
    close writes a permanent realized P&L; waiting one more check costs nothing
    by comparison.
    """
    if not market_closed:
        return None
    current = primary_price(snapshot)
    if current is not None:
        exit_price: float | None = current
        if current > 0.98:
            exit_price = 1.0
        elif current < 0.02:
            exit_price = 0.0
        else:
            return None
    else:
        exit_price = settled_yes_price(snapshot)
    if exit_price is None:
        return None
    return "market_closed", exit_price, [
        {
            "type": "market_closed",
            "summary": "Market closed or resolved",
            "exit_price": exit_price,
            **market_context(snapshot),
        }
    ]


#: Statuses for a market that was voided rather than resolved: nothing pays
#: out on either side, the stake comes back.
CANCELLED_STATUSES = frozenset({"cancelled", "canceled", "voided", "void"})


def is_market_cancelled(market: dict[str, Any]) -> bool:
    if not isinstance(market, dict):
        return False
    return str(market.get("status") or "").strip().lower() in CANCELLED_STATUSES


def cancellation_exit(
    snapshot: dict[str, Any], *, entry_price: Any
) -> tuple[str, float, list[dict[str, Any]]] | None:
    """``(reason, yes_price, criteria)`` closing a voided market at its entry, or None.

    A cancelled market neither resolves YES nor NO, so ``resolution_exit``
    cannot read an outcome from it and the position would stay open forever.
    The holder's stake is refunded: booking the close at the entry price makes
    the P&L exactly zero before costs.
    """
    if not is_market_cancelled(snapshot):
        return None
    price = optional_float(entry_price)
    if price is None or not 0.0 < price < 1.0:
        return None
    return "market_cancelled", price, [
        {
            "type": "market_cancelled",
            "summary": "Market cancelled; stake refunded at the entry price",
            "exit_price": price,
            **market_context(snapshot),
        }
    ]


def held_side_price(yes_price: float, side: str) -> float:
    """A YES quote as the side actually held pays it."""
    return (1.0 - yes_price) if str(side or "").strip().lower() == "no" else yes_price


def crossed_exit_level(
    exit_plan: Any,
    *,
    side: str,
    yes_price: float,
    kinds: tuple[str, ...] = ("take_profit", "stop_loss"),
) -> tuple[str, float] | None:
    """``(kind, threshold)`` of the first of a position's own levels the price crossed.

    Levels are on the held side: a take-profit is crossed at or above its
    threshold, a stop-loss at or below. A rule with an unreadable threshold is
    skipped, never guessed.
    """
    held = held_side_price(yes_price, side)
    for rule in exit_plan or []:
        if not isinstance(rule, dict):
            continue
        kind = str(rule.get("type") or "").strip().lower()
        if kind not in kinds:
            continue
        try:
            threshold = float(rule.get("threshold"))
        except (TypeError, ValueError):
            continue
        if (kind == "take_profit" and held >= threshold) or (
            kind == "stop_loss" and held <= threshold
        ):
            return kind, threshold
    return None
