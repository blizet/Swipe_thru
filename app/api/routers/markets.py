"""Stored market panel data, smart activity, cohorts, and leaderboard.

Panel routes read market_data_cache and enqueue misses for the demand worker.
X-Market-Cache reports hit, stale, or pending.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter

import re

from agents.market_refresh import (
    detail_key,
    get_market_refresher,
    open_interest_key,
    series_key,
)
from agents.predexon_mcp import candlesticks_from_clob_history
from core import utc_clock
from storage.market_cache import (
    Payload,
    get_market_cache_store,
)
from api.deps import (
    Any,
    JSONResponse,
    Request,
    asyncio,
    config_status,
    fetch_cohort_stats,
    fetch_smart_money_feed,
    fetch_wallet_leaderboard,
    fetch_wallets_filter,
)

logger = logging.getLogger(__name__)

_CONDITION_ID = re.compile(r"^0x[0-9a-fA-F]{64}$")

router = APIRouter()


async def _stored(key: str, hints: dict[str, str] | None = None) -> tuple[Payload | None, str]:
    """The stored row for ``key`` and how it is served: hit, stale, or pending.

    A missing or expired market row is queued for the control plane to fetch;
    the request itself never waits on an upstream call.
    """
    try:
        row = await asyncio.to_thread(get_market_cache_store().get, key)
    except Exception:
        logger.warning("market data cache read of %s failed", key, exc_info=True)
        row = None
    if row is not None and utc_clock.utc_now() < row.expires_at:
        return row.payload, "hit"
    get_market_refresher().request(key, hints)
    if row is None:
        return None, "pending"
    return row.payload, "stale"


def _pending() -> JSONResponse:
    return JSONResponse(
        {"pending": True}, status_code=202, headers={"X-Market-Cache": "pending"}
    )


def _served(payload: Payload, served: str, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers={"X-Market-Cache": served})


def _charts_payload(condition_id: str, points: list[Any]) -> dict[str, Any]:
    return {
        "condition_id": condition_id,
        "candlesticks": candlesticks_from_clob_history(points),
    }


def _open_interest_payload(condition_id: str, history: Payload | None) -> dict[str, Any]:
    return {
        "condition_id": condition_id,
        "open_interest_over_time": (history or {}).get("points") or [],
    }


async def _series_points(cid: str) -> tuple[list[Any] | None, str]:
    """Read cached price points."""
    series, served = await _stored(series_key(cid))
    return (None if series is None else series.get("points") or []), served


async def _open_interest_points(cid: str) -> tuple[list[Any] | None, str]:
    """Read cached open-interest history."""
    history, served = await _stored(open_interest_key(cid))
    return (None if history is None else history.get("points") or []), served


@router.get("/api/markets/charts")
async def market_charts(request: Request):
    """Stored price series for the detail view, shaped as candlestick closes."""
    condition_id = str(request.query_params.get("condition_id") or "").strip()
    if not condition_id:
        return JSONResponse({"error": "condition_id is required"}, status_code=400)
    if not _CONDITION_ID.match(condition_id):
        # Never stored, so there is no series to serve.
        return JSONResponse(_charts_payload(condition_id, []))

    points, served = await _series_points(condition_id.lower())
    if points is None:
        return _pending()
    return _served(_charts_payload(condition_id, points), served)


@router.get("/api/markets/open-interest")
async def market_open_interest(request: Request):
    """Stored open-interest history for the detail view.

    Its own route, so the panel's price chart never waits on this row.
    """
    condition_id = str(request.query_params.get("condition_id") or "").strip()
    if not condition_id:
        return JSONResponse({"error": "condition_id is required"}, status_code=400)
    if not _CONDITION_ID.match(condition_id):
        # Never stored, so there is no history to serve.
        return JSONResponse(_open_interest_payload(condition_id, None))

    points, served = await _open_interest_points(condition_id.lower())
    if points is None:
        return _pending()
    return _served(_open_interest_payload(condition_id, {"points": points}), served)


@router.get("/api/markets/detail")
async def market_detail_lookup(request: Request):
    """Stored market card for the in-app detail modal."""
    condition_id = str(request.query_params.get("condition_id") or "").strip()
    if not condition_id:
        return JSONResponse({"error": "condition_id is required"}, status_code=400)

    slug = str(request.query_params.get("slug") or "").strip()
    title = str(request.query_params.get("title") or "").strip()
    stored: Payload | None = None
    served = "hit"
    if _CONDITION_ID.match(condition_id):
        stored, served = await _stored(
            detail_key(condition_id), hints={"slug": slug, "title": title}
        )
        if stored is None:
            return _pending()
        if stored.get("market"):
            return _served({"market": stored["market"]}, served)
    if not (title or slug):
        return _served({"error": "Market not found."}, served, status_code=404)

    # Built from this request's own title and slug, so it is never stored.
    stub = {
        "question": title or slug.replace("-", " ").title(),
        "conditionId": condition_id,
        "slug": slug,
        "status": "open",
        "outcomes": [],
        "outcomePrices": [],
    }
    return _served({"market": stub}, served)


@router.get("/api/smart-money/activity")
async def smart_money_activity_lookup(request: Request):
    """Global feed of markets where smart wallets are active."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)

    status = str(request.query_params.get("status") or "open").strip().lower() or "open"
    sort_by = str(request.query_params.get("sort_by") or "smart_volume").strip()
    window = str(request.query_params.get("window") or "all_time").strip() or "all_time"
    pagination_key = str(request.query_params.get("pagination_key") or "").strip() or None
    try:
        limit = int(request.query_params.get("limit") or 20)
    except ValueError:
        limit = 20

    payload = await fetch_smart_money_feed(
        status=status,
        sort_by=sort_by,
        window=window,
        limit=max(1, min(limit, 100)),
        pagination_key=pagination_key,
    )
    if payload.get("error"):
        return JSONResponse(payload, status_code=400)
    return JSONResponse(payload)


