"""Provisioning one Privy-custodied wallet per user.

Privy and the Polymarket SDK are the I/O boundaries — both are replaced with
scripted fakes, so no socket opens. There is no key generation and no ciphertext
to test any more: the signing key is created inside Privy's TEE and this process
only ever holds handles.
"""
from __future__ import annotations

import pytest

from trading.wallet_provisioning import (
    provision_treasury_accounts,
    provision_user_wallet,
)


class _FakeUserWalletRegistry:
    """Registry double for the user-scoped wallet path."""

    def __init__(self, existing: dict | None = None) -> None:
        self.row: dict = dict(existing or {})
        self.writes: list[dict] = []

    def load_user_wallet(self):
        # Mirrors the stores: a row exists once the wallet is recorded.
        if self.row.get("privy_wallet_id"):
            return dict(self.row)
        return None

    def save_user_wallet(self, **fields) -> None:
        self.writes.append(dict(fields))
        self.row.update({k: v for k, v in fields.items() if v is not None})


class _FakePrivyClient:
    def __init__(
        self,
        created: dict | None = None,
        error: Exception | None = None,
    ) -> None:
        self._created = created if created is not None else {
            "id": "priv-wallet-1",
            "address": "0x" + "1a" * 20,
        }
        self._error = error
        self.create_calls: list[dict] = []

    def create_wallet(self, **kwargs):
        self.create_calls.append(dict(kwargs))
        if self._error is not None:
            raise self._error
        return self._created

    def secp256k1_sign(self, wallet_id, digest):  # pragma: no cover - unused here
        raise AssertionError("provisioning must not sign in these tests")


def _privy_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLYMARKET_BUILDER_API_KEY", "key")
    monkeypatch.setenv("POLYMARKET_BUILDER_API_SECRET", "secret")
    monkeypatch.setenv("POLYMARKET_BUILDER_API_PASSPHRASE", "pass")
    monkeypatch.setenv("PRIVY_APP_ID", "app-1")
    monkeypatch.setenv("PRIVY_APP_SECRET", "shh")
    monkeypatch.setenv("PRIVY_AUTHORIZATION_KEY", "auth")
    monkeypatch.setenv("PRIVY_OWNER_QUORUM_ID", "quorum-1")


def _patch_privy(monkeypatch: pytest.MonkeyPatch, client: _FakePrivyClient) -> None:
    monkeypatch.setattr("clients.privy.PrivyClient", lambda **_kw: client)


def _patch_deploy(monkeypatch: pytest.MonkeyPatch, address: str | None) -> None:
    async def _fake(signer, api_key):
        assert api_key is not None
        if address is None:
            raise RuntimeError("relayer refused the deployment")
        return address

    monkeypatch.setattr("trading.wallet_provisioning._deploy_and_approve", _fake)


DEPOSIT_WALLET = "0x" + "bb" * 20


