"""On-demand market panel data, with bounded requests and retry backoff.

Routes read market_data_cache and enqueue misses. This worker fetches each key
once on this replica and prunes expired rows even when no panels are opened.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from clients.polymarket_prices import fetch_price_series, fetch_yes_tokens, price_client
from core import utc_clock
from vendors.predexon.explore import fetch_market_by_condition_id, fetch_open_interest_history
from storage.market_cache import MARKET_CACHE_TTL, CachedPayload, MarketCacheStore, Payload, get_market_cache_store

logger = logging.getLogger(__name__)
_NOT_FOUND_TTL = timedelta(hours=1)
_STALE_GRACE = timedelta(days=1)
_FIRST_BACKOFF = timedelta(minutes=5)
_DEMAND_CONCURRENCY = 4
_DEMAND_QUEUE_LIMIT = 500

_refresher: MarketRefresher | None = None
_tasks: list[asyncio.Task[None]] = []
def series_key(condition_id: str) -> str:
    return f"market:series:{condition_id.strip().lower()}"


def detail_key(condition_id: str) -> str:
    return f"market:detail:{condition_id.strip().lower()}"


def open_interest_key(condition_id: str) -> str:
    return f"market:oi:{condition_id.strip().lower()}"


def _full_lifetime(payload: Payload) -> timedelta | None:
    return None if payload.get("error") else MARKET_CACHE_TTL


def _detail_lifetime(payload: Payload) -> timedelta | None:
    if payload.get("market"):
        return MARKET_CACHE_TTL
    return _NOT_FOUND_TTL if payload.get("not_found") else None


async def _yes_tokens(condition_ids: list[str]) -> dict[str, str] | None:
    async with price_client() as client:
        return await fetch_yes_tokens(client, condition_ids)


async def _series(token_id: str) -> Payload:
    async with price_client() as client:
        return await fetch_price_series(client, token_id)


async def _open_interest(condition_id: str) -> Payload:
    return await fetch_open_interest_history(condition_id)


async def _snapshot(condition_id: str, slug: str, title: str) -> dict[str, Any] | None:
    return await fetch_market_by_condition_id(condition_id, slug=slug, title=title)


@dataclass
class MarketSources:
    """Upstream calls used by the demand worker."""
    yes_tokens: Callable[[list[str]], Awaitable[dict[str, str] | None]] = _yes_tokens
    series: Callable[[str], Awaitable[Payload]] = _series
    open_interest: Callable[[str], Awaitable[Payload]] = _open_interest
    snapshot: Callable[[str, str, str], Awaitable[dict[str, Any] | None]] = _snapshot


class MarketRefresher:
    def __init__(
        self,
        cache: MarketCacheStore,
        sources: MarketSources | None = None,
    ) -> None:
        self._cache = cache
        self._sources = sources or MarketSources()
        self._retry_at: dict[str, datetime] = {}
        self._backoff: dict[str, timedelta] = {}
        self._pruned_at: datetime | None = None
        self._demand: dict[str, dict[str, str]] = {}
        self._demand_running: set[str] = set()
        self._demand_ready = asyncio.Event()


    async def _prune_cache_if_due(self, now: datetime) -> None:
        if self._pruned_at is not None and now - self._pruned_at < MARKET_CACHE_TTL:
            return
        self._pruned_at = now
        await self._quietly("prune market cache", self._cache.prune, now - _STALE_GRACE)


    async def _quietly(self, what: str, call: Callable[..., Any], *args: Any) -> bool:
        try:
            await asyncio.to_thread(call, *args)
        except Exception:
            logger.warning("market refresh: %s failed", what, exc_info=True)
            return False
        return True


    async def _store_fetch(
        self,
        key: str,
        fetch: Callable[[], Awaitable[Payload]],
        lifetime: Callable[[Payload], "timedelta | None"] = _full_lifetime,
    ) -> bool:
        """Fetch and store one on-demand ``market_data_cache`` row."""
        retry_key = self._retry_key_for(key)
        try:
            payload = await fetch()
        except Exception:
            logger.warning("market refresh: fetch of %s failed", key, exc_info=True)
            self._fail(retry_key)
            return False
        keep_for = lifetime(payload) if isinstance(payload, dict) else None
        if keep_for is None:
            self._fail(retry_key)
            return False
        now = utc_clock.utc_now()
        if not await self._quietly(
            f"write {key}", self._cache.put, key, CachedPayload(payload, now, now + keep_for)
        ):
            self._fail(retry_key)
            return False
        self._succeed(retry_key)
        return True


    def _fail(self, retry_key: str) -> None:
        previous = self._backoff.get(retry_key)
        delay = _FIRST_BACKOFF if previous is None else min(previous * 2, MARKET_CACHE_TTL)
        self._backoff[retry_key] = delay
        self._retry_at[retry_key] = utc_clock.utc_now() + delay


    def _succeed(self, retry_key: str) -> None:
        self._retry_at.pop(retry_key, None)
        self._backoff.pop(retry_key, None)


    def request(self, key: str, hints: dict[str, str] | None = None) -> None:
        """Ask for one market row a route could not serve fresh. Never blocks."""
        if not key.startswith(("market:series:", "market:oi:", "market:detail:")):
            return
        if key in self._demand or key in self._demand_running:
            return
        retry = self._retry_at.get(self._retry_key_for(key))
        if retry is not None and utc_clock.utc_now() < retry:
            return
        if len(self._demand) >= _DEMAND_QUEUE_LIMIT:
            return
        self._demand[key] = dict(hints or {})
        self._demand_ready.set()


    @staticmethod
    def _retry_key_for(key: str) -> str:
        """Back off failed markets across repeated panel polls."""
        parts = key.split(":")
        kind, cid = parts[1], parts[2]
        window = parts[3] if len(parts) > 3 else "all_time"
        return f"{kind}:{cid}" if window == "all_time" else f"{kind}:{cid}:{window}"


    async def drain_demand(self) -> None:
        gate = asyncio.Semaphore(_DEMAND_CONCURRENCY)
        while self._demand:
            batch = list(self._demand.items())
            self._demand.clear()
            self._demand_running.update(key for key, _hints in batch)

            async def one(key: str, hints: dict[str, str]) -> None:
                try:
                    async with gate:
                        await self._fetch_demand(key, hints)
                finally:
                    self._demand_running.discard(key)

            await asyncio.gather(*(one(key, hints) for key, hints in batch))


    async def _fetch_demand(self, key: str, hints: dict[str, str]) -> None:
        parts = key.split(":")
        kind, cid = parts[1], parts[2]
        window = parts[3] if len(parts) > 3 else "all_time"
        await self._fetch_unlisted(key, kind, cid, window, hints)


    async def _fetch_unlisted(
        self, key: str, kind: str, cid: str, window: str, hints: dict[str, str]
    ) -> None:
        """Fill a market panel row in market_data_cache."""
        try:
            row = await asyncio.to_thread(self._cache.get, key)
        except Exception:
            row = None
        if row is not None and utc_clock.utc_now() < row.expires_at:
            return
        if kind == "series":
            try:
                tokens = await self._sources.yes_tokens([cid])
            except Exception:
                tokens = None
            if tokens is None:
                self._fail(self._retry_key_for(key))
                return
            token = tokens.get(cid, "")
            if token:
                await self._store_fetch(key, lambda: self._sources.series(token))
            else:

                async def empty() -> Payload:
                    return {"points": []}

                await self._store_fetch(key, empty)
        elif kind == "oi":
            await self._store_fetch(key, lambda: self._sources.open_interest(cid))
        elif kind == "detail":

            async def detail() -> Payload:
                market = await self._sources.snapshot(
                    cid, hints.get("slug", ""), hints.get("title", "")
                )
                if not market:
                    return {"error": "Market not found.", "not_found": True}
                return {"market": market}

            await self._store_fetch(key, detail, _detail_lifetime)


    async def serve_demand_forever(self) -> None:
        while True:
            try:
                await self._prune_cache_if_due(utc_clock.utc_now())
                try:
                    await asyncio.wait_for(
                        self._demand_ready.wait(), timeout=MARKET_CACHE_TTL.total_seconds()
                    )
                except asyncio.TimeoutError:
                    continue
                self._demand_ready.clear()
                await self.drain_demand()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("market demand fetch failed")


def get_market_refresher() -> MarketRefresher:
    global _refresher
    if _refresher is None:
        _refresher = MarketRefresher(get_market_cache_store())
    return _refresher


def market_refresh_enabled() -> bool:
    """Whether this process runs the market demand worker.

    Explicit ``MARKET_DATA_REFRESH_ENABLED=0`` stays off and ``1`` stays on.
    Otherwise on for a named environment and off when ``CONDUENCE_ENV`` is
    empty or test, so pytest never reaches Polymarket.
    """
    explicit = (os.getenv("MARKET_DATA_REFRESH_ENABLED") or "").strip().lower()
    if explicit in {"0", "false", "no", "off"}:
        return False
    if explicit in {"1", "true", "yes"}:
        return True
    env = (os.getenv("CONDUENCE_ENV") or "").strip().lower()
    return env not in {"", "test", "testing", "pytest"}


def start_market_refresh() -> None:
    if not market_refresh_enabled():
        logger.info("market data refresh disabled for this process")
        return
    if _tasks and not all(task.done() for task in _tasks):
        return
    refresher = get_market_refresher()
    _tasks[:] = [
        asyncio.create_task(refresher.serve_demand_forever()),
    ]
    logger.info("market data refresh started")


async def stop_market_refresh() -> None:
    tasks = list(_tasks)
    _tasks.clear()
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
