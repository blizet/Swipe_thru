"""Read-only pUSD balance lookups.

The RPC transport is the only I/O boundary — every test injects a scripted
fake and never touches a socket or ``httpx``.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from trading.wallet_balance import (
    PUSD_CONTRACT_ADDRESS,
    _reset_caches_for_testing,
    get_pusd_balance,
    live_capital_usd,
    rpc_url,
)

_DECIMALS_SELECTOR = "0x313ce567"
_BALANCE_OF_SELECTOR = "0x70a08231"


def _hex_uint(value: int) -> str:
    return "0x" + format(value, "064x")


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeTransport:
    def __init__(self, *, decimals: int, raw_balance: int) -> None:
        self._decimals_hex = _hex_uint(decimals)
        self._balance_hex = _hex_uint(raw_balance)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def post(self, url: str, *, json: dict[str, Any]) -> _FakeResponse:
        self.calls.append(json)
        call = json["params"][0]
        assert call["to"] == PUSD_CONTRACT_ADDRESS
        data = call["data"]
        if data == _DECIMALS_SELECTOR:
            result = self._decimals_hex
        elif data.startswith(_BALANCE_OF_SELECTOR):
            result = self._balance_hex
        else:
            raise AssertionError(f"unexpected eth_call data: {data}")
        return _FakeResponse({"jsonrpc": "2.0", "id": 1, "result": result})


class _FailingTransport:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def post(self, url: str, *, json: dict[str, Any]) -> _FakeResponse:
        return _FakeResponse(
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "boom"}}
        )


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    _reset_caches_for_testing()
    yield
    _reset_caches_for_testing()


class TestGetPusdBalance:
    def test_scales_by_the_contracts_own_decimals(self) -> None:
        transport = _FakeTransport(decimals=6, raw_balance=12_340_000)
        balance = get_pusd_balance("0x" + "a" * 40, transport=transport)
        assert balance == Decimal("12.34")

    def test_an_empty_address_is_rejected_before_any_call(self) -> None:
        transport = _FakeTransport(decimals=6, raw_balance=0)
        with pytest.raises(ValueError, match="required"):
            get_pusd_balance("", transport=transport)
        assert transport.calls == []

    def test_an_rpc_error_raises_rather_than_returning_zero(self) -> None:
        with pytest.raises(RuntimeError, match="eth_call failed"):
            get_pusd_balance("0x" + "a" * 40, transport=_FailingTransport())

    def test_a_second_call_within_the_ttl_does_not_hit_the_transport_again(
        self,
    ) -> None:
        transport = _FakeTransport(decimals=6, raw_balance=1_000_000)
        address = "0x" + "b" * 40
        first = get_pusd_balance(address, transport=transport)
        calls_after_first = len(transport.calls)
        second = get_pusd_balance(address, transport=transport)
        assert second == first
        assert len(transport.calls) == calls_after_first

    def test_two_addresses_are_cached_independently(self) -> None:
        transport = _FakeTransport(decimals=6, raw_balance=5_000_000)
        first = get_pusd_balance("0x" + "c" * 40, transport=transport)
        second = get_pusd_balance("0x" + "d" * 40, transport=transport)
        assert first == second == Decimal("5")
        # Both addresses missed the cache: decimals (shared) + two balance calls.
        assert len(transport.calls) == 3


class TestRpcUrl:
    def test_defaults_to_the_sdks_own_public_polygon_rpc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("POLYGON_RPC_URL", raising=False)
        assert rpc_url() == "https://polygon.drpc.org"

    def test_honors_an_explicit_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("POLYGON_RPC_URL", "https://example.invalid/rpc")
        assert rpc_url() == "https://example.invalid/rpc"


class TestTheHttpClientIsClosed:
    """Regression: the balance read leaked its HTTP client on every cache miss.

    Harmless while this was only polled by the settings page. Once the
    shared-wallet gate started calling it on the order path — from a worker
    thread, once per order per owner — the unclosed connections accumulated for
    the life of the process.
    """

    def test_a_client_this_module_created_is_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        created = _FakeTransport(decimals=6, raw_balance=1_000_000)
        monkeypatch.setattr(
            "trading.wallet_balance._http_client", lambda: created
        )
        get_pusd_balance("0x" + "b" * 40)
        assert created.closed is True

    def test_a_client_this_module_created_is_closed_even_when_the_rpc_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failing = _FailingTransport()
        monkeypatch.setattr(
            "trading.wallet_balance._http_client", lambda: failing
        )
        with pytest.raises(RuntimeError):
            get_pusd_balance("0x" + "c" * 40)
        assert failing.closed is True

    def test_an_injected_transport_is_left_to_its_caller(self) -> None:
        # The caller owns what the caller passed in; closing it here would
        # break a caller reusing one transport across several reads.
        transport = _FakeTransport(decimals=6, raw_balance=1_000_000)
        get_pusd_balance("0x" + "d" * 40, transport=transport)
        assert transport.closed is False


class TestLiveCapitalUsd:
    @pytest.mark.asyncio
    async def test_it_is_the_deposit_wallets_pusd_balance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reads: list[str] = []

        def balance(address: str) -> Decimal:
            reads.append(address)
            return Decimal("125.5")

        monkeypatch.setattr("trading.wallet_balance.get_pusd_balance", balance)
        wallet = {"wallet_address": "0x" + "a" * 40, "signer_address": "0x" + "b" * 40}
        assert await live_capital_usd(wallet) == 125.5
        assert reads == ["0x" + "a" * 40]

    @pytest.mark.asyncio
    async def test_no_deposit_wallet_means_no_cash_and_no_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def balance(_address: str) -> Decimal:
            raise AssertionError("an owner with no Deposit Wallet must not trigger a read")

        monkeypatch.setattr("trading.wallet_balance.get_pusd_balance", balance)
        assert await live_capital_usd({"wallet_address": " "}) == 0.0
        assert await live_capital_usd({}) == 0.0

    @pytest.mark.asyncio
    async def test_a_failed_read_raises_so_the_caller_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def balance(_address: str) -> Decimal:
            raise RuntimeError("rpc down")

        monkeypatch.setattr("trading.wallet_balance.get_pusd_balance", balance)
        with pytest.raises(RuntimeError, match="rpc down"):
            await live_capital_usd({"wallet_address": "0x" + "a" * 40})