class TestProvisionUserWallet:
    @pytest.mark.asyncio
    async def test_an_existing_wallet_is_a_no_op(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_ready(monkeypatch)
        client = _FakePrivyClient()
        _patch_privy(monkeypatch, client)
        registry = _FakeUserWalletRegistry(
            {"privy_wallet_id": "w1", "wallet_address": DEPOSIT_WALLET}
        )
        assert await provision_user_wallet(registry, user_id="sb-1") is None
        assert client.create_calls == []
        assert registry.writes == []

    @pytest.mark.asyncio
    async def test_success_records_handles_then_the_deposit_wallet_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_ready(monkeypatch)
        client = _FakePrivyClient()
        _patch_privy(monkeypatch, client)
        _patch_deploy(monkeypatch, DEPOSIT_WALLET)
        registry = _FakeUserWalletRegistry()

        assert await provision_user_wallet(registry, user_id="sb-1") is None

        # external_id is the user id, so the wallet stays addressable as
        # ext_wal_<user_id> even if the row is lost.
        assert client.create_calls == [
            {"owner_id": "quorum-1", "external_id": "sb-1"}
        ]
        # Handles are written before deployment: Privy's external_id is unique
        # per app, so an unrecorded wallet cannot be re-created on retry.
        assert len(registry.writes) == 2
        assert registry.writes[0]["privy_wallet_id"] == "priv-wallet-1"
        assert registry.writes[0]["wallet_address"] == ""
        assert registry.writes[1]["wallet_address"] == DEPOSIT_WALLET
        assert registry.row["signer_address"] == "0x" + "1a" * 20

    @pytest.mark.asyncio
    async def test_no_privy_config_refuses_before_calling_privy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("POLYMARKET_BUILDER_API_KEY", "key")
        monkeypatch.setenv("POLYMARKET_BUILDER_API_SECRET", "secret")
        monkeypatch.setenv("POLYMARKET_BUILDER_API_PASSPHRASE", "pass")
        for name in (
            "PRIVY_APP_ID",
            "PRIVY_APP_SECRET",
            "PRIVY_AUTHORIZATION_KEY",
            "PRIVY_OWNER_QUORUM_ID",
        ):
            monkeypatch.delenv(name, raising=False)
        registry = _FakeUserWalletRegistry()
        error = await provision_user_wallet(registry, user_id="sb-1")
        assert error is not None and "PRIVY_APP_ID" in error
        assert registry.writes == []

    @pytest.mark.asyncio
    async def test_no_builder_key_refuses_before_calling_privy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_ready(monkeypatch)
        monkeypatch.delenv("POLYMARKET_BUILDER_API_SECRET", raising=False)
        client = _FakePrivyClient()
        _patch_privy(monkeypatch, client)
        registry = _FakeUserWalletRegistry()
        error = await provision_user_wallet(registry, user_id="sb-1")
        assert error is not None and "BUILDER_API_KEY" in error
        assert client.create_calls == []

    @pytest.mark.asyncio
    async def test_a_deployment_failure_leaves_no_deposit_wallet_address(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The handles stay recorded so a retry reuses the same Privy wallet
        # instead of colliding on external_id, but wallet_address stays empty so
        # nothing treats the wallet as fundable.
        _privy_ready(monkeypatch)
        _patch_privy(monkeypatch, _FakePrivyClient())
        _patch_deploy(monkeypatch, None)
        registry = _FakeUserWalletRegistry()
        error = await provision_user_wallet(registry, user_id="sb-1")
        assert error is not None and "Deposit Wallet" in error
        assert registry.row["wallet_address"] == ""
        assert registry.row["privy_wallet_id"] == "priv-wallet-1"

    @pytest.mark.asyncio
    async def test_a_wallet_with_no_address_is_reported_not_stored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_ready(monkeypatch)
        _patch_privy(monkeypatch, _FakePrivyClient(created={"id": "w1"}))
        registry = _FakeUserWalletRegistry()
        error = await provision_user_wallet(registry, user_id="sb-1")
        assert error is not None and "no id or address" in error
        assert registry.writes == []

    @pytest.mark.asyncio
    async def test_a_second_agent_gets_no_wallet_of_its_own(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The wallet is the USER's. Agent two through N reuse agent one's.

        ``user_wallets.user_id`` is the primary key, so a second row is
        impossible at the database — but provisioning runs once per agent that
        goes live, and it is this function that has to decline to mint a second
        wallet. The signature carries no agent_id at all, which is the other
        half of the guarantee: there is nothing here to key a per-agent wallet
        on.
        """
        import inspect

        assert "agent_id" not in inspect.signature(provision_user_wallet).parameters

        _privy_ready(monkeypatch)
        client = _FakePrivyClient()
        _patch_privy(monkeypatch, client)
        _patch_deploy(monkeypatch, DEPOSIT_WALLET)
        registry = _FakeUserWalletRegistry()

        # Agent one goes live: one wallet is created for the user.
        assert await provision_user_wallet(registry, user_id="sb-1") is None
        first_address = registry.row["wallet_address"]
        assert first_address == DEPOSIT_WALLET
        assert len(client.create_calls) == 1

        # Agents two and three go live on the same user.
        assert await provision_user_wallet(registry, user_id="sb-1") is None
        assert await provision_user_wallet(registry, user_id="sb-1") is None

        # Privy was never asked for another wallet, and the address every agent
        # mirrors onto its own row is still the first one.
        assert len(client.create_calls) == 1
        assert registry.row["wallet_address"] == first_address


class TestProvisionTreasuryAccounts:
    @pytest.mark.asyncio
    async def test_the_one_account_is_provisioned_and_nothing_is_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_ready(monkeypatch)
        client = _FakePrivyClient()
        _patch_privy(monkeypatch, client)
        _patch_deploy(monkeypatch, DEPOSIT_WALLET)
        registry = _FakeUserWalletRegistry()

        errors = await provision_treasury_accounts(registry, user_id="sb-1")

        assert errors == {}
        assert client.create_calls == [{"owner_id": "quorum-1", "external_id": "sb-1"}]
        assert registry.row["wallet_address"] == DEPOSIT_WALLET

    @pytest.mark.asyncio
    async def test_a_second_call_creates_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _privy_ready(monkeypatch)
        client = _FakePrivyClient()
        _patch_privy(monkeypatch, client)
        _patch_deploy(monkeypatch, DEPOSIT_WALLET)
        registry = _FakeUserWalletRegistry()

        await provision_treasury_accounts(registry, user_id="sb-1")
        errors = await provision_treasury_accounts(registry, user_id="sb-1")

        assert (errors, len(client.create_calls)) == ({}, 1)

    @pytest.mark.asyncio
    async def test_a_privy_failure_is_reported_under_polymarket_and_writes_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from clients.privy import PrivyError

        _privy_ready(monkeypatch)
        client = _FakePrivyClient(error=PrivyError("privy is down"))
        _patch_privy(monkeypatch, client)
        registry = _FakeUserWalletRegistry()

        errors = await provision_treasury_accounts(registry, user_id="sb-1")

        assert set(errors) == {"polymarket"}
        assert "privy is down" in errors["polymarket"]
        assert registry.writes == []

    @pytest.mark.asyncio
    async def test_a_missing_builder_key_is_reported_under_polymarket(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_ready(monkeypatch)
        monkeypatch.delenv("POLYMARKET_BUILDER_API_SECRET", raising=False)
        client = _FakePrivyClient()
        _patch_privy(monkeypatch, client)
        registry = _FakeUserWalletRegistry()

        errors = await provision_treasury_accounts(registry, user_id="sb-1")

        assert set(errors) == {"polymarket"}
        assert client.create_calls == []
