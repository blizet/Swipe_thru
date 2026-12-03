"""Polymarket's public read APIs: Gamma markets, the CLOB book, data-api trades.

No credential and no catalog tool, but the requests still go through the
vendor transport, so they get the same breaker, failure classes and telemetry
as the keyed vendors. A failure that can clear on its own is retried once.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from vendors import transport
from vendors.ownership import POLYMARKET_PUBLIC

#: The one request timeout on this path (Predexon's, from the ownership table).
_TIMEOUT_S = 4.0

_client: httpx.AsyncClient | None = None


def _shared_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=_TIMEOUT_S,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        )
    return _client


async def aclose_polymarket_public_client() -> None:
    """Close this process's pooled client (shutdown and tests)."""
    global _client
    client, _client = _client, None
    if client is not None and not client.is_closed:
        await client.aclose()


async def _observed(operation: str, send: Callable[[str], Awaitable[Any]]) -> Any:
    try:
        return await transport.observed(POLYMARKET_PUBLIC, operation, send)
    except Exception as exc:
        if not transport.is_retryable(exc):
            raise
    await transport.pause_before_retry()
    return await transport.observed(POLYMARKET_PUBLIC, operation, send)


async def get_json(url: str, *, params: dict[str, Any], operation: str) -> Any:
    """GET one public endpoint and return its JSON. Raises on failure."""
    client = _shared_client()

    async def send(_request_id: str) -> Any:
        response = await client.get(url, params=params)
        response.raise_for_status()
        return response.json()

    return await _observed(operation, send)


async def post_json(
    url: str, *, body: Any, operation: str, timeout_s: float | None = None
) -> Any:
    """POST a JSON body to one public read endpoint (e.g. the CLOB's batch
    ``/books``) and return its JSON. Raises on failure. A read, so the retry is
    as safe as ``get_json``'s."""
    client = _shared_client()

    async def send(_request_id: str) -> Any:
        response = await client.post(url, json=body, timeout=timeout_s or _TIMEOUT_S)
        response.raise_for_status()
        return response.json()

    return await _observed(operation, send)
