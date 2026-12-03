"""Server-only PredExon tools used by the control-plane markets desk.

These are not on any agent's catalog. The API calls them over MCP HTTP so
PredExon credentials stay on this process.
"""
from __future__ import annotations

import asyncio
from typing import Any

from vendors.envelope import err, ok
from vendors.predexon.client import (
    enrich_market_from_charts,
    fetch_market_by_condition_id,
    fetch_normalized_polymarket_keyset,
    get_polymarket_all_positions_paginated,
    get_polymarket_candlesticks,
    get_polymarket_open_interest,
    get_polymarket_wallet_cluster,
)
from vendors.predexon.smart_money_tools import (
    fetch_cohort_stats,
    fetch_market_context,
    fetch_smart_money_feed,
    fetch_wallet_leaderboard,
    fetch_wallets_filter,
)
from vendors.predexon.wallet_tools import fetch_similar_wallets, fetch_wallet_detail


def _payload(tool: str, value: Any) -> dict[str, Any]:
    if isinstance(value, dict) and value.get("error"):
        return err(tool, str(value.get("error") or "predexon error"))
    return ok(tool, value)


async def cp_market_detail(
    *,
    condition_id: str,
    slug: str = "",
    title: str = "",
) -> dict[str, Any]:
    tool = "cp_market_detail"
    try:
        market = await fetch_market_by_condition_id(
            condition_id, slug=slug, title=title
        )
        if market:
            market = await enrich_market_from_charts(market, condition_id)
        return ok(tool, {"market": market})
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


#: Most markets one listing returns: enough to rank a category's topics.
_KEYSET_MAX = 100
#: "Actively traded": at least this many trades in a day, priced away from 0 and 1.
_TRENDING_MIN_TRADES_1D = 20
_TRENDING_PRICE_RANGE = (0.03, 0.97)


def _actively_traded(market: dict[str, Any]) -> bool:
    try:
        trades = int(market.get("trades1d") or 0)
        prices = market.get("outcomePrices") or []
        yes = float(prices[0]) if isinstance(prices, list) and prices else None
    except (TypeError, ValueError):
        return False
    low, high = _TRENDING_PRICE_RANGE
    return trades >= _TRENDING_MIN_TRADES_1D and yes is not None and low <= yes <= high


async def cp_markets_keyset(
    *,
    tags: list[str] | None = None,
    search: str = "",
    limit: int = 50,
    trending: bool = False,
) -> dict[str, Any]:
    """Open, tradeable markets by 24-hour volume, by tag and/or a title search.

    ``trending`` keeps only actively traded markets priced between 3% and 97%:
    the "what's hot" list, not a category's long tail. Those filters run here,
    on the plain listing: sent to Predexon as query filters the same listing
    ran past its timeout.
    """
    tool = "cp_markets_keyset"
    clean_tags = [str(tag).strip() for tag in (tags or []) if str(tag or "").strip()]
    query = str(search or "").strip()
    try:
        bounded = max(1, min(int(limit), _KEYSET_MAX))
        markets = await fetch_normalized_polymarket_keyset(
            tags=clean_tags or None,
            search=query or None,
            sort="volume_1d",
            limit=_KEYSET_MAX if trending else bounded,
            min_trades_1d=0,
        )
        if trending:
            markets = [market for market in markets if _actively_traded(market)]
        return ok(tool, markets[:bounded])
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


async def cp_market_charts(
    *,
    condition_id: str,
    interval: int = 1440,
    granularity: str = "week",
) -> dict[str, Any]:
    tool = "cp_market_charts"
    # These are independent upstreams. A failed CLOB price lookup must not
    # prevent the open-interest row from reaching the control-plane cache.
    candles_result, interest_result = await asyncio.gather(
        get_polymarket_candlesticks(condition_id, interval=interval),
        get_polymarket_open_interest(condition_id, granularity=granularity),
        return_exceptions=True,
    )
    if isinstance(candles_result, asyncio.CancelledError):
        raise candles_result
    if isinstance(interest_result, asyncio.CancelledError):
        raise interest_result
    candlesticks = (
        {"error": str(candles_result)}
        if isinstance(candles_result, Exception)
        else candles_result
    )
    open_interest = (
        {"error": str(interest_result)}
        if isinstance(interest_result, Exception)
        else interest_result
    )
    if candlesticks.get("error") and open_interest.get("error"):
        return err(tool, str(open_interest["error"]))
    return ok(tool, {"candlesticks": candlesticks, "open_interest": open_interest})


