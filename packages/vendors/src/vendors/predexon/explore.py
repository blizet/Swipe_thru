"""Direct Predexon reads for stored market panel data.

The demand worker stores normalized market details and open-interest history.
Requests share the vendor transport's limits and sanitized error handling.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any, TypedDict

import httpx

from vendors.predexon.client import (
    PredexonAPIError,
    _predexon_request,
    aclose_predexon_client,
)


_DEFAULT_API_BASE = "https://api.predexon.com"
_DEFAULT_TIMEOUT_S = 4.0
_MAX_LIMIT = 100

_SAFE_MESSAGES: dict[str, str] = {
    "not_configured": "PREDEXON_API_KEY is required for Predexon requests",
    "timeout": "Predexon request timed out",
    "invalid_json": "Predexon returned invalid JSON",
    "circuit_open": "Predexon is temporarily unavailable",
}


class OpenInterestPoint(TypedDict):
    timestamp: int
    open_interest_usd: float


class PredexonError(PredexonAPIError):
    """A Predexon failure with no response body in its message, safe to store
    next to a row. Carries the shared transport's failure class and status."""


def _api_base() -> str:
    return (os.getenv("PREDEXON_API_BASE") or _DEFAULT_API_BASE).rstrip("/")


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _market_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        rows = payload.get("markets") or payload.get("data") or payload.get("results") or []
    elif isinstance(payload, list):
        rows = payload
    else:
        rows = []
    return [row for row in rows if isinstance(row, dict)]


def normalize_open_interest(payload: Any) -> list[OpenInterestPoint]:
    """Keep only valid vendor points, in the chronological panel contract."""
    rows = _as_dict(payload).get("open_interest_over_time")
    points: list[OpenInterestPoint] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            timestamp = int(row.get("timestamp"))
            value = float(row.get("open_interest_usd"))
        except (TypeError, ValueError):
            continue
        if timestamp > 0 and value >= 0 and math.isfinite(value):
            points.append({"timestamp": timestamp, "open_interest_usd": value})
    return sorted(points, key=lambda point: point["timestamp"])


def _outcomes(raw: Any) -> tuple[list[str], list[float]]:
    labels: list[str] = []
    prices: list[float] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            label = str(item.get("label") or item.get("name") or "").strip()
            price = _number(item.get("price"))
        else:
            label = str(item or "").strip()
            price = 0.0
        if label:
            labels.append(label)
            prices.append(price)
    return labels, prices