@router.get("/api/leaderboard")
async def wallet_leaderboard_lookup(request: Request):
    """Global smart-wallet leaderboard."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)

    sort_by = str(request.query_params.get("sort_by") or "total_pnl").strip()
    window = str(request.query_params.get("window") or "all_time").strip() or "all_time"
    style = str(request.query_params.get("style") or "").strip() or None
    exclude_style = str(request.query_params.get("exclude_style") or "").strip() or None
    pagination_key = str(request.query_params.get("pagination_key") or "").strip() or None
    try:
        limit = int(request.query_params.get("limit") or 20)
    except ValueError:
        limit = 20

    payload = await fetch_wallet_leaderboard(
        sort_by=sort_by,
        window=window,
        style=style,
        exclude_style=exclude_style,
        limit=max(1, min(limit, 100)),
        pagination_key=pagination_key,
    )
    if payload.get("error"):
        return JSONResponse(payload, status_code=400)
    return JSONResponse(payload)


@router.get("/api/wallets/filter")
async def wallets_filter_lookup(request: Request):
    """Wallets filtered by shared market participation."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)

    markets = str(request.query_params.get("markets") or "").strip()
    if not markets:
        return JSONResponse({"error": "markets is required (comma-separated condition IDs)."}, status_code=400)

    market_logic = str(request.query_params.get("market_logic") or "OR").strip() or "OR"
    sort_by = str(request.query_params.get("sort_by") or "total_pnl").strip()
    window = str(request.query_params.get("window") or "all_time").strip() or "all_time"
    pagination_key = str(request.query_params.get("pagination_key") or "").strip() or None
    try:
        limit = int(request.query_params.get("limit") or 20)
    except ValueError:
        limit = 20

    payload = await fetch_wallets_filter(
        markets,
        market_logic=market_logic,
        sort_by=sort_by,
        window=window,
        limit=max(1, min(limit, 100)),
        pagination_key=pagination_key,
    )
    if payload.get("error"):
        return JSONResponse(payload, status_code=400)
    return JSONResponse(payload)


@router.get("/api/cohorts/stats")
async def cohort_stats_lookup(request: Request):
    """Aggregate performance stats by trading-style cohort."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)

    window = str(request.query_params.get("window") or "all_time").strip() or "all_time"
    min_trades_raw = request.query_params.get("min_trades")
    min_trades = int(min_trades_raw) if min_trades_raw not in (None, "") else None

    payload = await fetch_cohort_stats(min_trades=min_trades, window=window)
    if payload.get("error"):
        return JSONResponse(payload, status_code=400)
    return JSONResponse(payload)