async def cp_market_context(
    *,
    condition_id: str,
    holders_limit: int = 20,
    leaderboard_limit: int = 20,
    window: str = "all_time",
) -> dict[str, Any]:
    tool = "cp_market_context"
    try:
        payload = await fetch_market_context(
            condition_id,
            holders_limit=holders_limit,
            leaderboard_limit=leaderboard_limit,
            window=window,
        )
        return _payload(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


async def cp_smart_money_feed(
    *,
    status: str = "open",
    sort_by: str = "smart_volume",
    window: str = "all_time",
    limit: int = 20,
    pagination_key: str = "",
) -> dict[str, Any]:
    tool = "cp_smart_money_feed"
    try:
        payload = await fetch_smart_money_feed(
            status=status,
            sort_by=sort_by,
            window=window,
            limit=limit,
            pagination_key=pagination_key or None,
        )
        return _payload(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


async def cp_wallet_leaderboard(
    *,
    sort_by: str = "total_pnl",
    window: str = "all_time",
    style: str = "",
    exclude_style: str = "",
    limit: int = 20,
    pagination_key: str = "",
) -> dict[str, Any]:
    tool = "cp_wallet_leaderboard"
    try:
        payload = await fetch_wallet_leaderboard(
            sort_by=sort_by,
            window=window,
            style=style or None,
            exclude_style=exclude_style or None,
            limit=limit,
            pagination_key=pagination_key or None,
        )
        return _payload(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


async def cp_wallets_filter(
    *,
    markets: str,
    market_logic: str = "OR",
    sort_by: str = "total_pnl",
    window: str = "all_time",
    limit: int = 20,
    pagination_key: str = "",
) -> dict[str, Any]:
    tool = "cp_wallets_filter"
    try:
        payload = await fetch_wallets_filter(
            markets,
            market_logic=market_logic,
            sort_by=sort_by,
            window=window,
            limit=limit,
            pagination_key=pagination_key or None,
        )
        return _payload(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


async def cp_cohort_stats(
    *,
    window: str = "all_time",
) -> dict[str, Any]:
    tool = "cp_cohort_stats"
    try:
        payload = await fetch_cohort_stats(window=window)
        return _payload(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


async def cp_wallet_detail(
    *,
    wallet: str,
    include_similar: bool = False,
    include_cluster: bool = False,
    similar_sort: str = "overlap",
    similar_limit: int = 5,
) -> dict[str, Any]:
    tool = "cp_wallet_detail"
    try:
        payload = await fetch_wallet_detail(
            wallet,
            include_similar=include_similar,
            include_cluster=include_cluster,
            similar_sort=similar_sort,
            similar_limit=similar_limit,
        )
        return _payload(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


async def cp_similar_wallets(
    *,
    wallet: str,
    sort: str = "overlap",
    limit: int = 20,
    window: str = "all_time",
) -> dict[str, Any]:
    tool = "cp_similar_wallets"
    try:
        payload = await fetch_similar_wallets(
            wallet, sort=sort, limit=limit, window=window
        )
        return _payload(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


async def cp_wallet_positions(
    *,
    wallet: str,
    include_closed: bool = True,
    max_pages: int = 10,
) -> dict[str, Any]:
    tool = "cp_wallet_positions"
    try:
        payload = await get_polymarket_all_positions_paginated(
            wallet, include_closed=include_closed, max_pages=max_pages
        )
        return ok(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)


async def cp_wallet_cluster(*, wallet: str) -> dict[str, Any]:
    tool = "cp_wallet_cluster"
    try:
        payload = await get_polymarket_wallet_cluster(wallet)
        return ok(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)