def normalize_market(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Predexon market data in the market card contract."""
    question = str(raw.get("question") or raw.get("title") or "").strip()
    condition_id = str(raw.get("condition_id") or raw.get("conditionId") or "").strip()
    if not question or not condition_id:
        return None
    metrics = _as_dict(raw.get("rolling_metrics"))
    labels, prices = _outcomes(raw.get("outcomes"))
    volume_1d = _number(metrics.get("volume_1d") or raw.get("volume_1d"))
    return {
        "id": str(raw.get("market_id") or raw.get("id") or condition_id),
        "question": question,
        "title": str(raw.get("title") or question),
        "image": raw.get("image_url") or raw.get("icon_url") or raw.get("image") or None,
        "slug": str(raw.get("market_slug") or raw.get("slug") or ""),
        "eventSlug": str(raw.get("event_slug") or raw.get("eventSlug") or ""),
        "conditionId": condition_id,
        "tokenId": str(raw.get("token_id") or raw.get("tokenId") or ""),
        "status": str(raw.get("status") or "open").lower(),
        "closed": str(raw.get("status") or "").lower() == "closed",
        "active": str(raw.get("status") or "").lower() != "closed",
        "archived": False,
        "outcomes": labels,
        "outcomePrices": prices,
        "volume": _number(raw.get("total_volume_usd") or raw.get("volume")),
        "volume24hr": volume_1d,
        "liquidity": _number(raw.get("liquidity_usd") or raw.get("liquidity")),
        "endDate": str(raw.get("end_time") or raw.get("close_time") or ""),
        "rollingMetrics": {"volume_1d": volume_1d},
        "oneDayPriceChange": _number(metrics.get("price_change_1d")),
        "relatedMarkets": [],
    }


def _holder_entry(raw: dict[str, Any]) -> dict[str, Any]:
    user = raw.get("user")
    user_data = _as_dict(user)
    address = str(
        raw.get("address") or raw.get("wallet") or user_data.get("address") or user or ""
    ).strip().lower()
    shares = _number(raw.get("position_shares"))
    avg_price = _number(raw.get("avg_price"))
    value = _number(raw.get("position_value_usd")) or shares * avg_price
    side = str(raw.get("side") or "").strip()
    return {
        "address": address,
        "display_name": str(raw.get("display_name") or ""),
        "rank": int(_number(raw.get("rank"))),
        "side": side,
        "side_label": side.capitalize() if side else "",
        "position_shares": shares,
        "position_value_usd": value,
        "avg_price": avg_price,
        "realized_pnl": _number(raw.get("realized_pnl")),
        "unrealized_pnl": _number(raw.get("unrealized_pnl")),
        "total_pnl": _number(raw.get("total_pnl")),
        "trade_count": int(_number(raw.get("trade_count"))),
    }


def _leaderboard_entry(raw: dict[str, Any]) -> dict[str, Any]:
    user = raw.get("user")
    user_data = _as_dict(user)
    metrics = _as_dict(raw.get("metrics"))
    address = str(
        raw.get("address") or raw.get("wallet") or user_data.get("address") or user or ""
    ).strip().lower()
    realized = _number(metrics.get("realized_pnl") or raw.get("realized_pnl"))
    total = _number(metrics.get("total_pnl") or raw.get("total_pnl")) or realized
    return {
        "address": address,
        "display_name": str(raw.get("display_name") or ""),
        "rank": int(_number(raw.get("rank"))),
        "realized_pnl": realized,
        "total_pnl": total,
        "volume": _number(metrics.get("volume") or raw.get("volume")),
        "roi": _number(metrics.get("roi") or raw.get("roi")),
        "win_rate": _number(metrics.get("win_rate") or raw.get("win_rate")),
        "trades": int(_number(metrics.get("trades") or raw.get("trades"))),
        "profit_factor": _number(metrics.get("profit_factor") or raw.get("profit_factor")),
        "trading_styles": _as_dict(raw.get("trading_styles")),
        "entry_edge": raw.get("entry_edge"),
    }


async def close_predexon_client() -> None:
    """Release the process's Predexon pool at control-plane shutdown (and in tests)."""
    await aclose_predexon_client()


@dataclass
class PredexonClient:
    """Bounded direct HTTP access to the market-panel provider surface."""

    client: httpx.AsyncClient | None = None
    api_base: str | None = None

    async def _get(self, endpoint: str, *, params: dict[str, Any] | None = None) -> Any:
        try:
            return await _predexon_request(
                "GET",
                endpoint,
                params=params,
                client=self.client,
                api_base=self.api_base or _api_base(),
                timeout=httpx.Timeout(_DEFAULT_TIMEOUT_S, connect=1.0),
            )
        except PredexonAPIError as exc:
            if exc.status_code is not None:
                message = f"Predexon returned HTTP {exc.status_code}"
            else:
                message = _SAFE_MESSAGES.get(exc.failure_class, "Predexon request failed")
            raise PredexonError(
                message,
                failure_class=exc.failure_class,
                operation=endpoint,
                status_code=exc.status_code,
            ) from exc


    async def market_detail(self, condition_id: str) -> dict[str, Any] | None:
        cid = str(condition_id or "").strip().lower()
        if not cid:
            return None
        payload = await self._get(
            "/v2/polymarket/markets/keyset",
            params={"condition_id": [cid], "limit": 5},
        )
        for raw in _market_items(payload):
            card = normalize_market(raw)
            if card and card["conditionId"].lower() == cid:
                return card
        return None

    async def candlesticks(self, condition_id: str, *, interval: int = 1440) -> dict[str, Any]:
        cid = str(condition_id or "").strip()
        if not cid:
            return {"candlesticks": []}
        payload = await self._get(
            f"/v2/polymarket/candlesticks/{cid}", params={"interval": int(interval)}
        )
        return _as_dict(payload)

    async def open_interest(self, condition_id: str, *, granularity: str = "week") -> dict[str, Any]:
        cid = str(condition_id or "").strip()
        if not cid:
            return {"points": []}
        payload = await self._get(
            f"/v2/polymarket/markets/{cid}/open_interest",
            params={"granularity": str(granularity or "week")},
        )
        return {"points": normalize_open_interest(payload)}


_client: PredexonClient | None = None


def get_predexon_client() -> PredexonClient:
    global _client
    if _client is None:
        _client = PredexonClient()
    return _client


async def fetch_market_by_condition_id(condition_id: str, *, slug: str = "", title: str = "") -> dict[str, Any] | None:
    del slug, title
    return await get_predexon_client().market_detail(condition_id)


async def fetch_open_interest_history(condition_id: str) -> dict[str, Any]:
    return await get_predexon_client().open_interest(condition_id)
