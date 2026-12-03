"""Predexon HTTP API client for market discovery and wallet analytics."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from vendors.polymarket.urls import polymarket_market_url, repair_polymarket_url
from vendors.transport import (
    ProviderError,
    classify_exception,
    classify_status,
    observed,
    operation_name,
    record_cache_hit,
)

logger = logging.getLogger(__name__)

SPREAD_MAX = 0.05
VOLUME_RED_FLAG = 10_000.0
VOLUME_SWEET_LO = 50_000.0
VOLUME_SWEET_HI = 500_000.0
LIQUIDITY_MIN = 10_000.0
LIQUIDITY_FULL = 50_000.0

_DEFAULT_SEARCH_LIMIT = 100
_PREDEXON_API_BASE = os.getenv("PREDEXON_API_BASE", "https://api.predexon.com").rstrip("/")
# Per-request budget. It must sit well under find_markets' inner deadline (6s,
# predexon/tools.py), which sits under the server's heavy band (7s) and the
# worker client's (8s). Override via PREDEXON_HTTP_TIMEOUT_S.
try:
    _PREDEXON_HTTP_TIMEOUT_S = float(os.getenv("PREDEXON_HTTP_TIMEOUT_S") or 2.5)
except ValueError:
    _PREDEXON_HTTP_TIMEOUT_S = 2.5

_predexon_ctx: ContextVar[dict[str, Any]] = ContextVar("predexon_ctx", default={})
_predexon_client: httpx.AsyncClient | None = None
# Gated calls are useful but do not need to be repeated for every agent in a
# wake burst. Cache only the specific callers that opt in below (find_markets'
# discovery reads opt in through ``cache_ttl_s``); failures are never stored.
# Both maps are LRU-bounded: a burst of distinct searches must not grow a
# long-lived MCP process without limit.
_predexon_response_cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
_predexon_inflight: OrderedDict[str, asyncio.Task[Any]] = OrderedDict()
_RESPONSE_CACHE_MAX_ENTRIES = 512
_INFLIGHT_MAX_ENTRIES = 256
#: Endpoints the API key's plan refused (403 ``access_denied``), by operation,
#: until when. A plan does not change between calls, and each refused call
#: still spends the key's rate limit — which the market searches share.
_PLAN_DENIED_TTL_S = 600.0
_plan_denied: dict[str, tuple[float, str]] = {}
_SMART_ACTIVITY_CACHE_TTL_S = 10 * 60
_WALLET_CACHE_TTL_S = 60 * 60


async def _shared_predexon_client() -> httpx.AsyncClient:
    """Reuse one keep-alive client across Predexon calls in this process."""
    global _predexon_client
    # No await between check and assign — safe under asyncio cooperative scheduling.
    if _predexon_client is None or _predexon_client.is_closed:
        _predexon_client = httpx.AsyncClient(
            timeout=_PREDEXON_HTTP_TIMEOUT_S,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
    return _predexon_client


async def aclose_predexon_client() -> None:
    """Close this process's pooled Predexon client (shutdown and tests)."""
    global _predexon_client
    client, _predexon_client = _predexon_client, None
    if client is not None and not client.is_closed:
        await client.aclose()


def get_predexon_context() -> dict[str, Any]:
    return dict(_predexon_ctx.get({}))


def set_predexon_context(**kwargs: Any) -> None:
    current = dict(_predexon_ctx.get({}))
    current.update({k: v for k, v in kwargs.items() if v is not None})
    _predexon_ctx.set(current)


@contextmanager
def predexon_request_context(**kwargs: Any):
    """Bind request-scoped metadata for Predexon API logging."""
    parent = dict(_predexon_ctx.get({}))
    merged = {**parent, **{k: v for k, v in kwargs.items() if v is not None}}
    token = _predexon_ctx.set(merged)
    try:
        yield
    finally:
        _predexon_ctx.reset(token)


def _log_predexon_call(tool: str, arguments: dict[str, Any]) -> None:
    ctx = get_predexon_context()
    logger.info(
        "predexon api call endpoint=%s phase=%s request_id=%s umbrella=%s page=%s args=%s",
        tool,
        ctx.get("phase", "unknown"),
        ctx.get("request_id", "-"),
        ctx.get("umbrella", "-"),
        ctx.get("page", "-"),
        json.dumps(arguments, ensure_ascii=True, default=str),
    )


class PredexonAPIError(ProviderError):
    """Raised when a Predexon HTTP API request fails."""

    def __init__(
        self,
        message: str,
        *,
        failure_class: str = "upstream",
        operation: str = "",
        status_code: int | None = None,
    ) -> None:
        super().__init__(
            message,
            provider="predexon",
            operation=operation,
            failure_class=failure_class,
            status_code=status_code,
        )


PredexonMCPError = PredexonAPIError


def _predexon_api_key() -> str:
    return os.getenv("PREDEXON_API_KEY", "").strip()


def _predexon_auth_headers(*, json_body: bool = False) -> dict[str, str]:
    api_key = _predexon_api_key()
    if not api_key:
        raise PredexonAPIError(
            "PREDEXON_API_KEY is required for Predexon API requests.",
            failure_class="not_configured",
        )
    headers = {"x-api-key": api_key, "Accept": "application/json"}
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def _request_failure(path: str, exc: httpx.HTTPError) -> PredexonAPIError:
    operation = operation_name(path)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return PredexonAPIError(
            f"Predexon REST {path} failed ({status}): {exc.response.text[:300]}",
            failure_class=classify_status(status),
            operation=operation,
            status_code=status,
        )
    return PredexonAPIError(
        f"Predexon REST {path} failed: {exc}",
        failure_class=classify_exception(exc),
        operation=operation,
    )


async def _predexon_request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    client: httpx.AsyncClient | None = None,
    api_base: str | None = None,
    timeout: httpx.Timeout | float | None = None,
) -> Any:
    """One Predexon REST request, observed. Every Predexon caller in either
    process — agent tools and the control plane's Explore client — sends
    through here, so there is one breaker and one telemetry stream per vendor."""
    headers = _predexon_auth_headers(json_body=json_body is not None)
    operation = operation_name(path)
    denied = _plan_denied.get(operation)
    if denied is not None and denied[0] > time.monotonic():
        raise PredexonAPIError(denied[1], failure_class="auth", operation=operation, status_code=403)
    url = f"{(api_base or _PREDEXON_API_BASE).rstrip('/')}{path}"
    _log_predexon_call(
        path.lstrip("/").replace("/", "_"),
        (json_body if json_body is not None else params) or {},
    )

    async def send(request_id: str) -> Any:
        http = client or await _shared_predexon_client()
        extra: dict[str, Any] = {}
        if timeout is not None:
            extra["timeout"] = timeout
        try:
            if json_body is not None:
                response = await http.post(url, json=json_body, headers=headers, **extra)
            else:
                response = await http.get(url, params=params or {}, headers=headers, **extra)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            failure = _request_failure(path, exc)
            if failure.status_code == 403 and "access_denied" in str(failure):
                _plan_denied[operation] = (
                    time.monotonic() + _PLAN_DENIED_TTL_S,
                    f"Predexon's plan for this API key does not include {operation} "
                    "(403 access_denied); this data is unavailable until the key's tier "
                    "is upgraded.",
                )
            raise failure from exc
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise PredexonAPIError(
                f"Predexon REST {path} returned invalid JSON",
                failure_class="invalid_json",
                operation=operation_name(path),
            ) from exc

    return await observed(
        "predexon",
        f"{method} {operation_name(path)}",
        send,
        refusal=lambda message, operation: PredexonAPIError(
            message, failure_class="circuit_open", operation=operation
        ),
    )


