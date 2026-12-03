"""Control-plane PredExon access for the markets desk, live marks and wallet reconcile.

These helpers unwrap a Predexon tool envelope into the shapes those callers
already use. The tools run through ``clients.vendor_tools``, in this process.
The module name predates the move off Unified MCP.

Market detail uses ``get_market_snapshot``. Holders, smart-money positioning,
and the market leaderboard use the server-only ``cp_market_context`` tool,
which calls Predexon's smart-money endpoints. Price history is the public
CLOB series; open-interest history comes from ``cp_market_charts``.
"""
from __future__ import annotations

import json
import math
import os
import re
from typing import Any

import httpx

from clients.vendor_tools import call_provider_tool

_GAMMA_MARKETS = "https://gamma-api.polymarket.com/markets"
_CLOB_PRICES = "https://clob.polymarket.com/prices-history"

_WALLET_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")


def markets_configured() -> bool:
    """Whether a Predexon tool call can succeed from this process."""
    return bool((os.getenv("PREDEXON_API_KEY") or "").strip())


def normalize_wallet_address(address: str) -> str | None:
    raw = str(address or "").strip()
    if _WALLET_RE.match(raw):
        return raw.lower()
    return None


def _data(result: dict[str, Any]) -> Any:
    if not isinstance(result, dict):
        return None
    if result.get("success") is False:
        return None
    return result.get("data")


def _error_payload(result: dict[str, Any]) -> dict[str, Any]:
    err = ""
    if isinstance(result, dict):
        err = str(result.get("error") or "")
        data = result.get("data")
        if isinstance(data, dict) and data.get("error"):
            return data
    return {"error": err or "tool call failed"}


def _string_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if not isinstance(value, str) or not value.strip():
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def yes_clob_token_id(market: dict[str, Any]) -> str:
    """CLOB token for the Yes outcome, else the first token."""
    ids = _string_list(market.get("clobTokenIds"))
    if not ids:
        return ""
    labels = _string_list(market.get("outcomes"))
    yes = next(
        (index for index, label in enumerate(labels) if label.strip().lower() == "yes"),
        0,
    )
    if yes >= len(ids):
        yes = 0
    return str(ids[yes] or ids[0] or "").strip()


def candlesticks_from_clob_history(history: list[Any]) -> dict[str, Any]:
    """Map public ``{t, p}`` prices into the detail modal's candle rows."""
    candles: list[dict[str, Any]] = []
    for row in history:
        if not isinstance(row, dict):
            continue
        try:
            timestamp = int(row.get("t"))
            price = float(row.get("p"))
        except (TypeError, ValueError):
            continue
        if timestamp <= 0 or price < 0 or price > 1:
            continue
        candles.append({"end_period_ts": timestamp, "price": {"close": price}})
    return {"candlesticks": candles}


def open_interest_points(payload: Any) -> list[dict[str, Any]]:
    """Predexon's ``open_interest_over_time`` rows as ``{timestamp, open_interest_usd}``,
    oldest first. A row without a positive timestamp or a finite, non-negative
    value is dropped."""
    rows = payload.get("open_interest_over_time") if isinstance(payload, dict) else None
    points: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            timestamp = int(row.get("timestamp"))
            value = float(row.get("open_interest_usd"))
        except (TypeError, ValueError):
            continue
        if timestamp <= 0 or not math.isfinite(value) or value < 0:
            continue
        points.append({"timestamp": timestamp, "open_interest_usd": value})
    points.sort(key=lambda point: point["timestamp"])
    return points


def market_context_view(data: dict[str, Any]) -> dict[str, Any]:
    """Flatten ``get_smart_money_context`` into the lists the detail modal reads."""
    positioning = data.get("positioning")
    top = data.get("top_holders")
    if isinstance(top, dict):
        holders = top.get("holders") if isinstance(top.get("holders"), list) else top.get("entries")
    elif isinstance(top, list):
        holders = top
    else:
        holders = []
    board = data.get("market_leaderboard")
    if isinstance(board, list):
        traders = board
    elif isinstance(board, dict):
        rows = board.get("entries") or board.get("wallets") or board.get("leaderboard")
        traders = rows if isinstance(rows, list) else []
    else:
        traders = []
    return {
        "condition_id": data.get("condition_id"),
        "window": data.get("window"),
        "smart_money": positioning if isinstance(positioning, dict) else {},
        "holders": [row for row in holders if isinstance(row, dict)] if isinstance(holders, list) else [],
        "market_leaderboard": [row for row in traders if isinstance(row, dict)],
    }


