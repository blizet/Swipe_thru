"""Executable Polymarket quotes: best bid and ask, and the book behind them.

Predexon's market card carries mid prices only (``bestBid``/``bestAsk`` are
always null there), not the asks a buy actually pays, so a Polymarket row
looked unpriceable and agents skipped good markets as "no executable ask".
This fills the ``yes_ask``/``no_ask``/``yes_bid``/``no_bid`` fields from
Polymarket's own public APIs:

- Gamma ``/markets?condition_ids=…`` answers many markets in one request with
  the YES token's best bid and ask. A NO buy fills against YES bids, so
  ``no_ask = 1 - yes_bid`` and ``no_bid = 1 - yes_ask``.
- The CLOB ``/book`` for the YES token gives the depth behind those prices, for
  the one market a snapshot is about.

Both are optional enrichment: a failure leaves the card exactly as Predexon
returned it.
"""
from __future__ import annotations

import json
from typing import Any

from vendors.http import request_json

def unit_price(value: Any) -> float | None:
    """A price in [0, 1], or None."""
    out = _num(value)
    if out is None or out < 0 or out > 1:
        return None
    return out


_GAMMA_MARKETS = "https://gamma-api.polymarket.com/markets"
_CLOB_BOOK = "https://clob.polymarket.com/book"
#: Gamma's condition_ids filter; one request per this many markets.
_GAMMA_CHUNK = 50
#: Price levels per side summed into a depth figure.
_BOOK_LEVELS = 5


def _provider() -> str:
    # Imported late: vendors.ownership imports the catalog, which imports this.
    from vendors.ownership import POLYMARKET_PUBLIC

    return POLYMARKET_PUBLIC


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _quote(yes_bid: float | None, yes_ask: float | None) -> dict[str, Any]:
    """Venue-card ask/bid fields from the YES book's best bid and ask.

    A price of exactly 1 (ask) or 0 (bid) is how an empty side is reported:
    nothing is offered, so there is no ask to buy at — not an ask of $1.
    """
    out: dict[str, Any] = {}
    if yes_ask is not None and 0 < yes_ask < 1:
        out["yes_ask"] = yes_ask
        out["no_bid"] = round(1.0 - yes_ask, 6)
    if yes_bid is not None and 0 < yes_bid < 1:
        out["yes_bid"] = yes_bid
        out["no_ask"] = round(1.0 - yes_bid, 6)
    if "yes_ask" in out and "yes_bid" in out:
        out["spread"] = round(out["yes_ask"] - out["yes_bid"], 6)
    return out


def order_terms(row: dict[str, Any]) -> dict[str, Any]:
    """The venue's own order terms for one Gamma market row, in the card's names.

    ``min_order_size`` is the market's share minimum (``orderMinSize``). The fee
    is read the way the control plane reads it (``market_from_sdk``): fees
    switched off is a zero rate and outranks a stale schedule; otherwise the
    ``feeSchedule`` rate and exponent. Anything the venue did not state is left
    out, never defaulted, so a consumer can tell "no fee" from "not reported".
    """
    out: dict[str, Any] = {}
    size = _num(row.get("orderMinSize"))
    if size is not None and size > 0:
        out["min_order_size"] = size
    if row.get("feesEnabled") is False:
        out["fee_rate"], out["fee_exponent"] = 0.0, 1.0
    else:
        schedule = row.get("feeSchedule")
        if isinstance(schedule, dict):
            rate, exponent = _num(schedule.get("rate")), _num(schedule.get("exponent"))
            if rate is not None and rate >= 0 and exponent is not None and exponent > 0:
                out["fee_rate"], out["fee_exponent"] = rate, exponent
    return out


def quote_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Ask/bid fields from one Gamma market row, in the venue-card names."""
    out = _quote(unit_price(_num(row.get("bestBid"))), unit_price(_num(row.get("bestAsk"))))
    out.update(order_terms(row))
    if row.get("acceptingOrders") is False:
        out["accepting_orders"] = False
    tokens = row.get("clobTokenIds")
    if isinstance(tokens, str):
        try:
            tokens = json.loads(tokens)
        except ValueError:
            tokens = None
    if isinstance(tokens, list) and tokens:
        out["yes_token_id"] = str(tokens[0])
    return out


async def quotes(condition_ids: list[str], *, timeout_s: float = 2.0) -> dict[str, dict[str, Any]]:
    """``{condition_id: quote fields}`` for the open markets Gamma knows."""
    ids = list(dict.fromkeys(str(c).strip().lower() for c in condition_ids if str(c or "").strip()))
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), _GAMMA_CHUNK):
        chunk = ids[start : start + _GAMMA_CHUNK]
        rows = await request_json(
            _provider(),
            "gamma_markets",
            "GET",
            _GAMMA_MARKETS,
            params=[("condition_ids", cid) for cid in chunk] + [("limit", str(len(chunk)))],
            timeout_s=timeout_s,
        )
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            cid = str(row.get("conditionId") or "").strip().lower()
            fields = quote_fields(row)
            if cid and fields:
                out[cid] = fields
    return out


def book_quote(book: dict[str, Any]) -> dict[str, Any]:
    """Asks, bids and depth read from the YES token's CLOB book itself.

    The book outranks Gamma's bestBid/bestAsk, which lag it: a Gamma ask of
    0.89 on a book with no asks at all read as an executable price with $0
    behind it. Every quote key is present in the result, None when that side
    of the book is empty, so it replaces whatever Gamma said.
    """
    asks = [_num(lvl.get("price")) for lvl in (book.get("asks") or []) if isinstance(lvl, dict)]
    bids = [_num(lvl.get("price")) for lvl in (book.get("bids") or []) if isinstance(lvl, dict)]
    asks = [p for p in asks if p is not None]
    bids = [p for p in bids if p is not None]
    quote = _quote(max(bids) if bids else None, min(asks) if asks else None)
    out: dict[str, Any] = {key: quote.get(key) for key in ("yes_ask", "no_ask", "yes_bid", "no_bid", "spread")}
    out.update(book_depth(book))
    return out


def book_depth(book: dict[str, Any]) -> dict[str, float]:
    """Dollars resting on each side of the YES book, top levels only.

    A YES buy fills against YES asks; a NO buy fills against YES bids, so the
    bid side's depth is the NO buyer's depth.
    """

    def side(levels: Any, best_first_key: Any) -> float:
        rows = [lvl for lvl in (levels or []) if isinstance(lvl, dict)]
        rows.sort(key=best_first_key)
        total = 0.0
        for level in rows[:_BOOK_LEVELS]:
            price, size = _num(level.get("price")), _num(level.get("size"))
            if price is not None and size is not None:
                total += price * size
        return round(total, 2)

    return {
        "yes_ask_depth_usd": side(book.get("asks"), lambda lvl: _num(lvl.get("price")) or 1.0),
        "no_ask_depth_usd": side(book.get("bids"), lambda lvl: -(_num(lvl.get("price")) or 0.0)),
    }


async def book(yes_token_id: str, *, timeout_s: float = 2.0) -> dict[str, Any]:
    """Quote and depth from the CLOB book of one YES token; {} when unreadable."""
    raw = await request_json(
        _provider(),
        "clob_book",
        "GET",
        _CLOB_BOOK,
        params={"token_id": yes_token_id},
        timeout_s=timeout_s,
    )
    return book_quote(raw) if isinstance(raw, dict) else {}


__all__ = ["book", "book_depth", "book_quote", "order_terms", "quote_fields", "quotes"]
