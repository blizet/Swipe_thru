"""HTTP transport shared by the Polymarket data clients.

One pooled ``httpx.AsyncClient`` per event loop (a client is bound to the loop
that opened its connections), every request run through
``vendors.transport.observed`` so each upstream gets the same breaker, cap and
telemetry as Predexon. ``set_transport`` is the test seam: tests install an
``httpx.MockTransport`` and no socket is ever opened.
"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx

from vendors.transport import ProviderError, classify_exception, classify_status, observed

_clients: dict[int, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}
_transport: httpx.AsyncBaseTransport | None = None


class VenueError(ProviderError):
    """An upstream API request failed.

    ``body`` is the upstream's whole error response, for callers that act on a
    structured refusal (a fee rate to re-sign with) rather than log it.
    """

    body: str = ""


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Route every request through ``transport`` (tests); None restores the network."""
    global _transport
    _transport = transport
    _clients.clear()


def _client(timeout_s: float) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    key = id(loop)
    entry = _clients.get(key)
    if entry is not None:
        cached_loop, client = entry
        if cached_loop is loop and not client.is_closed:
            return client
    client = httpx.AsyncClient(
        timeout=timeout_s,
        transport=_transport,
        trust_env=False,
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
    )
    _clients[key] = (loop, client)
    return client


async def aclose_clients() -> None:
    """Close every pooled client (shutdown and tests)."""
    entries = list(_clients.values())
    _clients.clear()
    for _loop, client in entries:
        if not client.is_closed:
            await client.aclose()


async def request_json(
    provider: str,
    operation: str,
    method: str,
    url: str,
    *,
    json_body: Any = None,
    content: bytes | None = None,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout_s: float = 4.0,
) -> Any:
    """One JSON request under ``provider``'s breaker. Raises VenueError.

    ``content`` sends these exact bytes instead of serializing ``json_body``,
    for an upstream that signs the body it receives.
    """

    async def send(_request_id: str) -> Any:
        client = _client(timeout_s)
        try:
            response = await client.request(
                method,
                url,
                json=json_body if content is None else None,
                content=content,
                params=params,
                headers=headers,
                timeout=timeout_s,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            error = VenueError(
                f"{provider} {operation} HTTP {status}: {(exc.response.text or '')[:200]}",
                provider=provider,
                operation=operation,
                failure_class=classify_status(status),
                status_code=status,
            )
            error.body = exc.response.text or ""
            raise error from exc
        except httpx.HTTPError as exc:
            raise VenueError(
                f"{provider} {operation} failed: {type(exc).__name__}",
                provider=provider,
                operation=operation,
                failure_class=classify_exception(exc),
            ) from exc
        try:
            return response.json()
        except ValueError as exc:
            raise VenueError(
                f"{provider} {operation} returned a non-JSON body",
                provider=provider,
                operation=operation,
                failure_class="upstream",
            ) from exc

    return await observed(
        provider,
        operation,
        send,
        refusal=lambda message, op: VenueError(
            message, provider=provider, operation=op, failure_class="circuit_open"
        ),
    )


__all__ = ["VenueError", "aclose_clients", "request_json", "set_transport"]
