"""Shared plumbing for vendor tools (Unified MCP and the control plane).

Every tool returns the same envelope so orchestrator research (and its
plan-execute loop) can treat all capabilities uniformly::

    {"tool": <name>, "success": bool, "status": str, "data": ..., "error": str | None}

``success`` is what every caller already reads; ``status`` says how complete
the answer is (see :data:`ENVELOPE_STATUSES`). A timeout is never a success:
rows that landed before a deadline travel as ``partial_data`` on the failure.

Also hosts the 6551.io HTTP helper and token resolution used by the OpenNews
and OpenTwitter capabilities (both APIs live behind the same bearer token
from https://6551.io/mcp).
"""
from __future__ import annotations

import os
from typing import Any

import httpx

from vendors.transport import (
    ProviderError,
    classify_exception,
    classify_status,
    is_retryable,
    observed,
    operation_name,
)

_DEFAULT_SIX551_BASE = "https://ai.6551.io"
# Per-request HTTP budget. Under Unified MCP the server's band deadline (7s
# heavy, services/unified-mcp/src/main.py) cuts a slower call first; this bounds
# the control plane's in-process calls. Override via SIX551_HTTP_TIMEOUT_S.
try:
    SIX551_TIMEOUT = float(os.getenv("SIX551_HTTP_TIMEOUT_S") or 8.0)
except ValueError:
    SIX551_TIMEOUT = 8.0
SIX551_TOKEN_ENV = "SIX551_TOKEN"
SIX551_TOKEN_MISSING = (
    f"{SIX551_TOKEN_ENV} or OPENNEWS_TOKEN is not configured "
    "(get a token at https://6551.io/mcp)"
)
_LEGACY_SIX551_TOKEN_ENVS = ("OPENNEWS_TOKEN", "OPENTWITTER_TOKEN", "TWITTER_TOKEN")
_six551_client: httpx.AsyncClient | None = None


