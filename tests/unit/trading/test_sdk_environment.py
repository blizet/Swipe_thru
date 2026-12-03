"""The Polymarket SDK talks to Polygon through ``POLYGON_RPC_URL``.

Regression: Deposit Wallet provisioning failed with "Request to
https://polygon.drpc.org/ was blocked by Cloudflare with status 400". The SDK's
hardcoded RPC is dRPC's free plan, which rejects JSON-RPC batches of more than
10 calls, and ``setup_trading_approvals`` batches 15 allowance checks. Only the
balance reader honored ``POLYGON_RPC_URL``; the SDK client ignored it.
"""
from __future__ import annotations

from typing import Any

import pytest

from polymarket._internal.environment import get_environment_config
from polymarket.environments import PRODUCTION
from trading.clients.polymarket_adapter import UnifiedClientAdapter, sdk_environment


def test_unset_keeps_the_sdks_production_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("POLYGON_RPC_URL", raising=False)
    assert sdk_environment() is PRODUCTION


def test_override_replaces_only_the_rpc_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLYGON_RPC_URL", "https://example.invalid/rpc")
    env = sdk_environment()
    config = get_environment_config(env)
    baseline = get_environment_config(PRODUCTION)

    assert config.rpc_url == "https://example.invalid/rpc"
    assert env.name == PRODUCTION.name
    # Everything else — chain id, contracts, relayer — is untouched, so the
    # CREATE2-derived Deposit Wallet address cannot change.
    assert config.chain_id == baseline.chain_id
    assert config.wallet_derivation == baseline.wallet_derivation
    assert config.relayer_url == baseline.relayer_url
    assert config.collateral_token == baseline.collateral_token


@pytest.mark.asyncio
async def test_create_secure_passes_the_configured_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import polymarket

    monkeypatch.setenv("POLYGON_RPC_URL", "https://example.invalid/rpc")
    seen: dict[str, Any] = {}

    class _FakeSecure:
        async def __aenter__(self) -> _FakeSecure:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    async def _fake_create(**kwargs: Any) -> _FakeSecure:
        seen.update(kwargs)
        return _FakeSecure()

    monkeypatch.setattr(polymarket.AsyncSecureClient, "create", _fake_create)

    adapter = await UnifiedClientAdapter.create_secure(signer=object())
    await adapter.aclose()

    config = get_environment_config(seen["environment"])
    assert config.rpc_url == "https://example.invalid/rpc"
