"""Schema-routed MCP client for the control plane and orchestrator sandboxes.

Tool *implementations* are not importable from this process. They live in
``services/unified-mcp/src``, which is the only place vendor credentials
(PREDEXON_API_KEY, SIX551_TOKEN, EXA_API_KEY) exist. Everything here holds
is tool names, allowlists, and routing; execution is a ``tools/call`` request
over Streamable HTTP.

Two entry points, differing only in what authorises the call:

- ``call_agent_tool``   — per-agent, carries an HMAC capability token so the
  MCP server re-enforces that agent's allowlist server-side.
- ``call_service_tool`` — control-plane callers (Brainstorm, Twitter
  turns) with no agent identity; authenticates with
  ``UNIFIED_MCP_SERVICE_TOKEN``.

``UNIFIED_MCP_URL`` is required. There is deliberately no in-process fallback:
silently running providers locally would put vendor keys back in the API and
mask a misconfigured deploy.

Auth uses the same dual-header pattern as the ingestion client:
- ``X-Blaxel-Authorization`` — Blaxel private gateway JWT / API key
- ``Authorization`` / ``X-Conduence-Capability-Token`` — Conduence HMAC allowlist
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

import httpx

from core.config import Settings
from unified_mcp.manifest import tool_timeout_band

logger = logging.getLogger(__name__)


def mcp_base_url() -> str:
    return (os.getenv("UNIFIED_MCP_URL") or "").rstrip("/")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def mcp_http2_enabled() -> bool:
    """Opt-in HTTP/2 for tool calls. Default off until ALPN is proven.

    Under HTTP/1.1 a connection carries one in-flight request, so a wave of N
    parallel tool calls needs N sockets and N handshakes. HTTP/2 multiplexes a
    whole wave onto one connection. Whether the Blaxel edge negotiates h2 has
    not been verified for this deployment, and httpx falls back to HTTP/1.1
    silently when it does not — which would read as "enabled" while changing
    nothing. Flip UNIFIED_MCP_HTTP2 only after confirming ALPN, so the pooling
    win below is never entangled with an unproven one.

    Requires the ``h2`` package; httpx raises at client construction without it.
    """
    return (os.getenv("UNIFIED_MCP_HTTP2") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def mcp_keepalive_expiry_s() -> float:
    """How long an idle pooled connection survives between waves.

    httpx defaults this to 5s. A loop pass spends far longer than that inside
    the model call, so at the default every wave would re-handshake and pooling
    would measure as a no-op. Hold connections across a pass instead.
    """
    return _env_float("UNIFIED_MCP_KEEPALIVE_EXPIRY_S", 300.0)


# One client per event loop. httpx.AsyncClient is task-safe within a single
# loop but must not be shared across loops, and this module is imported by both
# the control plane and the sandbox worker (and by tests that spin up their own
# loop via asyncio.run). Keying by loop keeps each one isolated.
#
# No lock is needed: the get/insert below has no await between the read and the
# write, so two coroutines on one loop cannot interleave, and separate loops
# use separate keys.
_clients: dict[int, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}


def _mcp_client() -> tuple[httpx.AsyncClient, bool]:
    """Return ``(client, created_now)`` for the running loop's pool.

    ``created_now`` marks the call that pays the pool's first TCP+TLS
    handshake inside its request — the flag is what keeps a pooling
    regression (a cold pool on every call) visible in span metadata.
    """
    loop = asyncio.get_running_loop()
    key = id(loop)
    entry = _clients.get(key)
    if entry is not None:
        cached_loop, cached = entry
        if cached_loop is loop and not getattr(cached, "is_closed", False):
            return cached, False
        _clients.pop(key, None)
    client = httpx.AsyncClient(
        http2=mcp_http2_enabled(),
        limits=httpx.Limits(
            max_connections=_env_int("UNIFIED_MCP_MAX_CONNECTIONS", 100),
            max_keepalive_connections=_env_int(
                "UNIFIED_MCP_MAX_KEEPALIVE_CONNECTIONS", 32
            ),
            keepalive_expiry=mcp_keepalive_expiry_s(),
        ),
        # Per-request timeouts are passed at each call site; this is only the
        # fallback for a caller that omits one.
        timeout=mcp_tool_timeout_s(),
    )
    _clients[key] = (loop, client)
    return client, True


def _record_http_clocks(*, setup_ms: float, request_ms: float, pool_cold: bool) -> None:
    """Surface pool-setup vs request time on the active span (no-op without one).

    Steady state is setup≈0 with ``pool_cold=False`` — proof the connection
    was reused. The first request on a cold pool carries the TLS handshake
    inside ``request_ms``; the flag is what separates that from a slow server.
    """
    try:
        from core.telemetry import set_span_attrs
    except Exception:  # noqa: BLE001
        return
    set_span_attrs(
        {
            "conduence.mcp.pool_setup_ms": round(setup_ms, 3),
            "conduence.mcp.request_ms": round(request_ms, 3),
            "conduence.mcp.pool_cold": bool(pool_cold),
        }
    )


async def aclose_mcp_client() -> None:
    """Close this loop's pooled client. Call from service shutdown."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    entry = _clients.pop(id(loop), None)
    if entry is None:
        return
    _, client = entry
    try:
        await client.aclose()
    except Exception as exc:  # noqa: BLE001
        logger.warning("closing pooled MCP client failed: %s", exc)


