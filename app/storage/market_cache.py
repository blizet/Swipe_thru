"""Stored on-demand market panel data and shared worker leases.

Panel routes read market_data_cache; the demand worker fills missing rows.
Leases also coordinate the stop watcher and reconcile sweep.
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from core import http_pool

logger = logging.getLogger(__name__)

#: How long every viewer shares one fetch.
MARKET_CACHE_TTL = timedelta(hours=6)
_TABLE = "market_data_cache"
#: PostgREST caps a response at ``max-rows`` (1000 on Supabase); list in pages.
_PAGE = 1000
_WRITE_CHUNK = 200

Payload = dict[str, Any]


@dataclass(frozen=True)
class CachedPayload:
    payload: Payload
    fetched_at: datetime
    expires_at: datetime


class MarketCacheStore(Protocol):
    def get(self, key: str) -> CachedPayload | None: ...

    def put(self, key: str, entry: CachedPayload) -> None: ...

    def put_many(self, entries: dict[str, CachedPayload]) -> None: ...

    def list_expiries(self) -> dict[str, datetime]: ...

    def prune(self, expired_before: datetime) -> None: ...

    def claim_lease(self, name: str, holder: str, ttl: timedelta) -> bool: ...


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat()


def _parse_ts(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _row(key: str, entry: CachedPayload) -> dict[str, Any]:
    return {
        "cache_key": key,
        "payload": entry.payload,
        "fetched_at": _iso(entry.fetched_at),
        "expires_at": _iso(entry.expires_at),
    }


class SupabaseMarketCacheStore:
    def __init__(self, url: str, service_key: str) -> None:
        base = url.rstrip("/")
        self._endpoint = f"{base}/rest/v1/{_TABLE}"
        self._lease_rpc = f"{base}/rest/v1/rpc/claim_market_data_lease"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }

    def get(self, key: str) -> CachedPayload | None:
        resp = http_pool.get(
            self._endpoint,
            headers=self._headers,
            params={
                "cache_key": f"eq.{key}",
                "select": "payload,fetched_at,expires_at",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        row = rows[0] if isinstance(rows, list) and rows else None
        if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
            return None
        fetched = _parse_ts(row.get("fetched_at"))
        expires = _parse_ts(row.get("expires_at"))
        if fetched is None or expires is None:
            return None
        return CachedPayload(row["payload"], fetched, expires)

    def put(self, key: str, entry: CachedPayload) -> None:
        self.put_many({key: entry})

    def put_many(self, entries: dict[str, CachedPayload]) -> None:
        rows = [_row(key, entry) for key, entry in entries.items()]
        for start in range(0, len(rows), _WRITE_CHUNK):
            # Upsert: without on_conflict the second refresh of a key is a 409
            # and the row would never move past its first fetch.
            resp = http_pool.post(
                self._endpoint,
                headers={
                    **self._headers,
                    "Prefer": "resolution=merge-duplicates,return=minimal",
                },
                params={"on_conflict": "cache_key"},
                json=rows[start : start + _WRITE_CHUNK],
                timeout=15.0,
            )
            resp.raise_for_status()

    def list_expiries(self) -> dict[str, datetime]:
        expiries: dict[str, datetime] = {}
        offset = 0
        while True:
            resp = http_pool.get(
                self._endpoint,
                headers=self._headers,
                params={
                    "select": "cache_key,expires_at",
                    "order": "cache_key.asc",
                    "limit": str(_PAGE),
                    "offset": str(offset),
                },
                timeout=15.0,
            )
            resp.raise_for_status()
            rows = resp.json()
            rows = rows if isinstance(rows, list) else []
            for row in rows:
                expires = _parse_ts(row.get("expires_at")) if isinstance(row, dict) else None
                if expires is not None:
                    expiries[str(row.get("cache_key"))] = expires
            if len(rows) < _PAGE:
                return expiries
            offset += _PAGE

    def prune(self, expired_before: datetime) -> None:
        resp = http_pool.delete(
            self._endpoint,
            headers={**self._headers, "Prefer": "return=minimal"},
            params={"expires_at": f"lt.{_iso(expired_before)}"},
            timeout=10.0,
        )
        resp.raise_for_status()

    def claim_lease(self, name: str, holder: str, ttl: timedelta) -> bool:
        resp = http_pool.post(
            self._lease_rpc,
            headers=self._headers,
            json={
                "p_lease_name": name,
                "p_holder": holder,
                "p_ttl_seconds": int(ttl.total_seconds()),
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json() is True


class MemoryMarketCacheStore:
    """Local-dev stand-in for the table: one process, gone on restart."""

    def __init__(self) -> None:
        self._rows: dict[str, CachedPayload] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> CachedPayload | None:
        with self._lock:
            return self._rows.get(key)

    def put(self, key: str, entry: CachedPayload) -> None:
        with self._lock:
            self._rows[key] = entry

    def put_many(self, entries: dict[str, CachedPayload]) -> None:
        with self._lock:
            self._rows.update(entries)

    def list_expiries(self) -> dict[str, datetime]:
        with self._lock:
            return {key: entry.expires_at for key, entry in self._rows.items()}

    def prune(self, expired_before: datetime) -> None:
        with self._lock:
            for key in [k for k, e in self._rows.items() if e.expires_at < expired_before]:
                del self._rows[key]

    def claim_lease(self, name: str, holder: str, ttl: timedelta) -> bool:
        return True


_store: MarketCacheStore | None = None


def get_market_cache_store() -> MarketCacheStore:
    global _store
    if _store is None:
        url = (os.getenv("SUPABASE_URL") or "").strip()
        service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
        if url and service_key:
            _store = SupabaseMarketCacheStore(url, service_key)
            logger.info("market data cache: Supabase store (%s)", url)
        else:
            _store = MemoryMarketCacheStore()
            logger.info("market data cache: in-process store")
    return _store
