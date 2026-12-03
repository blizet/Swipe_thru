"""Read-only pUSD balance lookups for a Deposit Wallet address.

No private key, no gas, no Polymarket SDK client — just a plain JSON-RPC
``eth_call`` against the pUSD ERC-20 contract on Polygon. Safe to poll from
the UI: it needs nothing but the wallet's own public address, and works
before the wallet has ever placed an order.

Deliberately not the SDK's ``AsyncSecureClient.get_balance_allowance()`` —
that lives on the *secure* client, so calling it would decrypt the agent's
private key and write a credential-access audit row on every poll.
"""
from __future__ import annotations

import asyncio
import os
import time
from decimal import Decimal
from typing import Any, Protocol

#: Polymarket's pUSD collateral token on Polygon — matches the SDK's own
#: ``polymarket.environments.PRODUCTION.collateral_token``.
PUSD_CONTRACT_ADDRESS = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"

#: The SDK's own default Polygon RPC (``PRODUCTION.rpc_url``), used only when
#: ``POLYGON_RPC_URL`` is not set.
_DEFAULT_RPC_URL = "https://polygon.drpc.org"

_BALANCE_OF_SELECTOR = "0x70a08231"  # balanceOf(address)
_DECIMALS_SELECTOR = "0x313ce567"  # decimals()

_CACHE_TTL_S = 10.0
# Module-level: one RPC-backed decimals lookup and one balance-per-address
# cache, shared by every poll across every request in this process.
_decimals_cache: int | None = None
_balance_cache: dict[str, tuple[float, Decimal]] = {}


class RpcTransport(Protocol):
    def post(self, url: str, *, json: dict[str, Any]) -> Any: ...


def rpc_url() -> str:
    return (os.getenv("POLYGON_RPC_URL") or "").strip() or _DEFAULT_RPC_URL


def _http_client() -> RpcTransport:
    import httpx

    return httpx.Client(timeout=10.0)


def _encode_address(address: str) -> str:
    return address.lower().removeprefix("0x").rjust(64, "0")


def _eth_call(transport: RpcTransport, *, to: str, data: str) -> str:
    response = transport.post(
        rpc_url(),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [{"to": to, "data": data}, "latest"],
        },
    )
    payload = response.json()
    if "error" in payload:
        raise RuntimeError(f"eth_call failed: {payload['error']}")
    return str(payload["result"])


def _pusd_decimals(transport: RpcTransport) -> int:
    global _decimals_cache
    if _decimals_cache is not None:
        return _decimals_cache
    raw = _eth_call(transport, to=PUSD_CONTRACT_ADDRESS, data=_DECIMALS_SELECTOR)
    _decimals_cache = int(raw, 16)
    return _decimals_cache


def get_pusd_balance(
    wallet_address: str, *, transport: RpcTransport | None = None
) -> Decimal:
    """The spendable pUSD balance for ``wallet_address``, in human units."""
    address = str(wallet_address or "").strip()
    if not address:
        raise ValueError("wallet_address is required")

    now = time.monotonic()
    cached = _balance_cache.get(address)
    if cached is not None and now - cached[0] < _CACHE_TTL_S:
        return cached[1]

    client = transport if transport is not None else _http_client()
    try:
        decimals = _pusd_decimals(client)
        data = _BALANCE_OF_SELECTOR + _encode_address(address)
        raw = _eth_call(client, to=PUSD_CONTRACT_ADDRESS, data=data)
    finally:
        # Only ours to close. An injected transport belongs to the caller, and
        # this ran unclosed on every cache miss until the balance read moved
        # onto the order path, where the leaked sockets accumulate per order.
        if transport is None:
            close = getattr(client, "close", None)
            if callable(close):
                close()
    balance = Decimal(int(raw, 16)) / (Decimal(10) ** decimals)
    _balance_cache[address] = (now, balance)
    return balance


async def live_capital_usd(wallet: dict[str, Any]) -> float:
    """The cash behind an owner's live agents: the Deposit Wallet's pUSD.

    Going live checks every live agent's allocation against this
    (``trading.allocation.assert_*_fits_balance``). An owner with no Deposit
    Wallet address has no cash. A read that fails raises, and the caller fails closed: going live against an
    unknown balance is what this gate exists to prevent.
    """
    address = str(wallet.get("wallet_address") or "").strip()
    if not address:
        return 0.0
    return float(await asyncio.to_thread(get_pusd_balance, address))


def _reset_caches_for_testing() -> None:
    global _decimals_cache
    _decimals_cache = None
    _balance_cache.clear()


__all__ = ["PUSD_CONTRACT_ADDRESS", "get_pusd_balance", "live_capital_usd", "rpc_url"]