def mcp_tool_timeout_s(name: str = "") -> float:
    """Return the client deadline for a manifest-declared tool timeout band.

    Calls with no name are the shared httpx client's fallback and retain the
    longest cap. Every real call supplies its tool name at the request site.
    """
    defaults = {
        "fast": 2.0,
        "standard": 3.0,
        # One second past the server's heavy deadline (11s), so the worker reads
        # the server's structured timeout rather than cutting the call itself.
        "heavy": 12.0,
        "research": 15.0,
    }
    band = tool_timeout_band(name)
    value = _env_float(f"MCP_TIMEOUT_{band.upper()}_S", defaults[band])
    return max(0.5, value)


def use_remote_mcp() -> bool:
    return bool(mcp_base_url())


def _gateway_token() -> str:
    """Blaxel private-gateway credential (API key / OAuth JWT only).

    Must NOT fall back to ``UNIFIED_MCP_SERVICE_TOKEN`` — that is an app-level
    allowlist secret and Blaxel rejects it with ``JWT error: InvalidToken``.
    """
    return (
        os.getenv("MCP_GATEWAY_TOKEN")
        or os.getenv("BL_API_KEY")
        or ""
    ).strip()


def _service_token() -> str:
    """Conduence MCP app token for unrestricted service calls (not Blaxel JWT)."""
    return (os.getenv("UNIFIED_MCP_SERVICE_TOKEN") or "").strip()


def _mcp_auth_headers(*, capability_token: str, agent_id: str) -> dict[str, str]:
    """Build headers for Blaxel gateway + Conduence capability allowlist."""
    headers = {
        "Content-Type": "application/json",
        "X-Conduence-Agent-Id": agent_id or "",
    }
    gateway = _gateway_token()
    workspace = (os.getenv("BL_WORKSPACE") or "").strip()
    if gateway:
        headers["X-Blaxel-Authorization"] = f"Bearer {gateway}"
        if workspace:
            headers["X-Blaxel-Workspace"] = workspace

    cap = (capability_token or "").strip()
    if cap:
        # App-level allowlist; keep out of X-Blaxel-* so the gateway JWT stays valid.
        headers["Authorization"] = f"Bearer {cap}"
        headers["X-Conduence-Capability-Token"] = cap
    else:
        # Service / control-plane path when no per-agent capability token.
        service = _service_token() or gateway
        if service:
            headers["Authorization"] = f"Bearer {service}"
    return headers


def _status_failure(status_code: int) -> tuple[str, bool]:
    """``(failure class, retryable)`` for an HTTP status from the MCP service."""
    if status_code == 429:
        return "rate_limited", False
    if status_code in (401, 403):
        return "auth", False
    if 400 <= status_code < 500:
        return "invalid_input", False
    return "upstream", True


def _exception_failure(exc: BaseException) -> tuple[str, bool]:
    """``(failure class, retryable)`` for a request that raised.

    Mirrors ``vendors.transport.classify_exception``/``is_retryable`` rather
    than importing them: this module also ships in the orchestrator-worker
    image, which does not carry ``packages/vendors``.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return _status_failure(exc.response.status_code)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout", True
    if isinstance(exc, httpx.HTTPError):
        return "transport", True
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json", False
    return "upstream", False


def _client_timeout(name: str) -> dict[str, Any]:
    """This client stopped waiting: the shape ``vendors.envelope.timed_out``
    gives a server-side deadline. A timeout is never a success, and one retry
    may clear it. Soft-timeout tools used to get ``success: true, data: []``
    here, which read as "searched and found nothing"."""
    envelope: dict[str, Any] = {
        "tool": name,
        "success": False,
        "status": "timeout",
        "data": None,
        "error": "tool timeout",
        "code": "timeout",
        "retryable": True,
        "reason": "client_deadline",
    }
    if name == "websearch":
        envelope.update(partial=True, note="research deadline exceeded")
    return envelope


def _unconfigured_error(name: str) -> dict[str, Any]:
    """Bounded, non-leaking envelope for a missing Unified MCP endpoint."""
    logger.warning("UNIFIED_MCP_URL is unset; refusing tool call %s", name)
    return {
        "tool": name,
        "success": False,
        "data": None,
        "error": "tool service unavailable: UNIFIED_MCP_URL is not configured",
    }


async def call_service_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Execute one tool as the control plane (no agent identity, no allowlist).

    The control plane's fallback route: ``app/clients/vendor_tools.py`` calls
    this only for a vendor listed in ``CONTROL_PLANE_MCP_PROVIDERS`` and
    otherwise runs the same tool in-process. Callers are already gated by
    their own session checks and rate limits. Authenticates with
    ``UNIFIED_MCP_SERVICE_TOKEN``; the MCP service holds its own vendor keys.

    Never raises for transport problems: returns the standard error envelope
    so callers can surface a sanitized message.
    """
    tool_name = str(name or "").strip()
    args = arguments if isinstance(arguments, dict) else {}
    if not use_remote_mcp():
        return _unconfigured_error(tool_name)
    return await _call_remote_mcp(
        tool_name,
        args,
        capability_token="",
        agent_id="",
        timeout_s=timeout_s,
    )


