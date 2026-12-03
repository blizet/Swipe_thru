"""Sandbox live-execution client. Posts intents; the control plane holds keys.

This module must not import ``trading.service``, ``trading.signers``, or
``clients.privy``. ``get_executor`` here is remote-only.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Protocol

import httpx

from trading.config import clob_timeout_s, order_intent_ttl_s
from trading.domain.models import (
    CancelResult,
    ExecutionMarket,
    OrderRecord,
    OrderRequest,
)
from trading.execution_errors import (
    ExecutionTransportError,
    raise_for_code,
)

logger = logging.getLogger(__name__)


class OrderExecutor(Protocol):
    async def resolve_market(
        self, config: Any, *, condition_id: str, side: str
    ) -> ExecutionMarket: ...

    async def execute_order(
        self, config: Any, request: OrderRequest, *, stake_usd: float | None
    ) -> OrderRecord: ...

    async def cancel_order(self, config: Any, order_id: str) -> CancelResult: ...

    async def get_order(self, config: Any, order_id: str) -> OrderRecord | None: ...

    async def redeem(self, config: Any, *, condition_id: str) -> bool: ...


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float((os.getenv(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int((os.getenv(name) or "").strip() or default)
    except (TypeError, ValueError):
        return default


def is_sandbox_runtime() -> bool:
    """The role marker baked into every sandbox at provision time.

    ``USER_SANDBOX_RUNTIME`` is the retired per-user name and is still
    accepted: this module ships *inside* the worker image, so a pool VM
    running a previous image is still stamped with it. Reading only the new
    name would make ``get_executor`` return None there and silently skip
    live execution instead of failing loudly.
    """
    return (
        _env("POOL_SANDBOX_RUNTIME") == "1" or _env("USER_SANDBOX_RUNTIME") == "1"
    )


def sandbox_execution_env() -> tuple[str, str] | None:
    """``(base_url, wake_token)`` when this process is a user sandbox."""
    if not is_sandbox_runtime():
        return None
    base = _env("CONTROL_PLANE_URL")
    if not base:
        return None
    wake = _env("WAKE_AUTH_TOKEN") or _env("CONDUENCE_WAKE_AUTH_TOKEN")
    return base, wake


_http_clients: dict[int, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}


def _pooled_execution_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    key = id(loop)
    entry = _http_clients.get(key)
    if entry is not None:
        cached_loop, cached = entry
        if cached_loop is loop and not cached.is_closed:
            return cached
        _http_clients.pop(key, None)
    client = httpx.AsyncClient(
        trust_env=False,
        limits=httpx.Limits(
            max_connections=_env_int("EXECUTION_HTTP_MAX_CONNECTIONS", 32),
            max_keepalive_connections=_env_int(
                "EXECUTION_HTTP_MAX_KEEPALIVE_CONNECTIONS", 16
            ),
            keepalive_expiry=_env_float("EXECUTION_HTTP_KEEPALIVE_EXPIRY_S", 300.0),
        ),
    )
    _http_clients[key] = (loop, client)
    return client


async def aclose_execution_clients() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    entry = _http_clients.pop(id(loop), None)
    if entry is None:
        return
    _, client = entry
    try:
        await client.aclose()
    except Exception as exc:  # noqa: BLE001
        logger.warning("closing pooled execution HTTP client failed: %s", exc)


class RemoteExecutor:
    """Sandbox path: post an intent, let the control plane hold the key."""

    transport = "remote"

    def __init__(
        self,
        *,
        base_url: str,
        wake_token: str,
        user_id: str,
        agent_id: str,
        timeout_s: float | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._wake_token = wake_token
        self._user_id = user_id
        self._agent_id = agent_id
        self._timeout = float(timeout_s or clob_timeout_s() * 2 + 10)
        self._connect_timeout = min(
            _env_float("EXECUTION_HTTP_CONNECT_TIMEOUT_S", 10.0), self._timeout
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._wake_token:
            headers["Authorization"] = f"Bearer {self._wake_token}"
        return headers

    def _envelope(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"user_id": self._user_id, "agent_id": self._agent_id, **body}

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base}/api/internal/trading/{path.lstrip('/')}"
        timeout = httpx.Timeout(self._timeout, connect=self._connect_timeout)
        payload_json = self._envelope(body)
        try:
            client = _pooled_execution_client()
            try:
                res = await client.post(
                    url, headers=self._headers(), json=payload_json, timeout=timeout
                )
            except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
                logger.warning(
                    "control-plane connect failed, retrying once path=%s: %s: %s",
                    path,
                    type(exc).__name__,
                    exc,
                )
                res = await client.post(
                    url, headers=self._headers(), json=payload_json, timeout=timeout
                )
        except httpx.HTTPError as exc:
            raise ExecutionTransportError(
                f"control-plane execution call failed: {type(exc).__name__}: {exc}"
            ) from exc
        payload: dict[str, Any]
        try:
            decoded = res.json()
            payload = decoded if isinstance(decoded, dict) else {}
        except Exception:  # noqa: BLE001
            payload = {}
        if res.status_code >= 400:
            message = str(payload.get("error") or res.text[:300] or f"HTTP {res.status_code}")
            raise_for_code(
                str(payload.get("code") or ""), message, scope=str(payload.get("scope") or "")
            )
            raise ExecutionTransportError(message)
        return payload

    async def resolve_market(
        self, config: Any, *, condition_id: str, side: str
    ) -> ExecutionMarket:
        payload = await self._post(
            "resolve-market", {"condition_id": condition_id, "side": side}
        )
        market = payload.get("market")
        if not isinstance(market, dict):
            raise ExecutionTransportError("resolve-market returned no market")
        return ExecutionMarket.model_validate(market)

    async def execute_order(
        self, config: Any, request: OrderRequest, *, stake_usd: float | None
    ) -> OrderRecord:
        if request.expires_at is None:
            request = request.model_copy(
                update={"expires_at": int(time.time() + order_intent_ttl_s())}
            )
        payload = await self._post(
            "orders",
            {
                "request": request.model_dump(mode="json"),
                "stake_usd": stake_usd,
            },
        )
        record = payload.get("record")
        if not isinstance(record, dict):
            raise ExecutionTransportError("order submission returned no record")
        return OrderRecord.model_validate(record)

    async def submit_entry_intent(
        self,
        config: Any,
        request: OrderRequest,
        *,
        stake_usd: float,
        position: dict[str, Any],
        trigger_id: str,
        run_id: str,
        conviction: float | None,
    ) -> None:
        if request.expires_at is None:
            request = request.model_copy(
                update={"expires_at": int(time.time() + order_intent_ttl_s())}
            )
        payload = await self._post(
            "orders",
            {
                "request": request.model_dump(mode="json"),
                "stake_usd": stake_usd,
                "entry": {
                    "position": position,
                    "trigger_id": trigger_id,
                    "run_id": run_id,
                    "conviction": conviction,
                },
            },
        )
        if not payload.get("accepted"):
            raise ExecutionTransportError("control plane did not accept entry intent")

    async def cancel_order(self, config: Any, order_id: str) -> CancelResult:
        payload = await self._post("orders/cancel", {"order_id": order_id})
        result = payload.get("result")
        if not isinstance(result, dict):
            return CancelResult(order_id=order_id, success=False, message="no result")
        return CancelResult.model_validate(result)

    async def get_order(self, config: Any, order_id: str) -> OrderRecord | None:
        payload = await self._post("orders/get", {"order_id": order_id})
        record = payload.get("record")
        if not isinstance(record, dict):
            return None
        return OrderRecord.model_validate(record)

    async def redeem(self, config: Any, *, condition_id: str) -> bool:
        payload = await self._post("redeem", {"condition_id": condition_id})
        return bool(payload.get("redeemed"))


def get_executor(
    *,
    user_id: str,
    agent_id: str,
    registry: Any = None,
) -> OrderExecutor | None:
    """Remote when this process is a sandbox. Never constructs LocalExecutor."""
    del registry
    remote = sandbox_execution_env()
    if remote is None:
        return None
    base, wake = remote
    return RemoteExecutor(
        base_url=base,
        wake_token=wake,
        user_id=user_id,
        agent_id=agent_id,
    )


__all__ = [
    "ExecutionTransportError",
    "OrderExecutor",
    "RemoteExecutor",
    "aclose_execution_clients",
    "get_executor",
    "sandbox_execution_env",
    "is_sandbox_runtime",
]
