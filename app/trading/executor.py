"""Order execution transport.

``LocalExecutor`` is the control-plane implementation; ``RemoteExecutor`` is the
sandbox client in ``trading.remote``. ``get_executor`` picks one **by process
role**, never by which credentials happen to be present.
"""
from __future__ import annotations

from typing import Any

from trading.domain.models import (
    CancelResult,
    ExecutionMarket,
    OrderRecord,
    OrderRequest,
)
from trading.execution_errors import (
    ExecutionTransportError,
    error_code_for,
    raise_for_code,
)
from trading.remote import (
    OrderExecutor,
    RemoteExecutor,
    _pooled_execution_client,  # noqa: F401 - re-exported; tests and callers import it from here
    aclose_execution_clients,
    is_sandbox_runtime,
    sandbox_execution_env,
)
from trading.service import TradingService


class LocalExecutor:
    """Control-plane path: decrypt, gate, and sign in-process."""

    transport = "local"

    def __init__(self, registry: Any) -> None:
        self._service = TradingService(registry)

    async def resolve_market(
        self, config: Any, *, condition_id: str, side: str
    ) -> ExecutionMarket:
        return await self._service.resolve_execution_market(condition_id=condition_id, side=side)

    async def book_quote(self, *, token_id: str, side: str, size: Any) -> Any:
        """What ``size`` would pay right now; ``None`` when the book is unreadable."""
        return await self._service.book_quote(token_id=token_id, side=side, size=size)

    async def execute_order(
        self, config: Any, request: OrderRequest, *, stake_usd: float | None
    ) -> OrderRecord:
        return await self._service.execute_order(config, request, stake_usd=stake_usd)

    async def cancel_order(self, config: Any, order_id: str) -> CancelResult:
        return await self._service.cancel_order(config, order_id)

    async def get_order(self, config: Any, order_id: str) -> OrderRecord | None:
        return await self._service.get_order(config, order_id)

    async def has_open_sell(self, config: Any, token_id: str) -> bool | None:
        return await self._service.has_open_sell(config, token_id)

    async def redeem(self, config: Any, *, condition_id: str) -> bool:
        return await self._service.redeem(config, condition_id=condition_id)


def get_executor(
    *,
    user_id: str,
    agent_id: str,
    registry: Any = None,
) -> OrderExecutor | None:
    """Remote when this process is a sandbox, local when it is the control plane."""
    if is_sandbox_runtime():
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
    if registry is None:
        return None
    return LocalExecutor(registry)


__all__ = [
    "ExecutionTransportError",
    "LocalExecutor",
    "OrderExecutor",
    "RemoteExecutor",
    "aclose_execution_clients",
    "error_code_for",
    "get_executor",
    "raise_for_code",
    "sandbox_execution_env",
]