async def fetch_market_by_condition_id(
    condition_id: str, *, slug: str = "", title: str = ""
) -> dict[str, Any] | None:
    result = await call_provider_tool(
        "get_market_snapshot",
        {"condition_id": condition_id, "slug": slug, "title": title},
    )
    data = _data(result)
    if not isinstance(data, dict):
        return None
    market = data.get("market")
    return market if isinstance(market, dict) else None


async def enrich_market_from_charts(
    market: dict[str, Any], condition_id: str
) -> dict[str, Any]:
    del condition_id
    return market


async def get_polymarket_candlesticks(
    condition_id: str, *, interval: int = 1440
) -> dict[str, Any]:
    """Yes-price history from the public CLOB, shaped as candlestick closes.

    ``interval`` is the old Predexon minute bucket. The public series is the
    full history; there is no candlestick tool on Unified MCP.
    """
    del interval
    cid = str(condition_id or "").strip()
    if not cid:
        return {"candlesticks": []}
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            gamma = await client.get(
                _GAMMA_MARKETS,
                params={"condition_ids": cid},
                headers={"Accept": "application/json"},
            )
            gamma.raise_for_status()
            rows = gamma.json()
            market = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
            token = yes_clob_token_id(market)
            if not token:
                return {"candlesticks": []}
            history_res = await client.get(
                _CLOB_PRICES,
                params={"market": token, "interval": "max", "fidelity": "80"},
                headers={"Accept": "application/json"},
            )
            history_res.raise_for_status()
            payload = history_res.json()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("price history unavailable") from exc
    points = payload.get("history") if isinstance(payload, dict) else []
    return candlesticks_from_clob_history(points if isinstance(points, list) else [])


async def get_polymarket_open_interest(
    condition_id: str, *, granularity: str = "week"
) -> dict[str, Any]:
    """Open-interest history is not a registered MCP tool."""
    del condition_id, granularity
    return {"open_interest_over_time": []}


async def fetch_open_interest_history(
    condition_id: str, *, granularity: str = "week"
) -> dict[str, Any]:
    """Open-interest history for one market, as ``{"points": [...]}``."""
    result = await call_provider_tool(
        "cp_market_charts",
        {"condition_id": condition_id, "granularity": granularity},
    )
    data = _data(result)
    if not isinstance(data, dict):
        return _error_payload(result)
    history = data.get("open_interest")
    if not isinstance(history, dict) or history.get("error"):
        return {"error": str((history or {}).get("error") or "open interest unavailable")}
    return {"points": open_interest_points(history)}


async def fetch_market_context(
    condition_id: str,
    *,
    holders_limit: int = 20,
    leaderboard_limit: int = 20,
    window: str = "all_time",
) -> dict[str, Any]:
    """Holders, positioning, and leaderboard via the control-plane tool.

    ``cp_market_context`` calls Predexon's smart-money, top-holders, and
    market-leaderboard endpoints and already returns the lists the detail
    modal reads. A nested ``get_smart_money_context`` envelope is flattened
    the same way, so a stored row from either tool stays readable.
    """
    result = await call_provider_tool(
        "cp_market_context",
        {
            "condition_id": condition_id,
            "holders_limit": holders_limit,
            "leaderboard_limit": leaderboard_limit,
            "window": window,
        },
    )
    data = _data(result)
    if not isinstance(data, dict):
        return _error_payload(result)
    if "positioning" in data or "top_holders" in data:
        return market_context_view(data)
    errors = data.get("partial_errors")
    holders = data.get("holders") if isinstance(data.get("holders"), list) else []
    board = (
        data.get("market_leaderboard")
        if isinstance(data.get("market_leaderboard"), list)
        else []
    )
    smart = data.get("smart_money") if isinstance(data.get("smart_money"), dict) else {}
    if errors and not holders and not board and not smart:
        message = errors[0] if isinstance(errors, list) and errors else errors
        return {"error": str(message)}
    return data