async def _predexon_rest_get(path: str, *, params: dict[str, Any] | None = None) -> Any:
    """Call Predexon REST API (x-api-key auth)."""
    return await _predexon_request("GET", path, params=params)


def clear_predexon_response_cache() -> None:
    """Clear cached responses and forget in-flight ones (primarily for tests,
    where each test's event loop must not join a request from another's)."""
    _predexon_response_cache.clear()
    _predexon_inflight.clear()
    _plan_denied.clear()


def _predexon_cache_key(path: str, params: dict[str, Any] | None) -> str:
    encoded = json.dumps(
        params or {},
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return f"{path}:{encoded}"


async def _cached_predexon_rest_get(
    path: str,
    *,
    params: dict[str, Any] | None = None,
    ttl_s: float,
    cache_if: Callable[[Any], bool] | None = None,
) -> Any:
    """Read a gated GET once per parameter set and coalesce concurrent callers.

    Both maps evict least-recently-used first past their caps. An evicted
    in-flight request still finishes for the callers already waiting on it;
    only later callers stop joining it.
    """
    if ttl_s <= 0:
        return await _predexon_rest_get(path, params=params)

    key = _predexon_cache_key(path, params)
    now = time.monotonic()
    cached = _predexon_response_cache.get(key)
    if cached is not None:
        if cached[0] > now:
            _predexon_response_cache.move_to_end(key)
            record_cache_hit("predexon", f"GET {operation_name(path)}")
            return cached[1]
        del _predexon_response_cache[key]

    task = _predexon_inflight.get(key)
    if task is not None:
        record_cache_hit("predexon", f"GET {operation_name(path)}", cache_state="coalesced")
    else:

        async def _load() -> Any:
            try:
                payload = await _predexon_rest_get(path, params=params)
                if cache_if is None or cache_if(payload):
                    _predexon_response_cache[key] = (time.monotonic() + ttl_s, payload)
                    _predexon_response_cache.move_to_end(key)
                    while len(_predexon_response_cache) > _RESPONSE_CACHE_MAX_ENTRIES:
                        _predexon_response_cache.popitem(last=False)
                return payload
            finally:
                # Only our own entry: past the cap it may have been evicted and
                # the key reused by a newer request.
                if _predexon_inflight.get(key) is asyncio.current_task():
                    del _predexon_inflight[key]

        task = asyncio.create_task(_load())
        _predexon_inflight[key] = task
        while len(_predexon_inflight) > _INFLIGHT_MAX_ENTRIES:
            _predexon_inflight.popitem(last=False)

    return await asyncio.shield(task)


async def _predexon_rest_post(path: str, *, json_body: dict[str, Any] | None = None) -> Any:
    """POST to Predexon REST API (x-api-key auth)."""
    return await _predexon_request("POST", path, json_body=json_body or {})


MARKET_TOOL_REGISTRY: tuple[dict[str, Any], ...] = (
    {
        "name": "search_markets",
        "description": "Search open Polymarket markets by natural-language keywords.",
        "parameters": {
            "query": "string, required",
            "sort": "optional: volume_1d (default) | volume | volume_7d | volume_30d | open_interest | expiration_asc | created",
        },
    },
    {
        "name": "list_markets",
        "description": "List open prediction markets without a topic search, useful for trending, newest, most liquid, or closing soon requests.",
        "parameters": {
            "sort": "optional: volume | volume_1d | volume_7d | volume_30d | open_interest | expiration_asc | created",
        },
    },
    {
        "name": "crypto_updown",
        "description": "List crypto up/down markets. Use when the user asks specifically for short-horizon crypto up/down markets.",
        "parameters": {
            "asset": "optional: btc | eth | sol | xrp | hype | doge | bnb",
            "timeframe": "optional: 5m | 15m | 1h | 4h | daily",
        },
    },
)


def _coerce_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _clean_url(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith(("http://", "https://")):
        return text
    return ""


def _polymarket_url(*, slug: str, event_slug: str, condition_id: str) -> str:
    return polymarket_market_url(slug=slug, event_slug=event_slug, condition_id=condition_id)


def _market_url(market: dict[str, Any], *, slug: str, event_slug: str, condition_id: str) -> str:
    raw_url = (
        _clean_url(market.get("url"))
        or _clean_url(market.get("market_url"))
        or _clean_url(market.get("link"))
    )
    if raw_url:
        return repair_polymarket_url(raw_url)

    return _polymarket_url(slug=slug, event_slug=event_slug, condition_id=condition_id)


def _quality_score(volume_24h: float, liquidity: float) -> float:
    if volume_24h < VOLUME_SWEET_LO:
        vol = max(0.0, (volume_24h - VOLUME_RED_FLAG) / (VOLUME_SWEET_LO - VOLUME_RED_FLAG)) * 0.8
    elif volume_24h <= VOLUME_SWEET_HI:
        vol = 1.0
    else:
        vol = 0.85
    liq = min(1.0, max(0.0, (liquidity - LIQUIDITY_MIN) / (LIQUIDITY_FULL - LIQUIDITY_MIN)))
    return round(0.60 * vol + 0.40 * liq, 3)


def _market_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        raw = payload.get("markets") or payload.get("data") or payload.get("results") or []
    elif isinstance(payload, list):
        raw = payload
    else:
        raw = []
    return [item for item in raw if isinstance(item, dict)]


def _normalize_market(market: dict[str, Any]) -> dict[str, Any] | None:
    title = str(market.get("title") or market.get("question") or "").strip()
    if not title:
        return None

    outcomes_raw = market.get("outcomes") or []
    outcomes: list[str] = []
    prices: list[float] = []
    if isinstance(outcomes_raw, list):
        for outcome in outcomes_raw:
            if isinstance(outcome, dict):
                label = str(outcome.get("label") or outcome.get("name") or "").strip()
                if label:
                    outcomes.append(label)
                    prices.append(_coerce_float(outcome.get("price")))
            elif str(outcome or "").strip():
                outcomes.append(str(outcome).strip())

    metrics = market.get("rolling_metrics") if isinstance(market.get("rolling_metrics"), dict) else {}
    volume24hr = _coerce_float(metrics.get("volume_1d") or market.get("volume_1d"))
    volume1wk = _coerce_float(metrics.get("volume_7d") or market.get("volume_7d"))
    volume1mo = _coerce_float(metrics.get("volume_30d") or market.get("volume_30d"))
    total_volume = _coerce_float(market.get("total_volume_usd") or market.get("volume"))
    # What the provider actually reported for the last day, before any fallback.
    # ``volume24hr`` below borrows lifetime volume when this is zero so that
    # ranking and _quality_score still order thin markets sensibly — but that
    # borrowing must not escape into the field named volume_1d. A market with no
    # 24h flow and $52M lifetime volume is precisely the dead market the trading
    # doctrine tells the agent to demote, and publishing vol_1d=52000000 for it
    # inverted the rule the doctrine turns on.
    volume_1d_reported = volume24hr
    if not volume24hr:
        volume24hr = total_volume

    liquidity = _coerce_float(market.get("liquidity_usd") or market.get("liquidity"))
    condition_id = str(market.get("condition_id") or market.get("conditionId") or "").strip()
    slug = str(market.get("market_slug") or market.get("slug") or "").strip()
    event_slug = str(market.get("event_slug") or market.get("eventSlug") or "").strip()
    url = _market_url(market, slug=slug, event_slug=event_slug, condition_id=condition_id)
    event_title = str(market.get("event_title") or "").strip()
    raw_tags = [str(tag).strip() for tag in (market.get("tags") or []) if str(tag or "").strip()]
    tags = " ".join(raw_tags)

    trades_1d = _coerce_float(
        metrics.get("trades_1d") or market.get("trades_1d") or market.get("trade_count_1d")
    )

    status_raw = str(market.get("status") or "").strip().lower()
    if status_raw:
        status = status_raw
    elif str(market.get("closed") or "").lower() in {"true", "1"}:
        status = "closed"
    else:
        status = "open"

    image = str(
        market.get("image_url")
        or market.get("icon_url")
        or market.get("image")
        or market.get("icon")
        or ""
    ).strip()

    quality_flags: list[str] = []
    if liquidity < 5_000:
        quality_flags.append("low_liquidity")
    if volume_1d_reported <= 0:
        quality_flags.append("no_recent_volume")
    if total_volume >= 1_000_000 and (
        liquidity < 5_000 or volume_1d_reported <= 0
    ):
        quality_flags.append("suspicious_lifetime_volume")

    return {
        "question": title,
        "image": image,
        "id": str(market.get("market_id") or market.get("id") or ""),
        "slug": slug,
        "url": url,
        "eventSlug": event_slug,
        "conditionId": condition_id,
        "status": status,
        "description": str(market.get("description") or ""),
        "eventText": " ".join(part for part in (event_title, event_slug, tags) if part),
        "outcomes": outcomes,
        "outcomePrices": prices,
        "volume": total_volume,
        "volume24hr": volume24hr,
        "volume1wk": volume1wk,
        "volume1mo": volume1mo,
        "openInterest": _coerce_float(market.get("open_interest_usd") or market.get("open_interest")),
        "oneDayPriceChange": _coerce_float(metrics.get("oi_change_1d")),
        "liquidity": liquidity,
        "startDate": str(market.get("start_time") or ""),
        "endDate": str(market.get("end_time") or market.get("close_time") or ""),
        "createdAt": str(market.get("created_time") or ""),
        "bestBid": None,
        "bestAsk": None,
        "spread": None,
        "closed": str(market.get("status") or "").lower() == "closed",
        "active": str(market.get("status") or "").lower() != "closed",
        "archived": False,
        "quality": _quality_score(volume24hr, liquidity),
        "qualityFlags": quality_flags,
        "source": str(market.get("venue") or market.get("source") or "polymarket"),
        "tagsList": raw_tags,
        "trades1d": trades_1d,
        "rollingMetrics": {
            "volume_1d": volume_1d_reported,
            "volume_7d": volume1wk,
            "volume_30d": volume1mo,
            "trades_1d": trades_1d,
            "oi_change_1d": _coerce_float(metrics.get("oi_change_1d")),
        },
    }


def _parse_iso_datetime(value: str) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = f"{raw[:-1]}+00:00"
        return datetime.fromisoformat(raw).astimezone(timezone.utc)
    except ValueError:
        return None


def is_tradeable_open_market(market: dict[str, Any]) -> bool:
    """Return False when Predexon still labels a market open but it is no longer tradeable."""
    status = str(market.get("status") or "").lower()
    if status in {"closed", "resolved", "resolved_win", "resolved_loss"}:
        return False
    if market.get("closed") or market.get("archived") or market.get("active") is False:
        return False
    end = _parse_iso_datetime(str(market.get("endDate") or ""))
    if end is not None and end < datetime.now(timezone.utc):
        return False
    return True


def filter_tradeable_open_markets(markets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [market for market in markets if is_tradeable_open_market(market)]


def _passes_gates(
    market: dict[str, Any],
    min_volume_24h: float,
    min_liquidity: float,
    max_spread: float,
) -> bool:
    if not is_tradeable_open_market(market):
        return False
    if float(market.get("volume24hr") or 0) < min_volume_24h:
        return False
    if float(market.get("liquidity") or 0) < min_liquidity:
        return False
    spread = market.get("spread")
    if spread is not None and float(spread) > max_spread:
        return False
    return True


def _predexon_sort(sort_mode: str) -> str:
    mode = str(sort_mode or "").strip().upper()
    mapping = {
        "TRENDING": "volume_1d",
        "VOLUME_1W": "volume_7d",
        "VOLUME_1MO": "volume_30d",
        "OPEN_INTEREST": "open_interest",
        "CLOSING_SOON": "expiration_asc",
        "NEWEST": "created",
        "PRICE_MOVEMENT": "oi_change_1d",
    }
    return mapping.get(mode, "volume")


def _bounded_search_limit(limit: int) -> int:
    configured = os.getenv("PREDEXON_SEARCH_LIMIT", "").strip()
    if configured:
        try:
            return max(1, min(limit, int(configured)))
        except ValueError:
            logger.warning("invalid PREDEXON_SEARCH_LIMIT=%r; using default", configured)
    return max(1, min(limit, _DEFAULT_SEARCH_LIMIT))


def market_tool_registry_for_planner() -> list[dict[str, Any]]:
    return [dict(tool) for tool in MARKET_TOOL_REGISTRY]


def market_tool_names() -> set[str]:
    return {str(tool["name"]) for tool in MARKET_TOOL_REGISTRY}


def _safe_sort(value: Any, default: str = "volume_1d") -> str:
    # ``relevance`` is deliberately absent: it turns ``search`` into a 4-5s
    # tokenized query that every market-search deadline cuts to nothing.
    allowed = {
        "volume",
        "volume_1d",
        "volume_7d",
        "volume_30d",
        "open_interest",
        "expiration",
        "expiration_asc",
        "created",
        "created_asc",
    }
    text = str(value or default).strip()
    return text if text in allowed else default


def _as_id_list(value: Any, *, max_items: int = 50) -> list[str]:
    """Normalize a single id or list of ids for Predexon filter params."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        raw_items = [value]
    out: list[str] = []
    for item in raw_items:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
        if len(out) >= max_items:
            break
    return out


def _markets_keyset_params(
    arguments: dict[str, Any],
    *,
    limit: int,
    pagination_key: str | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "status": str(arguments.get("status") or "open"),
        "sort": _safe_sort(arguments.get("sort"), default="volume_1d"),
        "limit": max(1, min(int(limit), 200)),
    }
    if pagination_key:
        params["pagination_key"] = pagination_key
    tags = arguments.get("tags")
    if tags:
        params["tags"] = [str(t).strip() for t in tags if str(t or "").strip()]
    search = arguments.get("search")
    if search:
        params["search"] = str(search).strip()[:100]
    condition_ids = _as_id_list(arguments.get("condition_id"))
    if condition_ids:
        params["condition_id"] = condition_ids
    market_slugs = _as_id_list(arguments.get("market_slug"))
    if market_slugs:
        params["market_slug"] = market_slugs
    if arguments.get("min_volume_1d") is not None:
        params["min_volume_1d"] = max(0, float(arguments["min_volume_1d"]))
    if arguments.get("min_trades_1d") is not None:
        params["min_trades_1d"] = max(0, int(arguments["min_trades_1d"]))
    if arguments.get("min_trades_30d") is not None:
        params["min_trades_30d"] = max(0, int(arguments["min_trades_30d"]))
    if arguments.get("min_price") is not None:
        params["min_price"] = float(arguments["min_price"])
    if arguments.get("max_price") is not None:
        params["max_price"] = float(arguments["max_price"])
    return params


async def _predexon_markets_keyset_page(**arguments: Any) -> dict[str, Any]:
    limit = max(1, int(arguments.get("limit") or 20))
    pagination_key = str(arguments.get("pagination_key") or "").strip() or None
    params = _markets_keyset_params(arguments, limit=limit, pagination_key=pagination_key)
    payload = await _predexon_rest_get("/v2/polymarket/markets/keyset", params=params)
    return payload if isinstance(payload, dict) else {}


async def _list_predexon_markets(**arguments: Any) -> list[dict[str, Any]]:
    total_limit = max(1, int(arguments.get("limit") or 20))
    base_args = dict(arguments)
    base_args.pop("pagination_key", None)

    markets: list[dict[str, Any]] = []
    pagination_key = str(arguments.get("pagination_key") or "").strip()
    page_num = 0
    while len(markets) < total_limit:
        page_num += 1
        page_args = dict(base_args)
        page_args["limit"] = min(100, total_limit - len(markets))
        if pagination_key:
            page_args["pagination_key"] = pagination_key

        set_predexon_context(page=page_num)
        payload = await _predexon_markets_keyset_page(**page_args)
        page_markets = _market_items(payload)
        markets.extend(page_markets)

        pagination = payload.get("pagination") if isinstance(payload, dict) else None
        if not isinstance(pagination, dict) or not pagination.get("has_more"):
            break
        next_key = str(pagination.get("pagination_key") or "").strip()
        if not next_key or not page_markets:
            break
        pagination_key = next_key

    return markets[:total_limit]


async def _crypto_updown_markets(
    *,
    asset: str = "",
    timeframe: str = "",
    limit: int = 8,
    min_volume_24h: float = 0,
    min_liquidity: float = 0,
    max_spread: float = SPREAD_MAX,
) -> list[dict[str, Any]]:
    args: dict[str, Any] = {
        "status": "open",
        "limit": max(1, min(_bounded_search_limit(limit), 200)),
        "sort": "desc",
    }
    asset = str(asset or "").strip().lower()
    if asset in {"btc", "eth", "sol", "xrp", "hype", "doge", "bnb"}:
        args["asset"] = asset
    timeframe = str(timeframe or "").strip().lower()
    if timeframe in {"5m", "15m", "1h", "4h", "daily"}:
        args["timeframe"] = timeframe

    raw = await _predexon_rest_get("/v2/polymarket/crypto-updown", params=args)
    markets = [_normalize_market(item) for item in _market_items(raw)]
    return [
        market for market in markets
        if market is not None and _passes_gates(market, min_volume_24h, min_liquidity, max_spread)
    ][:limit]


async def execute_market_tool(
    tool: str,
    args: dict[str, Any] | None = None,
    *,
    limit: int = 8,
    min_volume_24h: float = 0,
    min_liquidity: float = 0,
    max_spread: float = SPREAD_MAX,
) -> list[dict[str, Any]]:
    """Execute one planner-selected market tool and return normalized markets."""
    args = args if isinstance(args, dict) else {}
    tool_name = str(tool or "").strip()

    if tool_name == "search_markets":
        query = str(args.get("query") or args.get("search") or "").strip()
        if not query:
            return []
        return await search_public_markets(
            query,
            limit=limit,
            min_volume_24h=min_volume_24h,
            min_liquidity=min_liquidity,
            max_spread=max_spread,
        )

    if tool_name == "list_markets":
        return await list_discovery_markets(
            limit=limit,
            sort_mode=str(args.get("sort") or "TRENDING"),
            min_volume_24h=min_volume_24h,
            min_liquidity=min_liquidity,
            max_spread=max_spread,
        )

    if tool_name == "crypto_updown":
        return await _crypto_updown_markets(
            asset=str(args.get("asset") or ""),
            timeframe=str(args.get("timeframe") or ""),
            limit=limit,
            min_volume_24h=min_volume_24h,
            min_liquidity=min_liquidity,
            max_spread=max_spread,
        )

    raise PredexonAPIError(f"Unsupported market tool: {tool_name}", failure_class="invalid_input")


async def search_public_markets(
    query: str,
    *,
    limit: int = 100,
    min_volume_24h: float = 0,
    min_liquidity: float = 0,
    max_spread: float = SPREAD_MAX,
) -> list[dict[str, Any]]:
    """Search Predexon's Polymarket market list, ordered by 24-hour volume."""
    q = str(query or "").strip()
    if len(q) < 3:
        return []

    logger.info("predexon market search q=%r limit=%d", q, limit)
    raw = await _list_predexon_markets(
        status="open",
        search=q[:100],
        limit=_bounded_search_limit(limit),
        sort="volume_1d",
        min_volume_1d=max(0, min_volume_24h),
    )
    markets = [_normalize_market(item) for item in raw]
    return [
        market for market in markets
        if market is not None and _passes_gates(market, min_volume_24h, min_liquidity, max_spread)
    ][:limit]


async def list_discovery_markets(
    *,
    limit: int = 200,
    sort_mode: str = "TRENDING",
    min_volume_24h: float = 0,
    min_liquidity: float = 0,
    max_spread: float = SPREAD_MAX,
) -> list[dict[str, Any]]:
    """Fetch broad Predexon market candidates for discovery flows."""
    raw = await _list_predexon_markets(
        status="open",
        limit=_bounded_search_limit(limit),
        sort=_predexon_sort(sort_mode),
        min_volume_1d=max(0, min_volume_24h),
    )
    markets = [_normalize_market(item) for item in raw]
    return [
        market for market in markets
        if market is not None and _passes_gates(market, min_volume_24h, min_liquidity, max_spread)
    ][:limit]


async def list_polymarket_markets(
    *,
    tags: list[str] | None = None,
    search: str | None = None,
    status: str = "open",
    sort: str = "volume_1d",
    limit: int = 48,
    min_volume_1d: float | None = None,
    min_trades_1d: int | None = None,
    min_trades_30d: int | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
) -> list[dict[str, Any]]:
    """Fetch open Polymarket markets via Predexon REST keyset pagination."""
    args: dict[str, Any] = {
        "status": status,
        "sort": _safe_sort(sort, default="volume_1d"),
        "limit": max(1, min(limit, 200)),
    }
    if tags:
        args["tags"] = [str(t).strip() for t in tags if str(t or "").strip()]
    if search:
        args["search"] = str(search).strip()[:100]
    if min_volume_1d is not None:
        args["min_volume_1d"] = max(0, float(min_volume_1d))
    if min_trades_1d is not None:
        args["min_trades_1d"] = max(0, int(min_trades_1d))
    if min_trades_30d is not None:
        args["min_trades_30d"] = max(0, int(min_trades_30d))
    if min_price is not None:
        args["min_price"] = float(min_price)
    if max_price is not None:
        args["max_price"] = float(max_price)
    return await _list_predexon_markets(**args)


async def fetch_trending_polymarket_markets(
    *,
    limit: int = 48,
    tags: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch actively traded open markets for generic trending/hottest prompts."""
    raw = await list_polymarket_markets(
        tags=tags,
        sort="volume_1d",
        min_trades_1d=20,
        min_price=0.03,
        max_price=0.97,
        status="open",
        limit=limit,
    )
    return normalize_raw_markets(raw)


async def fetch_normalized_polymarket(
    *,
    tags: list[str] | None = None,
    search: str | None = None,
    sort: str = "volume_1d",
    limit: int = 48,
    min_trades_1d: int = 1,
) -> list[dict[str, Any]]:
    raw = await list_polymarket_markets(
        tags=tags,
        search=search,
        status="open",
        sort=sort,
        limit=limit,
        min_trades_1d=min_trades_1d,
    )
    markets = [_normalize_market(item) for item in raw]
    return filter_tradeable_open_markets([m for m in markets if m is not None])


def _search_group_items(payload: Any, group: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    raw = payload.get(group)
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        nested = raw.get("items") or raw.get("results") or raw.get("data") or []
        if isinstance(nested, list):
            return [item for item in nested if isinstance(item, dict)]
    return []


async def polymarket_unified_search(
    query: str,
    *,
    types: str = "tags,markets",
    limit: int = 10,
    cache_ttl_s: float = 0.0,
) -> dict[str, Any]:
    """Unified Polymarket search — markets, events, and tags grouped by type.

    ``cache_ttl_s`` > 0 answers a repeat from the shared response cache and
    joins an identical in-flight request (discovery only — never prices).
    """
    q = str(query or "").strip()
    if len(q) < 1:
        return {}
    payload = await _cached_predexon_rest_get(
        "/v2/polymarket/search",
        params={
            "q": q[:100],
            "types": types,
            "limit": max(1, min(int(limit), 50)),
        },
        ttl_s=cache_ttl_s,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_event_bundles(
    *,
    query: str = "",
    event_slug: str = "",
    tag: str = "",
    limit: int = 5,
    markets_per_event: int = 15,
    min_volume: float | None = None,
    min_open_interest: float | None = None,
) -> dict[str, Any]:
    """Fetch compact open event ladders with their active child markets."""
    q = str(query or "").strip()
    slug = str(event_slug or "").strip()
    tag_slug = str(tag or "").strip()
    if not any((q, slug, tag_slug)):
        raise PredexonAPIError("query, event_slug, or tag is required", failure_class="invalid_input")
    if q and len(q) < 3:
        raise PredexonAPIError("query must be at least 3 characters", failure_class="invalid_input")

    params: dict[str, Any] = {
        "status": "open",
        "sort": "volume_1d",
        "limit": max(1, min(int(limit), 20)),
        "include_markets": "true",
        "markets_per_event": max(1, min(int(markets_per_event), 50)),
    }
    if q:
        params["search"] = q[:100]
    if slug:
        params["slug"] = [slug]
    if tag_slug:
        params["tag"] = [tag_slug]
    if min_volume is not None:
        params["min_volume"] = max(0.0, float(min_volume))
    if min_open_interest is not None:
        params["min_open_interest"] = max(0.0, float(min_open_interest))
    payload = await _predexon_rest_get("/v2/polymarket/events/keyset", params=params)
    return payload if isinstance(payload, dict) else {}


async def polymarket_tag_subtags(
    slug: str,
    *,
    status: str = "open",
    limit: int = 30,
) -> dict[str, Any]:
    """Ranked child subtags for a Polymarket tag slug."""
    tag_slug = str(slug or "").strip().strip("/")
    if not tag_slug:
        return {}
    payload = await _predexon_rest_get(
        f"/v2/polymarket/tag/{tag_slug}/subtags",
        params={
            "status": status,
            "limit": max(1, min(int(limit), 100)),
        },
    )
    return payload if isinstance(payload, dict) else {}


async def polymarket_markets_keyset(
    *,
    tags: list[str] | None = None,
    search: str | None = None,
    condition_id: str | list[str] | None = None,
    market_slug: str | list[str] | None = None,
    status: str = "open",
    sort: str = "volume_1d",
    limit: int = 48,
    min_volume_1d: float | None = None,
    min_trades_1d: int | None = None,
    min_trades_30d: int | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
    pagination_key: str | None = None,
    cache_ttl_s: float = 0.0,
) -> list[dict[str, Any]]:
    """Fetch Polymarket markets from Predexon's REST keyset endpoint.

    ``cache_ttl_s`` > 0 opts a discovery read into the shared response cache;
    the default reads fresh, which every price and settlement caller needs.
    """
    arguments: dict[str, Any] = {
        "status": status,
        "sort": sort,
        "limit": limit,
    }
    if tags:
        arguments["tags"] = tags
    if search:
        arguments["search"] = search
    if condition_id is not None:
        arguments["condition_id"] = condition_id
    if market_slug is not None:
        arguments["market_slug"] = market_slug
    if min_volume_1d is not None:
        arguments["min_volume_1d"] = min_volume_1d
    if min_trades_1d is not None:
        arguments["min_trades_1d"] = min_trades_1d
    if min_trades_30d is not None:
        arguments["min_trades_30d"] = min_trades_30d
    if min_price is not None:
        arguments["min_price"] = min_price
    if max_price is not None:
        arguments["max_price"] = max_price
    if pagination_key:
        arguments["pagination_key"] = pagination_key

    params = _markets_keyset_params(
        arguments,
        limit=max(1, min(int(limit), 200)),
        pagination_key=pagination_key,
    )
    payload = await _cached_predexon_rest_get(
        "/v2/polymarket/markets/keyset", params=params, ttl_s=cache_ttl_s
    )
    return _market_items(payload)[: int(params["limit"])]


async def fetch_normalized_polymarket_keyset(
    *,
    tags: list[str] | None = None,
    search: str | None = None,
    sort: str = "volume_1d",
    limit: int = 48,
    min_trades_1d: int = 1,
    cache_ttl_s: float = 0.0,
) -> list[dict[str, Any]]:
    raw = await polymarket_markets_keyset(
        tags=tags,
        search=search,
        status="open",
        sort=sort,
        limit=limit,
        min_trades_1d=min_trades_1d,
        cache_ttl_s=cache_ttl_s,
    )
    return filter_tradeable_open_markets(normalize_raw_markets(raw))


def pick_tag_from_unified_search(payload: dict[str, Any], query: str) -> tuple[str | None, str | None]:
    """Return (slug, label) for the best-matching tag in a unified search payload."""
    tags = _search_group_items(payload, "tags")
    if not tags:
        return None, None

    q_norm = re.sub(r"[^a-z0-9]+", " ", (query or "").lower()).strip()
    q_slug = q_norm.replace(" ", "-")
    best_slug: str | None = None
    best_label: str | None = None
    best_score = -1

    for tag in tags:
        slug = str(tag.get("slug") or tag.get("id") or "").strip()
        label = str(tag.get("label") or tag.get("name") or tag.get("title") or slug).strip()
        if not slug:
            continue
        label_norm = label.lower()
        slug_norm = slug.lower().replace("-", " ")
        score = 0
        if label_norm == q_norm or slug_norm == q_norm:
            score = 100
        elif q_slug == slug.lower():
            score = 95
        elif q_norm in label_norm or label_norm in q_norm:
            score = 80
        elif q_norm and all(part in label_norm for part in q_norm.split()):
            score = 70
        else:
            score = max(0, 50 - tags.index(tag))
        if score > best_score:
            best_score = score
            best_slug = slug
            best_label = label or slug.replace("-", " ").title()

    return best_slug, best_label


def markets_from_unified_search(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract raw market dicts from a unified search payload."""
    return _search_group_items(payload, "markets")


def subtags_from_api_payload(payload: dict[str, Any], *, parent_slug: str = "") -> list[dict[str, Any]]:
    """Parse subtag records from GET /v2/polymarket/tag/{slug}/subtags."""
    if not isinstance(payload, dict):
        return []
    raw = payload.get("subtags") or payload.get("tags") or payload.get("data") or []
    if not isinstance(raw, list):
        return []
    parent_lower = parent_slug.lower()
    items: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or item.get("tag") or item.get("id") or "").strip()
        if not slug or slug.lower() == parent_lower:
            continue
        items.append(item)
    return items


def normalize_raw_markets(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    markets = [_normalize_market(item) for item in raw]
    return [market for market in markets if market is not None]


def _plausible_condition_id(value: Any) -> bool:
    """True when value looks like a real 0x condition id (not a UI placeholder)."""
    cid = str(value or "").strip().lower()
    if not cid.startswith("0x"):
        return False
    if "…" in cid or "..." in cid:
        return False
    hexpart = cid[2:]
    return len(hexpart) >= 40 and all(c in "0123456789abcdef" for c in hexpart)


def _market_search_label(item: dict[str, Any]) -> str:
    return str(
        item.get("market_slug")
        or item.get("slug")
        or item.get("question")
        or item.get("title")
        or ""
    ).lower()


def _is_open_market_item(item: dict[str, Any]) -> bool:
    status = str(item.get("status") or "").strip().lower()
    if status == "open":
        return True
    if status == "closed":
        return False
    if item.get("closed") is True:
        return False
    if item.get("active") is True:
        return True
    return status != "closed"


async def fetch_market_by_condition_id(
    condition_id: str,
    *,
    slug: str = "",
    title: str = "",
) -> dict[str, Any] | None:
    """Resolve a normalized market card by condition ID (slug/title search fallback)."""
    cid = str(condition_id or "").strip().lower()
    if cid and not _plausible_condition_id(cid):
        cid = ""

    queries: list[str] = []
    for candidate in (slug, title):
        q = str(candidate or "").strip()
        if q and q not in queries:
            queries.append(q[:100])
    if title:
        short = " ".join(title.split()[:6]).strip()
        if short and short not in queries:
            queries.append(short[:100])

    if not cid and not queries:
        return None

    def _pick_by_condition(raw_items: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not cid:
            return None
        for item in raw_items:
            item_cid = str(item.get("condition_id") or item.get("conditionId") or "").strip().lower()
            if item_cid == cid:
                normalized = normalize_raw_markets([item])
                if normalized:
                    return normalized[0]
        return None

    def _pick_first(raw_items: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not raw_items:
            return None
        normalized = normalize_raw_markets(raw_items[:1])
        return normalized[0] if normalized else None

    def _pick_by_query(
        raw_items: list[dict[str, Any]],
        *,
        query: str,
    ) -> dict[str, Any] | None:
        q_norm = query.lower().replace("-", " ").strip()
        if not q_norm:
            return None
        candidates = [item for item in raw_items if isinstance(item, dict)]
        if not candidates:
            return None

        def _score(item: dict[str, Any]) -> tuple[int, int]:
            label = _market_search_label(item)
            open_bonus = 1 if _is_open_market_item(item) else 0
            if label == q_norm or label.replace("-", " ") == q_norm:
                return (3 + open_bonus, open_bonus)
            if q_norm in label or q_norm.replace(" ", "-") in label:
                return (2 + open_bonus, open_bonus)
            if all(part in label for part in q_norm.split() if part):
                return (1 + open_bonus, open_bonus)
            return (0, open_bonus)

        ranked = sorted(candidates, key=_score, reverse=True)
        best = ranked[0]
        if _score(best)[0] <= 0:
            return None
        normalized = normalize_raw_markets([best])
        return normalized[0] if normalized else None

    # Direct Predexon filter — title search cannot resolve a bare 0x condition id.
    if cid:
        for status in ("open", "closed"):
            try:
                items = await polymarket_markets_keyset(
                    condition_id=cid,
                    status=status,
                    limit=5,
                )
                match = _pick_by_condition(items) or _pick_first(items)
                if match:
                    return match
            except Exception:
                continue

    slug_value = str(slug or "").strip()
    if slug_value:
        for status in ("open", "closed"):
            try:
                items = await polymarket_markets_keyset(
                    market_slug=slug_value,
                    status=status,
                    limit=5,
                )
                match = _pick_by_condition(items) or _pick_first(items)
                if match:
                    return match
            except Exception:
                continue

    for query in queries:
        # Prefer keyset/list for slug/title resolution (deterministic open-first ranking).
        for status in ("open", "closed"):
            for fetch in (
                lambda q=query, s=status: polymarket_markets_keyset(search=q, status=s, limit=100),
                lambda q=query, s=status: list_polymarket_markets(search=q, status=s, limit=100),
            ):
                try:
                    items = await fetch()
                    match = _pick_by_condition(items) or _pick_by_query(items, query=query)
                    if match:
                        return match
                except Exception:
                    continue

        try:
            search_payload = await polymarket_unified_search(query, types="markets", limit=25)
            items = markets_from_unified_search(search_payload)
            match = _pick_by_condition(items) or _pick_by_query(items, query=query)
            if match:
                return match
        except Exception:
            pass

    return None


async def enrich_market_from_charts(market: dict[str, Any], condition_id: str) -> dict[str, Any]:
    """Fill missing outcome prices (and open interest) from live chart endpoints."""
    out = dict(market)
    cid = str(condition_id or out.get("conditionId") or out.get("condition_id") or "").strip()
    if not cid:
        return out

    outcomes = out.get("outcomes") if isinstance(out.get("outcomes"), list) else []
    prices = out.get("outcomePrices") if isinstance(out.get("outcomePrices"), list) else []
    has_prices = bool(outcomes) and any(_coerce_float(p) > 0 for p in prices)

    tasks: list[Any] = []
    if not has_prices:
        tasks.append(get_polymarket_candlesticks(cid, interval=1440))
    if not _coerce_float(out.get("openInterest")):
        tasks.append(get_polymarket_open_interest(cid, granularity="week"))

    if not tasks:
        return out

    results = await asyncio.gather(*tasks, return_exceptions=True)
    idx = 0
    if not has_prices:
        candlesticks_result = results[idx]
        idx += 1
        if isinstance(candlesticks_result, dict):
            candles = candlesticks_result.get("candlesticks") or []
            if candles:
                last = candles[-1]
                price_block = last.get("price") if isinstance(last.get("price"), dict) else {}
                yes_price = _coerce_float(price_block.get("close"))
                if yes_price > 0:
                    out["outcomes"] = ["Yes", "No"]
                    out["outcomePrices"] = [yes_price, max(0.0, min(1.0, 1.0 - yes_price))]

    if not _coerce_float(out.get("openInterest")) and idx < len(results):
        oi_result = results[idx]
        if isinstance(oi_result, dict):
            series = oi_result.get("open_interest_over_time") or []
            if series:
                latest_oi = _coerce_float(series[-1].get("open_interest_usd"))
                if latest_oi > 0:
                    out["openInterest"] = latest_oi

    return out


def _candle_price(candle: Any, key: str) -> float:
    if not isinstance(candle, dict):
        return 0.0
    price = candle.get("price") if isinstance(candle.get("price"), dict) else candle
    return _coerce_float(price.get(key))


async def enrich_market_snapshot_metrics(
    market: dict[str, Any],
    condition_id: str,
) -> dict[str, Any]:
    """Add compact 24-hour price and open-interest deltas to a market card."""
    out = dict(market)
    cid = str(condition_id or out.get("conditionId") or "").strip()
    if not cid:
        return out

    end_time = int(datetime.now(timezone.utc).timestamp())
    start_time = int((datetime.now(timezone.utc) - timedelta(hours=24)).timestamp())
    try:
        candle_payload = await get_polymarket_candlesticks(
            cid,
            interval=60,
            start_time=start_time,
            end_time=end_time,
        )
    except Exception:  # noqa: BLE001 - price movement is optional enrichment
        candle_payload = {}

    candles = candle_payload.get("candlesticks") if isinstance(candle_payload, dict) else []
    if isinstance(candles, list) and len(candles) >= 2:
        first = candles[0]
        last = candles[-1]
        open_price = _candle_price(first, "open") or _candle_price(first, "close")
        close_price = _candle_price(last, "close")
        if open_price > 0 and close_price >= 0:
            change = close_price - open_price
            out["priceChange1d"] = round(change, 6)
            out["priceChange1dPct"] = round(change / open_price, 6)

    rolling = out.get("rollingMetrics") if isinstance(out.get("rollingMetrics"), dict) else {}
    oi_change = _coerce_float(rolling.get("oi_change_1d"))
    if oi_change or rolling.get("oi_change_1d") is not None:
        out["openInterestChange1d"] = oi_change
    return out


async def get_polymarket_candlesticks(
    condition_id: str,
    *,
    interval: int = 1440,
    start_time: int | None = None,
    end_time: int | None = None,
) -> dict[str, Any]:
    """Fetch OHLCV candlesticks for a market (YES-normalized)."""
    cid = str(condition_id or "").strip()
    if not cid:
        return {}
    params: dict[str, Any] = {"interval": int(interval)}
    if start_time is not None:
        params["start_time"] = int(start_time)
    if end_time is not None:
        params["end_time"] = int(end_time)
    payload = await _predexon_rest_get(f"/v2/polymarket/candlesticks/{cid}", params=params)
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_open_interest(
    condition_id: str,
    *,
    granularity: str = "week",
    start_time: int | None = None,
    end_time: int | None = None,
) -> dict[str, Any]:
    """Fetch historical open interest for a market."""
    cid = str(condition_id or "").strip()
    if not cid:
        return {}
    params: dict[str, Any] = {"granularity": str(granularity or "week")}
    if start_time is not None:
        params["start_time"] = int(start_time)
    if end_time is not None:
        params["end_time"] = int(end_time)
    payload = await _predexon_rest_get(
        f"/v2/polymarket/markets/{cid}/open_interest",
        params=params,
    )
    return payload if isinstance(payload, dict) else {}


async def search_markets_by_tag(
    tag_slug: str,
    *,
    limit: int = 8,
    min_volume_24h: float = VOLUME_RED_FLAG,
    min_liquidity: float = LIQUIDITY_MIN,
    max_spread: float = SPREAD_MAX,
) -> list[dict[str, Any]]:
    """Fetch Predexon markets filtered by tag."""
    tag = str(tag_slug or "").strip()
    if not tag:
        return []

    raw = await _list_predexon_markets(
        status="open",
        tags=[tag],
        limit=max(1, limit),
        sort="volume_1d",
        min_volume_1d=max(0, min_volume_24h),
    )
    markets = [_normalize_market(item) for item in raw]
    parsed = [
        market for market in markets
        if market is not None and _passes_gates(market, min_volume_24h, min_liquidity, max_spread)
    ]
    parsed.sort(key=lambda item: -float(item.get("quality") or 0))
    return parsed[:limit]


async def get_polymarket_wallet_identities(addresses: list[str]) -> dict[str, Any]:
    """Resolve display names and profile metadata for wallet addresses."""
    clean = [str(a).strip().lower() for a in addresses if str(a or "").strip()]
    if not clean:
        return {}
    payload = await _predexon_rest_post(
        "/v2/polymarket/wallet/identities",
        json_body={"addresses": clean},
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_wallet_profile(wallet: str) -> dict[str, Any]:
    """Fetch headline PnL metrics and trading style for a wallet."""
    address = str(wallet or "").strip().lower()
    if not address:
        return {}
    payload = await _cached_predexon_rest_get(
        f"/v2/polymarket/wallet/{address}",
        ttl_s=_WALLET_CACHE_TTL_S,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_all_positions(
    wallet: str,
    *,
    pagination_key: str | None = None,
    include_closed: bool = False,
) -> dict[str, Any]:
    """Fetch positions (open and closed) for a wallet."""
    address = str(wallet or "").strip().lower()
    if not address:
        return {}
    params: dict[str, Any] = {}
    if include_closed:
        params["include_closed"] = "true"
    if pagination_key:
        params["pagination_key"] = pagination_key
    payload = await _predexon_rest_get(
        f"/v2/polymarket/wallet/positions/{address}",
        params=params or None,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_all_positions_paginated(
    wallet: str,
    *,
    max_pages: int = 10,
    include_closed: bool = True,
) -> dict[str, Any]:
    """Fetch wallet positions across pages (needed for closed-position PnL on settlements)."""
    address = str(wallet or "").strip().lower()
    if not address:
        return {}

    rows: list[Any] = []
    key: str | None = None
    pagination: dict[str, Any] = {}
    for _ in range(max(1, max_pages)):
        payload = await get_polymarket_all_positions(
            address,
            pagination_key=key,
            include_closed=include_closed,
        )
        rows.extend(payload.get("positions") or [])
        pagination = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
        if not pagination.get("has_more"):
            break
        key = str(pagination.get("pagination_key") or "").strip() or None
        if not key:
            break
    return {"positions": rows, "pagination": pagination}


async def get_polymarket_activity(
    wallet: str,
    *,
    limit: int = 50,
) -> dict[str, Any]:
    """Fetch recent wallet activity (trades, redeems, etc.)."""
    address = str(wallet or "").strip().lower()
    if not address:
        return {}
    payload = await _predexon_rest_get(
        "/v2/polymarket/activity",
        params={"wallet": address, "limit": max(1, min(int(limit), 200))},
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_similar_wallets(
    wallet: str,
    *,
    limit: int = 20,
    window: str = "all_time",
) -> dict[str, Any]:
    """Find wallets with high market overlap (not skill-based similarity)."""
    address = str(wallet or "").strip().lower()
    if not address:
        return {}
    payload = await _cached_predexon_rest_get(
        f"/v2/polymarket/wallet/{address}/similar",
        params={
            "limit": max(1, min(int(limit), 50)),
            "window": str(window or "all_time"),
        },
        ttl_s=_WALLET_CACHE_TTL_S,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_wallet_cluster(wallet: str) -> dict[str, Any]:
    """Discover connected Polymarket wallets for copy-trade risk review."""
    address = str(wallet or "").strip().lower()
    if not address:
        return {}
    payload = await _cached_predexon_rest_get(
        f"/v2/polymarket/wallet/{address}/cluster",
        params={"min_confidence": 70, "limit": 50},
        ttl_s=_WALLET_CACHE_TTL_S,
        cache_if=lambda response: isinstance(response, dict) and isinstance(
            response.get("siblings"), list
        ),
    )
    return payload if isinstance(payload, dict) else {}


_DEFAULT_STRONG_MIN_VOLUME = 10_000.0

_SMART_WALLET_FILTER_KEYS = frozenset({
    "min_realized_pnl", "max_realized_pnl", "min_total_pnl", "max_total_pnl",
    "min_volume", "max_volume", "min_trades", "max_trades",
    "min_roi", "max_roi", "min_profit_factor", "max_profit_factor",
    "min_win_rate", "max_win_rate", "min_avg_trade_usd", "max_avg_trade_usd",
    "min_wallet_age_days", "max_wallet_age_days",
    "min_avg_buy_price", "max_avg_buy_price", "min_avg_sell_price", "max_avg_sell_price",
    "min_entry_edge", "max_entry_edge",
})


def _query_params(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


def _smart_wallet_filters(**kwargs: Any) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if k in _SMART_WALLET_FILTER_KEYS and v is not None}


def _has_strong_smart_wallet_filter(params: dict[str, Any]) -> bool:
    if params.get("min_realized_pnl") is not None and float(params["min_realized_pnl"]) >= 1000:
        return True
    if params.get("min_roi") is not None and float(params["min_roi"]) >= 0.15:
        return True
    if params.get("min_trades") is not None and int(params["min_trades"]) >= 100:
        return True
    if params.get("min_volume") is not None and float(params["min_volume"]) >= 10_000:
        return True
    return False


def _apply_smart_wallet_strong_filter_defaults(params: dict[str, Any]) -> dict[str, Any]:
    """Ensure smart_money, smart_activity, and leaderboard calls include a strong filter."""
    out = dict(params)
    if not _has_strong_smart_wallet_filter(out):
        if "min_volume" not in out:
            out["min_volume"] = _DEFAULT_STRONG_MIN_VOLUME
        elif float(out["min_volume"]) < _DEFAULT_STRONG_MIN_VOLUME:
            out["min_volume"] = _DEFAULT_STRONG_MIN_VOLUME
    if not _has_strong_smart_wallet_filter(out):
        weak_only = out.get("min_win_rate") is not None or out.get("min_profit_factor") is not None
        if weak_only:
            trades = out.get("min_trades")
            if trades is None or int(trades) < 50:
                out["min_trades"] = 50
    return out


async def get_polymarket_top_holders(
    condition_id: str,
    *,
    side: str | None = None,
    min_shares: float | None = None,
    min_trades: int | None = None,
    limit: int = 25,
    pagination_key: str | None = None,
) -> dict[str, Any]:
    """Top token holders for a market, ranked by position size."""
    cid = str(condition_id or "").strip().lower()
    if not cid:
        return {}
    params = _query_params(
        side=str(side).strip().lower() if side else None,
        min_shares=min_shares,
        min_trades=min_trades,
        limit=max(1, min(int(limit), 100)),
        pagination_key=pagination_key,
    )
    payload = await _predexon_rest_get(
        f"/v2/polymarket/market/{cid}/top-holders",
        params=params or None,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_market_leaderboard(
    condition_id: str,
    *,
    sort_by: str = "realized_pnl",
    window: str = "all_time",
    limit: int = 25,
    pagination_key: str | None = None,
    **filters: Any,
) -> dict[str, Any]:
    """Best-performing traders on one specific market."""
    cid = str(condition_id or "").strip().lower()
    if not cid:
        return {}
    params = _query_params(
        sort_by=str(sort_by or "realized_pnl"),
        window=str(window or "all_time"),
        limit=max(1, min(int(limit), 100)),
        pagination_key=pagination_key,
        **_smart_wallet_filters(**filters),
    )
    payload = await _predexon_rest_get(
        f"/v2/polymarket/leaderboard/market/{cid}",
        params=params or None,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_smart_money(
    condition_id: str,
    *,
    window: str = "all_time",
    **filters: Any,
) -> dict[str, Any]:
    """Net buy/sell positioning of smart wallets on one market."""
    cid = str(condition_id or "").strip().lower()
    if not cid:
        return {}
    params = _apply_smart_wallet_strong_filter_defaults(_query_params(
        window=str(window or "all_time"),
        **_smart_wallet_filters(**filters),
    ))
    payload = await _predexon_rest_get(
        f"/v2/polymarket/market/{cid}/smart-money",
        params=params or None,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_smart_activity(
    *,
    status: str = "open",
    sort_by: str = "smart_volume",
    window: str = "all_time",
    limit: int = 25,
    pagination_key: str | None = None,
    **filters: Any,
) -> dict[str, Any]:
    """Global feed of markets where smart wallets are currently active."""
    status_value = str(status or "open").strip().lower()
    params = _apply_smart_wallet_strong_filter_defaults(_query_params(
        status=status_value if status_value in {"open", "closed"} else "open",
        sort_by=str(sort_by or "smart_volume"),
        window=str(window or "all_time"),
        limit=max(1, min(int(limit), 100)),
        pagination_key=pagination_key,
        **_smart_wallet_filters(**filters),
    ))
    payload = await _cached_predexon_rest_get(
        "/v2/polymarket/markets/smart-activity",
        params=params or None,
        ttl_s=_SMART_ACTIVITY_CACHE_TTL_S,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_cohort_stats(
    *,
    min_trades: int | None = None,
    window: str = "all_time",
) -> dict[str, Any]:
    """Aggregate stats per trading-style cohort."""
    params = _query_params(
        min_trades=min_trades,
        window=str(window or "all_time"),
    )
    payload = await _predexon_rest_get(
        "/v2/polymarket/cohorts/stats",
        params=params or None,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_leaderboard(
    *,
    sort_by: str = "total_pnl",
    window: str = "all_time",
    style: str | None = None,
    exclude_style: str | None = None,
    limit: int = 25,
    pagination_key: str | None = None,
    **filters: Any,
) -> dict[str, Any]:
    """Global top traders by pnl/volume/roi/win_rate, filterable by trading style."""
    params = _apply_smart_wallet_strong_filter_defaults(_query_params(
        sort_by=str(sort_by or "total_pnl"),
        window=str(window or "all_time"),
        style=str(style).strip().upper() if style else None,
        exclude_style=str(exclude_style).strip().upper() if exclude_style else None,
        limit=max(1, min(int(limit), 100)),
        pagination_key=pagination_key,
        **_smart_wallet_filters(**filters),
    ))
    payload = await _predexon_rest_get(
        "/v2/polymarket/leaderboard",
        params=params or None,
    )
    return payload if isinstance(payload, dict) else {}


async def get_polymarket_wallets_filter(
    markets: list[str] | str,
    *,
    market_logic: str = "or",
    sort_by: str = "total_pnl",
    window: str = "all_time",
    limit: int = 25,
    pagination_key: str | None = None,
    **filters: Any,
) -> dict[str, Any]:
    """Wallets that traded a set of markets, ranked by combined performance."""
    if isinstance(markets, str):
        market_list = [m.strip().lower() for m in markets.split(",") if m.strip()]
    else:
        market_list = [str(m).strip().lower() for m in markets if str(m).strip()]
    if not market_list:
        return {}
    params = _query_params(
        markets=",".join(market_list[:10]),
        market_logic=str(market_logic or "or").lower(),
        sort_by=str(sort_by or "total_pnl"),
        window=str(window or "all_time"),
        limit=max(1, min(int(limit), 100)),
        pagination_key=pagination_key,
        **_smart_wallet_filters(**filters),
    )
    payload = await _predexon_rest_get(
        "/v2/polymarket/wallets/filter",
        params=params or None,
    )
    return payload if isinstance(payload, dict) else {}
