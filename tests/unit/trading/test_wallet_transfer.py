"""Getting money out of a user's Privy-custodied wallet.

Withdrawal is the only exit — there is no key export, because the signing key
never leaves Privy's TEE. So the tests here are about the two controls that
stand in for the policy engine Privy cannot apply to this signing path: a
write-once bound destination, and a refusal to sign for anything else.
"""
from __future__ import annotations

from decimal import Decimal

import pytest
from eth_utils.address import to_checksum_address

from trading.clients.polymarket_adapter import UnifiedClientAdapter
from trading.wallet_transfer import (
    PUSD_DECIMALS,
    WalletTransferError,
    bind_withdraw_address,
    is_valid_evm_address,
    withdraw_pusd,
)

BOUND = to_checksum_address("0x" + "ab" * 20)
OTHER = to_checksum_address("0x" + "cd" * 20)
DEPOSIT = to_checksum_address("0x" + "ef" * 20)
SIGNER = to_checksum_address("0x" + "1a" * 20)


class _Registry:
    user_id = "sb-user-1"

    def __init__(self, **wallet: object) -> None:
        base = {
            "privy_wallet_id": "pw-1",
            "signer_address": SIGNER,
            "wallet_address": DEPOSIT,
            "withdraw_to": "",
        }
        base.update(wallet)
        self.wallet: dict = base if base.get("privy_wallet_id") else {}
        self.writes: list[dict] = []
        self.audited: list[str] = []

    def load_user_wallet(self):
        return dict(self.wallet) if self.wallet else None

    def save_user_wallet(self, **fields) -> None:
        self.writes.append(dict(fields))
        self.wallet.update({k: v for k, v in fields.items() if v is not None})

    def record_wallet_access(self, *, reason: str) -> None:
        self.audited.append(reason)


class _FakeAdapter:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.closed = False

    async def transfer_erc20(self, *, token_address, recipient_address, amount):
        self.calls.append(
            {"token": token_address, "to": recipient_address, "amount": amount}
        )
        return "0xdeadbeef"

    async def aclose(self) -> None:
        self.closed = True


def _privy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIVY_APP_ID", "app-1")
    monkeypatch.setenv("PRIVY_APP_SECRET", "shh")
    monkeypatch.setenv("PRIVY_AUTHORIZATION_KEY", "auth")
    monkeypatch.setenv("PRIVY_OWNER_QUORUM_ID", "quorum-1")
    monkeypatch.setenv("POLYMARKET_BUILDER_API_KEY", "key")
    monkeypatch.setenv("POLYMARKET_BUILDER_API_SECRET", "secret")
    monkeypatch.setenv("POLYMARKET_BUILDER_API_PASSPHRASE", "pass")


def _patch_signing(monkeypatch: pytest.MonkeyPatch, adapter: _FakeAdapter) -> None:
    monkeypatch.setattr("clients.privy.PrivyClient", lambda **_kw: object())

    async def _fake_create_secure(cls, *, signer, wallet=None, api_key=None):
        assert wallet is None  # always a Deposit Wallet, never an EOA
        assert api_key is not None  # gasless requires the builder key
        assert signer.address == SIGNER
        return adapter

    monkeypatch.setattr(
        UnifiedClientAdapter, "create_secure", classmethod(_fake_create_secure)
    )


@pytest.fixture(autouse=True)
def _shutdown_session_pool():
    """Withdrawals now run on a pooled client; no shard may outlive a test."""
    from trading import session

    session.shutdown()
    yield
    session.shutdown()


class TestAddressValidation:
    @pytest.mark.parametrize("value", ["", "0x123", "not-an-address", "0x" + "g" * 40])
    def test_a_malformed_address_is_invalid(self, value: str) -> None:
        assert is_valid_evm_address(value) is False

    def test_a_well_formed_address_is_valid(self) -> None:
        assert is_valid_evm_address(BOUND) is True