async def fetch_smart_money_feed(**kwargs: Any) -> dict[str, Any]:
    arguments = {
        "status": kwargs.get("status") or "open",
        "sort_by": kwargs.get("sort_by") or "smart_volume",
        "window": kwargs.get("window") or "all_time",
        "limit": kwargs.get("limit") or 20,
        "pagination_key": kwargs.get("pagination_key") or "",
    }
    result = await call_provider_tool("cp_smart_money_feed", arguments)
    data = _data(result)
    return data if isinstance(data, dict) else _error_payload(result)


async def fetch_wallet_leaderboard(**kwargs: Any) -> dict[str, Any]:
    arguments = {
        "sort_by": kwargs.get("sort_by") or "total_pnl",
        "window": kwargs.get("window") or "all_time",
        "style": kwargs.get("style") or "",
        "exclude_style": kwargs.get("exclude_style") or "",
        "limit": kwargs.get("limit") or 20,
        "pagination_key": kwargs.get("pagination_key") or "",
    }
    result = await call_provider_tool("cp_wallet_leaderboard", arguments)
    data = _data(result)
    return data if isinstance(data, dict) else _error_payload(result)


async def fetch_wallets_filter(
    markets: str,
    *,
    market_logic: str = "OR",
    sort_by: str = "total_pnl",
    window: str = "all_time",
    limit: int = 20,
    pagination_key: str | None = None,
) -> dict[str, Any]:
    result = await call_provider_tool(
        "cp_wallets_filter",
        {
            "markets": markets,
            "market_logic": market_logic,
            "sort_by": sort_by,
            "window": window,
            "limit": limit,
            "pagination_key": pagination_key or "",
        },
    )
    data = _data(result)
    return data if isinstance(data, dict) else _error_payload(result)


async def fetch_cohort_stats(*, window: str = "all_time") -> dict[str, Any]:
    result = await call_provider_tool("cp_cohort_stats", {"window": window})
    data = _data(result)
    return data if isinstance(data, dict) else _error_payload(result)


async def fetch_wallet_detail(wallet: str, **kwargs: Any) -> dict[str, Any]:
    result = await call_provider_tool(
        "cp_wallet_detail",
        {
            "wallet": wallet,
            "include_similar": bool(kwargs.get("include_similar")),
            "include_cluster": bool(kwargs.get("include_cluster")),
            "similar_sort": kwargs.get("similar_sort") or "overlap",
            "similar_limit": kwargs.get("similar_limit") or 5,
        },
    )
    data = _data(result)
    return data if isinstance(data, dict) else _error_payload(result)


async def fetch_similar_wallets(
    wallet: str, *, sort: str = "overlap", limit: int = 20, window: str = "all_time"
) -> dict[str, Any]:
    result = await call_provider_tool(
        "cp_similar_wallets",
        {"wallet": wallet, "sort": sort, "limit": limit, "window": window},
    )
    data = _data(result)
    return data if isinstance(data, dict) else _error_payload(result)


async def get_polymarket_all_positions_paginated(
    wallet: str, *, include_closed: bool = True, max_pages: int = 10
) -> dict[str, Any]:
    result = await call_provider_tool(
        "cp_wallet_positions",
        {
            "wallet": wallet,
            "include_closed": include_closed,
            "max_pages": max_pages,
        },
    )
    data = _data(result)
    return data if isinstance(data, dict) else {}


async def get_polymarket_wallet_cluster(wallet: str) -> dict[str, Any]:
    result = await call_provider_tool("cp_wallet_cluster", {"wallet": wallet})
    data = _data(result)
    return data if isinstance(data, dict) else {}


async def get_market_snapshots(condition_ids: list[str]) -> dict[str, Any]:
    result = await call_provider_tool(
        "get_market_snapshots", {"condition_ids": condition_ids}
    )
    data = _data(result)
    return data if isinstance(data, dict) else {}