def _shared_six551_client() -> httpx.AsyncClient:
    global _six551_client
    if _six551_client is None or _six551_client.is_closed:
        _six551_client = httpx.AsyncClient(
            timeout=SIX551_TIMEOUT,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
    return _six551_client


async def aclose_six551_client() -> None:
    """Close this process's pooled 6551 client (shutdown and tests)."""
    global _six551_client
    client, _six551_client = _six551_client, None
    if client is not None and not client.is_closed:
        await client.aclose()


def six551_base_url() -> str:
    """REST base for 6551 OpenNews / OpenTwitter (OPENNEWS_API_BASE overrides)."""
    return (
        os.getenv("OPENNEWS_API_BASE", "").strip()
        or os.getenv("SIX551_API_BASE", "").strip()
        or _DEFAULT_SIX551_BASE
    ).rstrip("/")


def opennews_max_rows() -> int:
    raw = os.getenv("OPENNEWS_MAX_ROWS", "").strip()
    if raw.isdigit():
        return max(1, min(int(raw), 100))
    return 100


#: What an envelope's ``status`` may say.
#:
#: - ``complete`` / ``empty`` / ``partial`` ride on ``success: true``. ``empty``
#:   means the search finished and matched nothing; ``partial`` means an
#:   optional part was cut or failed while the tool still answered inside its
#:   own deadline (a refinement that errored, a narrower candidate still
#:   running at find_markets' soft deadline), and ``reason`` names which.
#: - ``timeout`` (the tool's deadline was hit) and ``error`` ride on
#:   ``success: false``.
ENVELOPE_STATUSES: frozenset[str] = frozenset(
    {"complete", "empty", "partial", "timeout", "error"}
)


def ok(
    tool: str,
    data: Any,
    *,
    status: str | None = None,
    reason: str | None = None,
    code: str | None = None,
) -> dict[str, Any]:
    """A successful envelope. ``status`` defaults to ``empty`` for no data and
    ``complete`` otherwise; pass ``partial`` with a ``reason`` for a degraded
    answer that is still worth acting on."""
    if status is None:
        status = "empty" if data is None or data == [] or data == {} else "complete"
    envelope: dict[str, Any] = {
        "tool": tool,
        "success": True,
        "status": status,
        "data": data,
        "error": None,
    }
    if reason:
        envelope["reason"] = reason
    if code:
        envelope["code"] = code
    return envelope


def err(
    tool: str,
    error: str,
    *,
    exc: BaseException | None = None,
    code: str | None = None,
) -> dict[str, Any]:
    """A failed envelope. Pass ``exc`` when one caused it, so the caller gets
    its failure class and whether one retry could help, not just its text."""
    envelope: dict[str, Any] = {
        "tool": tool,
        "success": False,
        "status": "error",
        "data": None,
        "error": error,
    }
    if exc is not None:
        envelope["code"] = code or classify_exception(exc)
        envelope["retryable"] = is_retryable(exc)
    elif code:
        envelope["code"] = code
        envelope["retryable"] = False
    if envelope.get("code") == "timeout":
        envelope["status"] = "timeout"
    return envelope


def timed_out(
    tool: str,
    *,
    partial_data: Any = None,
    reason: str | None = None,
    error: str = "tool deadline exceeded",
) -> dict[str, Any]:
    """A deadline hit: always a failure, always worth one retry.

    Whatever had landed before the deadline rides along as ``partial_data``,
    so it is kept without ever being mistaken for a complete answer.
    """
    envelope: dict[str, Any] = {
        "tool": tool,
        "success": False,
        "status": "timeout",
        "data": None,
        "error": error,
        "code": "timeout",
        "retryable": True,
    }
    if partial_data:
        envelope["partial_data"] = partial_data
    if reason:
        envelope["reason"] = reason
    return envelope


def six551_token() -> str:
    """Bearer token for 6551 OpenNews and OpenTwitter (same key for both)."""
    primary = os.getenv(SIX551_TOKEN_ENV, "").strip()
    if primary:
        return primary
    for name in _LEGACY_SIX551_TOKEN_ENVS:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


class Six551Error(ProviderError):
    """Sanitized failure talking to the 6551 open API (safe to surface to an LLM).

    ``status_code`` carries the HTTP status through the sanitization step.
    Callers used to reach for ``exc.response.status_code`` to decide whether a
    failure was auth-shaped or routing-shaped, but by the time they see the
    error the original ``httpx`` exception is gone and there is no ``response``
    attribute — so that check silently read ``None`` every time and every
    branch behind it was dead. It is ``None`` for transport failures, which
    have no status.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        failure_class: str = "upstream",
        operation: str = "",
    ) -> None:
        super().__init__(
            message,
            provider="six551",
            operation=operation,
            failure_class=failure_class,
            status_code=status_code,
        )


def _sanitize_http_error(exc: httpx.HTTPError, path: str = "") -> Six551Error:
    # httpx.HTTPStatusError's own str() embeds a raw MDN status-code link
    # (e.g. "...check: https://developer.mozilla.org/.../Status/400") — never
    # forward that verbatim, callers pass str(exc) straight into tool results
    # that can end up in the LLM's live-data context and leak into replies.
    if isinstance(exc, httpx.HTTPStatusError):
        detail = (exc.response.text or "")[:200]
        return Six551Error(
            f"6551 API HTTP {exc.response.status_code}: {detail}",
            status_code=exc.response.status_code,
            failure_class=classify_status(exc.response.status_code),
            operation=path,
        )
    return Six551Error(
        f"6551 API request failed: {exc}",
        failure_class=classify_exception(exc),
        operation=path,
    )


async def _six551_request(method: str, path: str, token: str, body: dict[str, Any] | None) -> Any:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async def send(_request_id: str) -> Any:
        client = _shared_six551_client()
        try:
            if method == "POST":
                response = await client.post(
                    f"{six551_base_url()}{path}", json=body, headers=headers
                )
            else:
                response = await client.get(f"{six551_base_url()}{path}", headers=headers)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise _sanitize_http_error(exc, operation_name(path)) from exc
        return response.json()

    return await observed(
        "six551",
        f"{method} {operation_name(path)}",
        send,
        refusal=lambda message, operation: Six551Error(
            message, failure_class="circuit_open", operation=operation
        ),
    )


async def six551_post(path: str, body: dict[str, Any], token: str) -> Any:
    """POST to the 6551 open API with bearer auth; raises Six551Error on failure."""
    return await _six551_request("POST", path, token, body)


async def six551_get(path: str, token: str) -> Any:
    """GET from the 6551 open API with bearer auth; raises Six551Error on failure."""
    return await _six551_request("GET", path, token, None)
