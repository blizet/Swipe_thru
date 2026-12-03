"""Read the public Polymarket book and market trade feed for Brainstorm."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import httpx

from clients.polymarket_public import get_json
from vendors.transport import ProviderError

_GAMMA_MARKETS = "https://gamma-api.polymarket.com/markets"
_CLOB_BOOK = "https://clob.polymarket.com/book"
_DATA_TRADES = "https://data-api.polymarket.com/v2/trades"


def _yes_token(market: dict[str, Any]) -> str:
    raw = market.get("clobTokenIds") or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    if not isinstance(raw, list):
        raw = []
    outcomes = market.get("outcomes") or []
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except ValueError:
            outcomes = []
    yes_index = next(
        (i for i, outcome in enumerate(outcomes) if str(outcome).lower() == "yes"), 0
    )
    if yes_index < len(raw):
        token = str(raw[yes_index]).strip()
        if token.isdigit():
            return token
    direct = str(market.get("tokenId") or market.get("token_id") or "").strip()
    return direct if direct.isdigit() else ""


def _trade_time(value: Any) -> str | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return str(value)
    if numeric > 1_000_000_000_000:
        numeric /= 1000
    try:
        return datetime.fromtimestamp(numeric, tz=UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return str(value)


def _levels(raw: Any, *, reverse: bool) -> list[dict[str, float]]:
    levels: list[dict[str, float]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            price, size = float(item["price"]), float(item["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= price <= 1 and size > 0:
            levels.append({"price": price, "size": size})
    return sorted(levels, key=lambda level: level["price"], reverse=reverse)[:5]


def _trades(raw: Any, condition_id: str) -> list[dict[str, Any]]:
    rows = raw.get("data") if isinstance(raw, dict) else raw
    trades: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        row_cid = str(row.get("condition_id") or row.get("conditionId") or "")
        if row_cid and row_cid.lower() != condition_id.lower():
            continue
        trades.append({
            "price": row.get("price"),
            "size": row.get("size"),
            "side": row.get("side"),
            "outcome": row.get("outcome"),
            "timestamp": _trade_time(row.get("timestamp") or row.get("created_at")),
        })
        if len(trades) >= 5:
            break
    return trades


async def fetch_market_order_flow(
    condition_id: str, market: dict[str, Any]
) -> dict[str, Any]:
    """Return independent book/trade results so a partial outage stays visible."""
    token = _yes_token(market)
    if not token:
        try:
            rows = await get_json(
                _GAMMA_MARKETS, params={"condition_ids": condition_id}, operation="GET markets"
            )
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                token = _yes_token(rows[0])
        except (httpx.HTTPError, ValueError, ProviderError):
            pass

    async def _book() -> dict[str, Any]:
        if not token:
            return {"error": "YES CLOB token unavailable"}
        raw = await get_json(_CLOB_BOOK, params={"token_id": token}, operation="GET book")
        if not isinstance(raw, dict):
            return {"error": "Order book response was invalid"}
        bids = _levels(raw.get("bids"), reverse=True)
        asks = _levels(raw.get("asks"), reverse=False)
        return {"bids": bids, "asks": asks, "token_id": token}

    async def _recent() -> list[dict[str, Any]]:
        raw = await get_json(
            _DATA_TRADES, params={"condition": condition_id, "limit": 5}, operation="GET trades"
        )
        return _trades(raw, condition_id)

    book_result, trades_result = await asyncio.gather(
        _book(), _recent(), return_exceptions=True
    )

    book = (
        {"error": "Order book unavailable"}
        if isinstance(book_result, BaseException) else book_result
    )
    if isinstance(trades_result, BaseException):
        return {"order_book": book, "recent_trades_error": "Recent trades unavailable"}
    return {"order_book": book, "recent_trades": trades_result}