async def call_agent_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    allowed: set[str] | None = None,
    settings: Settings | None = None,
    agent_id: str = "",
    capability_token: str = "",
) -> dict[str, Any]:
    """Execute one tool via the remote MCP server on behalf of one agent."""
    from core.telemetry import (
        Timer,
        record_exception,
        record_tool_call,
        traced_span_async,
    )

    tool_name = str(name or "").strip()
    args = arguments if isinstance(arguments, dict) else {}
    timer = Timer()
    transport = "remote_mcp"

    async with traced_span_async(
        "conduence.tool.call",
        {
            "conduence.tool.name": tool_name,
            "conduence.tool.transport": transport,
            "conduence.agent_id": agent_id or "",
        },
    ):
        try:
            if allowed is not None and tool_name and tool_name not in allowed:
                result = {
                    "tool": tool_name,
                    "success": False,
                    "data": None,
                    "error": f"tool {tool_name} is not available to this agent",
                }
            elif not use_remote_mcp():
                result = _unconfigured_error(tool_name)
            else:
                result = await _call_remote_mcp(
                    tool_name,
                    args,
                    capability_token=capability_token
                    or os.getenv("AGENT_MCP_CAPABILITY_TOKEN", ""),
                    agent_id=agent_id,
                )

            record_tool_call(
                tool=tool_name,
                success=bool(result.get("success")),
                duration_ms=timer.ms(),
                arguments=args,
                error=str(result.get("error") or ""),
                transport=transport,
                agent_id=agent_id,
            )
            return result
        except Exception as exc:  # noqa: BLE001
            record_exception(exc)
            record_tool_call(
                tool=tool_name,
                success=False,
                duration_ms=timer.ms(),
                arguments=args,
                error=str(exc),
                transport=transport,
                agent_id=agent_id,
            )
            raise


async def _call_remote_mcp(
    name: str,
    arguments: dict[str, Any],
    *,
    capability_token: str,
    agent_id: str,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    url = f"{mcp_base_url()}/tools/call"
    headers = _mcp_auth_headers(
        capability_token=capability_token,
        agent_id=agent_id,
    )
    try:
        # Pooled per-loop client: a tool call reuses a warm connection instead
        # of paying TCP+TLS again. The timeout moves to the request, since the
        # shared client outlives any one call's budget.
        setup_t0 = time.monotonic()
        client, pool_cold = _mcp_client()
        setup_ms = (time.monotonic() - setup_t0) * 1000.0
        request_t0 = time.monotonic()
        res = await client.post(
            url,
            headers=headers,
            json={"name": name, "arguments": arguments},
            timeout=timeout_s if timeout_s is not None else mcp_tool_timeout_s(name),
        )
        _record_http_clocks(
            setup_ms=setup_ms,
            request_ms=(time.monotonic() - request_t0) * 1000.0,
            pool_cold=pool_cold,
        )
        if res.status_code >= 400:
            code, retryable = _status_failure(res.status_code)
            return {
                "tool": name,
                "success": False,
                "status": "error",
                "data": None,
                "error": f"mcp http {res.status_code}: {res.text[:400]}",
                "code": code,
                "retryable": retryable,
            }
        payload = res.json()
        if isinstance(payload, dict):
            return payload
        return {
            "tool": name,
            "success": False,
            "status": "error",
            "data": None,
            "error": "invalid mcp response",
            "code": "invalid_json",
            "retryable": False,
        }
    except httpx.TimeoutException as exc:
        logger.warning("remote mcp tool %s timed out: %s", name, exc)
        return _client_timeout(name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("remote mcp tool %s failed: %s", name, exc)
        code, retryable = _exception_failure(exc)
        return {
            "tool": name,
            "success": False,
            "status": "timeout" if code == "timeout" else "error",
            "data": None,
            "error": f"tool service request failed ({code})",
            "code": code,
            "retryable": retryable,
        }