class TestBindWithdrawAddress:
    def test_binding_records_the_address(self) -> None:
        registry = _Registry()
        assert bind_withdraw_address(registry, BOUND) == BOUND
        assert registry.wallet["withdraw_to"] == BOUND

    def test_rebinding_the_same_address_is_a_no_op(self) -> None:
        # A retry must not be an error, or the UI cannot safely resend.
        registry = _Registry(withdraw_to=BOUND)
        assert bind_withdraw_address(registry, BOUND.lower()) == BOUND
        assert registry.writes == []

    def test_rebinding_a_different_address_is_refused(self) -> None:
        # The control exists so that a stolen session cannot redirect funds.
        # Allowing a change here would defeat it entirely.
        registry = _Registry(withdraw_to=BOUND)
        with pytest.raises(WalletTransferError, match="already bound"):
            bind_withdraw_address(registry, OTHER)

    def test_the_trading_wallet_cannot_be_its_own_destination(self) -> None:
        with pytest.raises(WalletTransferError, match="cannot be the trading wallet"):
            bind_withdraw_address(_Registry(), DEPOSIT)

    def test_an_invalid_address_is_refused(self) -> None:
        with pytest.raises(WalletTransferError, match="not a valid"):
            bind_withdraw_address(_Registry(), "0xnope")

    def test_binding_before_provisioning_is_refused(self) -> None:
        with pytest.raises(WalletTransferError, match="no trading wallet"):
            bind_withdraw_address(_Registry(privy_wallet_id=""), BOUND)


class TestWithdrawPusd:
    @pytest.mark.asyncio
    async def test_an_unbound_wallet_cannot_withdraw(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_env(monkeypatch)
        with pytest.raises(WalletTransferError, match="no withdrawal address is bound"):
            await withdraw_pusd(_Registry(), to_address=BOUND, amount="1")

    @pytest.mark.asyncio
    async def test_a_destination_other_than_the_bound_one_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The attack this stops: a compromised session asking for its own address.
        _privy_env(monkeypatch)
        registry = _Registry(withdraw_to=BOUND)
        with pytest.raises(WalletTransferError, match="only go to the address bound"):
            await withdraw_pusd(registry, to_address=OTHER, amount="1")
        assert registry.audited == []  # refused before any signing power was taken

    @pytest.mark.asyncio
    @pytest.mark.parametrize("amount", ["0", "-1", "abc", ""])
    async def test_a_non_positive_or_unparseable_amount_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, amount: str
    ) -> None:
        _privy_env(monkeypatch)
        with pytest.raises(WalletTransferError):
            await withdraw_pusd(
                _Registry(withdraw_to=BOUND), to_address=BOUND, amount=amount
            )

    @pytest.mark.asyncio
    async def test_a_valid_withdrawal_converts_to_base_units(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_env(monkeypatch)
        adapter = _FakeAdapter()
        _patch_signing(monkeypatch, adapter)
        registry = _Registry(withdraw_to=BOUND)

        result = await withdraw_pusd(registry, to_address=BOUND, amount="12.5")

        assert result.transaction_hash == "0xdeadbeef"
        assert result.amount == Decimal("12.5")
        assert adapter.calls[0]["amount"] == int(12.5 * 10**PUSD_DECIMALS)
        assert adapter.calls[0]["to"] == BOUND
        assert registry.audited == ["wallet_transfer.withdraw"]

    @pytest.mark.asyncio
    async def test_the_withdrawal_client_is_owned_by_the_session_pool(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # It used to be closed inline here. It is not any more, and that is the
        # point: redemption takes the same relayer nonce and runs through the
        # session pool, so a withdrawal holding its own client — and its own
        # lock — could collide with one. The pool owns the lifetime instead,
        # and closes it on shutdown.
        from trading import session

        _privy_env(monkeypatch)
        adapter = _FakeAdapter()
        _patch_signing(monkeypatch, adapter)

        await withdraw_pusd(
            _Registry(withdraw_to=BOUND), to_address=BOUND, amount="1"
        )
        assert adapter.closed is False
        assert session.pooled_wallet_count() == 1
        session.shutdown()
        assert adapter.closed is True

    @pytest.mark.asyncio
    async def test_no_builder_key_refuses_before_taking_signing_power(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_env(monkeypatch)
        monkeypatch.delenv("POLYMARKET_BUILDER_API_SECRET", raising=False)
        registry = _Registry(withdraw_to=BOUND)
        with pytest.raises(WalletTransferError, match="BUILDER_API_KEY"):
            await withdraw_pusd(registry, to_address=BOUND, amount="1")
        assert registry.audited == []

    @pytest.mark.asyncio
    async def test_an_unprovisioned_wallet_cannot_withdraw(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_env(monkeypatch)
        with pytest.raises(WalletTransferError, match="no trading wallet"):
            await withdraw_pusd(
                _Registry(privy_wallet_id=""), to_address=BOUND, amount="1"
            )


def test_there_is_no_key_export() -> None:
    """The exit is a withdrawal. A key this process never sees cannot be exported."""
    import trading.wallet_transfer as module

    assert not hasattr(module, "export_signer_private_key")
