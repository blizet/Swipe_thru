"""The gates that stand between a decision and a real order.

Every one of these is re-checked on each order, cancel, and redeem rather than
once at startup, because a kill switch or a pause has to take effect on the very
next call. The tests deliberately stop before any gateway is constructed — if a
gate leaks, the failure here is a missing exception, not a network call.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from decimal import Decimal

import pytest
from eth_utils.address import to_checksum_address

from trading.book import BookQuote
from trading.config import (
    ConfigError,
    builder_api_key,
    order_intent_ttl_s,
    privy_config,
    session_shard_count,
    session_ttl_s,
)
from trading.signers import WalletUnavailableError
from trading.domain.models import (
    KillSwitchActiveError,
    OrderExpiredError,
    OrderRequest,
)
from trading.pricing import SlippageExceededError
from trading.execution_errors import OperationBlocked
from trading.service import TradingBlocked, TradingService

ADDRESS = to_checksum_address("0x" + "1a" * 20)


def _privy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIVY_APP_ID", "app-1")
    monkeypatch.setenv("PRIVY_APP_SECRET", "SECRET-VALUE")
    monkeypatch.setenv("PRIVY_AUTHORIZATION_KEY", "AUTH-KEY-VALUE")
    monkeypatch.setenv("PRIVY_OWNER_QUORUM_ID", "quorum-1")


@dataclass
class _Policy:
    starting_capital_usd: float = 1000.0
    max_stake_fraction: float = 0.10


@dataclass
class _Config:
    agent_id: str = "a1"
    user_id: str = "u1"
    trading_mode: str = "live"
    trading_paused: bool = False
    wallet_address: str = ""
    scoring_policy: _Policy = field(default_factory=_Policy)


@pytest.fixture()
def armed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_ENV", "live")
    monkeypatch.delenv("TRADING_KILL_SWITCH", raising=False)
    monkeypatch.delenv("TRADING_MAX_SLIPPAGE_BPS", raising=False)


@pytest.fixture()
def service() -> TradingService:
    return TradingService(registry=object())


def _may_trade(service: TradingService, config: _Config, stake: float | None = 50.0):
    return service._assert_agent_may_trade(config, stake_usd=stake)


class TestBothGatesRequired:
    def test_an_armed_deployment_and_a_live_agent_passes(
        self, armed: None, service: TradingService
    ) -> None:
        assert _may_trade(service, _Config()) is None

    def test_a_paper_agent_is_refused_on_an_armed_deployment(
        self, armed: None, service: TradingService
    ) -> None:
        with pytest.raises(TradingBlocked, match="not in live mode"):
            _may_trade(service, _Config(trading_mode="paper"))

    def test_a_live_agent_is_refused_on_an_unarmed_deployment(
        self, monkeypatch: pytest.MonkeyPatch, service: TradingService
    ) -> None:
        monkeypatch.delenv("TRADING_ENV", raising=False)
        with pytest.raises(ConfigError, match="not armed"):
            _may_trade(service, _Config())

    @pytest.mark.parametrize("value", ["", "paper", "true", "1", "livee"])
    def test_only_trading_env_live_arms_a_deployment(
        self,
        armed: None,
        service: TradingService,
        monkeypatch: pytest.MonkeyPatch,
        value: str,
    ) -> None:
        monkeypatch.setenv("TRADING_ENV", value)
        with pytest.raises(ConfigError):
            _may_trade(service, _Config())

    def test_the_retired_confirmation_variables_no_longer_matter(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ENABLE_LIVE_TRADING and LIVE_CONFIRMATION used to be required as well.
        # A deployment that still sets them to "off" values is now armed by
        # TRADING_ENV=live alone; TRADING_KILL_SWITCH is the separate emergency stop.
        monkeypatch.setenv("ENABLE_LIVE_TRADING", "false")
        monkeypatch.setenv("LIVE_CONFIRMATION", "")
        assert _may_trade(service, _Config()) is None

    def test_a_paused_agent_is_refused(
        self, armed: None, service: TradingService
    ) -> None:
        with pytest.raises(TradingBlocked, match="paused"):
            _may_trade(service, _Config(trading_paused=True))

    def test_the_kill_switch_beats_everything(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRADING_KILL_SWITCH", "true")
        with pytest.raises(KillSwitchActiveError):
            _may_trade(service, _Config())


class TestCapitalCaps:
    def test_a_stake_within_the_cap_passes(
        self, armed: None, service: TradingService
    ) -> None:
        assert _may_trade(service, _Config(), stake=100.0) is None

    def test_a_stake_over_the_fraction_is_refused(
        self, armed: None, service: TradingService
    ) -> None:
        with pytest.raises(OperationBlocked, match="exceeds cap"):
            _may_trade(service, _Config(), stake=100.01)

    def test_an_unenforceable_policy_is_refused_rather_than_ignored(
        self, armed: None, service: TradingService
    ) -> None:
        config = _Config(scoring_policy=_Policy(starting_capital_usd=0, max_stake_fraction=0))
        with pytest.raises(TradingBlocked, match="no enforceable capital cap"):
            _may_trade(service, config, stake=1.0)

    def test_a_cancel_carries_no_stake_and_skips_the_cap(
        self, armed: None, service: TradingService
    ) -> None:
        config = _Config(scoring_policy=_Policy(starting_capital_usd=0, max_stake_fraction=0))
        assert _may_trade(service, config, stake=None) is None


class TestPreTradeBookGate:
    """A taker order has no limit price, so the book is the only bound."""

    async def _check(
        self,
        service: TradingService,
        request: OrderRequest,
        quote: BookQuote | None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def _quote(**_kw) -> BookQuote | None:
            return quote

        monkeypatch.setattr(service, "book_quote", _quote)
        await service._assert_book_within_policy(request)

    def _taker(self, **kw) -> OrderRequest:
        return OrderRequest(
            token_id="t1",
            side="BUY",
            size=Decimal("100"),
            order_type="FAK",
            **kw,
        )

    @pytest.mark.asyncio
    async def test_a_limit_order_needs_no_book(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        request = OrderRequest(
            token_id="t1", side="BUY", size=Decimal("100"), price=Decimal("0.5")
        )
        assert await self._check(service, request, None, monkeypatch) is None

    @pytest.mark.asyncio
    async def test_an_unreadable_book_refuses_the_taker_order(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(TradingBlocked, match="without an order book"):
            await self._check(service, self._taker(), None, monkeypatch)

    @pytest.mark.asyncio
    async def test_thin_depth_refuses_the_taker_order(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        quote = BookQuote(
            vwap=Decimal("0.50"),
            fillable_size=Decimal("20"),
            best_price=Decimal("0.50"),
            requested_size=Decimal("100"),
        )
        with pytest.raises(OperationBlocked, match="holds only"):
            await self._check(service, self._taker(), quote, monkeypatch)

    @pytest.mark.asyncio
    async def test_an_expensive_walk_refuses_the_taker_order(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        quote = BookQuote(
            vwap=Decimal("0.60"),
            fillable_size=Decimal("100"),
            best_price=Decimal("0.50"),
            requested_size=Decimal("100"),
        )
        with pytest.raises(SlippageExceededError):
            await self._check(
                service, self._taker(price=Decimal("0.50")), quote, monkeypatch
            )

    @pytest.mark.asyncio
    async def test_an_acceptable_walk_passes(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        quote = BookQuote(
            vwap=Decimal("0.505"),
            fillable_size=Decimal("100"),
            best_price=Decimal("0.50"),
            requested_size=Decimal("100"),
        )
        assert (
            await self._check(
                service, self._taker(price=Decimal("0.50")), quote, monkeypatch
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_no_reference_price_means_depth_only(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        quote = BookQuote(
            vwap=Decimal("0.99"),
            fillable_size=Decimal("100"),
            best_price=Decimal("0.99"),
            requested_size=Decimal("100"),
        )
        assert await self._check(service, self._taker(), quote, monkeypatch) is None


class TestBuilderApiKeyConfig:
    def test_unset_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("POLYMARKET_BUILDER_API_KEY", raising=False)
        monkeypatch.delenv("POLYMARKET_BUILDER_API_SECRET", raising=False)
        monkeypatch.delenv("POLYMARKET_BUILDER_API_PASSPHRASE", raising=False)
        assert builder_api_key() is None

    @pytest.mark.parametrize(
        "present",
        [
            ("POLYMARKET_BUILDER_API_KEY",),
            ("POLYMARKET_BUILDER_API_KEY", "POLYMARKET_BUILDER_API_SECRET"),
            ("POLYMARKET_BUILDER_API_SECRET", "POLYMARKET_BUILDER_API_PASSPHRASE"),
        ],
    )
    def test_a_partial_set_is_treated_as_unset(
        self, monkeypatch: pytest.MonkeyPatch, present: tuple[str, ...]
    ) -> None:
        for name in (
            "POLYMARKET_BUILDER_API_KEY",
            "POLYMARKET_BUILDER_API_SECRET",
            "POLYMARKET_BUILDER_API_PASSPHRASE",
        ):
            if name in present:
                monkeypatch.setenv(name, "x")
            else:
                monkeypatch.delenv(name, raising=False)
        assert builder_api_key() is None

    def test_a_full_set_returns_a_builder_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("POLYMARKET_BUILDER_API_KEY", "key-1")
        monkeypatch.setenv("POLYMARKET_BUILDER_API_SECRET", "secret-1")
        monkeypatch.setenv("POLYMARKET_BUILDER_API_PASSPHRASE", "pass-1")
        result = builder_api_key()
        assert result is not None
        assert result.key == "key-1"
        assert result.secret == "secret-1"
        assert result.passphrase == "pass-1"


class TestGatewayRequiresBuilderKey:
    """Every agent wallet is a Deposit Wallet; there is no EOA fallback.

    Regression: the client used to be constructed with no ``api_key`` at all,
    so a missing Builder API key surfaced as a raw SDK ``UserInputError`` deep
    inside wallet deployment or the first order's allowance-recovery approval —
    never as a clear, immediate refusal.

    Driven through ``_run_on_session`` rather than the key read alone, because
    the guarantee is about *ordering*: the refusal has to land before the
    registry is read, a signer is built, or anything is dispatched to a session
    shard. A registry of ``object()`` and an action that raises are what prove
    it.
    """

    @pytest.mark.asyncio
    async def test_a_missing_builder_key_refuses_before_touching_the_registry(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("POLYMARKET_BUILDER_API_KEY", raising=False)
        monkeypatch.delenv("POLYMARKET_BUILDER_API_SECRET", raising=False)
        monkeypatch.delenv("POLYMARKET_BUILDER_API_PASSPHRASE", raising=False)

        async def _never(_gateway):  # pragma: no cover - must not be reached
            raise AssertionError("dispatched despite a missing Builder key")

        with pytest.raises(ConfigError, match="BUILDER_API_KEY"):
            await service._run_on_session(_Config(), _never)

    @pytest.mark.asyncio
    async def test_a_partially_set_builder_key_is_treated_as_unset(
        self, armed: None, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("POLYMARKET_BUILDER_API_KEY", "key")
        monkeypatch.delenv("POLYMARKET_BUILDER_API_SECRET", raising=False)
        monkeypatch.delenv("POLYMARKET_BUILDER_API_PASSPHRASE", raising=False)

        async def _never(_gateway):  # pragma: no cover - must not be reached
            raise AssertionError("dispatched despite a partial Builder key")

        with pytest.raises(ConfigError, match="BUILDER_API_KEY"):
            await service._run_on_session(_Config(), _never)


class TestSignerSelection:
    """Tier-0: whether this process can sign at all, and for whom.

    Replaces the AWS KMS credential-custody tests. There is no ciphertext and no
    decryption any more — the key lives in Privy's TEE — so the invariants that
    matter moved from "can we round-trip a ciphertext" to "do we fail closed
    when there is no wallet, and do we never fall back to a local key".
    """

    def _service(self, wallet: dict | None) -> TradingService:
        class _Registry:
            user_id = "sb-user-1"

            def load_user_wallet(self):
                return dict(wallet) if wallet else None

            def record_credential_access(self, agent_id, *, reason):
                self.audited = reason

        service = TradingService.__new__(TradingService)
        service._registry = _Registry()
        return service

    def test_no_privy_config_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in (
            "PRIVY_APP_ID",
            "PRIVY_APP_SECRET",
            "PRIVY_AUTHORIZATION_KEY",
            "PRIVY_OWNER_QUORUM_ID",
        ):
            monkeypatch.delenv(name, raising=False)
        service = self._service({"privy_wallet_id": "w1", "signer_address": ADDRESS})
        with pytest.raises(ConfigError, match="PRIVY_APP_ID"):
            service._signer_for(_Config())

    def test_an_owner_with_no_wallet_cannot_sign(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_env(monkeypatch)
        with pytest.raises(WalletUnavailableError, match="no provisioned"):
            self._service(None)._signer_for(_Config())

    def test_a_half_provisioned_wallet_cannot_sign(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A wallet id with no signer address means provisioning died between the
        # two writes. Signing would then assert recovery against an empty
        # address, so refuse earlier and louder.
        _privy_env(monkeypatch)
        service = self._service({"privy_wallet_id": "w1", "signer_address": ""})
        with pytest.raises(WalletUnavailableError):
            service._signer_for(_Config())

    def test_a_provisioned_wallet_yields_a_privy_signer_and_an_audit_row(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _privy_env(monkeypatch)
        service = self._service({"privy_wallet_id": "w1", "signer_address": ADDRESS})
        signer = service._signer_for(_Config())
        assert type(signer).__name__ == "PrivySigner"
        assert signer.address == ADDRESS
        # Constructing a signer is the moment this process gains the power to
        # move the owner's funds, so it is audited like the old key decrypt was.
        assert service._registry.audited == "trading_service.privy_sign"

    def test_there_is_no_local_key_fallback(self) -> None:
        # The whole point of Privy is that no raw key exists here. A fallback
        # would quietly reintroduce one.
        import trading.service as service_module

        assert not hasattr(service_module.TradingService, "_load_private_key")


class TestPooledSignerLifetime:
    """Tier 3: service, signer and adapter with the SDK as the I/O boundary."""

    @pytest.fixture(autouse=True)
    def pool(self, monkeypatch):
        from trading import session

        session.shutdown()
        _privy_env(monkeypatch)
        monkeypatch.setenv("POLYMARKET_BUILDER_API_KEY", "key")
        monkeypatch.setenv("POLYMARKET_BUILDER_API_SECRET", "secret")
        monkeypatch.setenv("POLYMARKET_BUILDER_API_PASSPHRASE", "phrase")
        monkeypatch.setenv("TRADING_SESSION_TTL_S", "300")
        yield
        session.shutdown()

    def _service(self, monkeypatch, failure=""):
        from trading.clients import polymarket_adapter

        clients, signers = [], []

        class Registry:
            user_id = "u1"
            wallet = {"privy_wallet_id": "w1", "signer_address": ADDRESS}

            def __init__(self):
                self.audits = []
                self.reads = 0

            def load_user_wallet(self):
                self.reads += 1
                return dict(self.wallet)

            def record_credential_access(self, agent_id, *, reason):
                self.audits.append((agent_id, reason))

        class Secure:
            wallet = "deposit-address"
            closed = False

            async def __aenter__(self):
                if failure in {"enter", "enter_exit"}:
                    raise RuntimeError("SDK enter failed")
                return self

            async def __aexit__(self, *_exc):
                self.closed = True
                if failure in {"exit", "enter_exit"}:
                    raise RuntimeError("SDK exit failed")

        async def create(*, private_key, wallet, api_key, environment=None):
            signers.append(polymarket_adapter._SIGNERS[private_key])
            if failure == "create":
                raise RuntimeError("SDK create failed")
            client = Secure()
            clients.append(client)
            return client

        monkeypatch.setattr("polymarket.AsyncSecureClient.create", create)
        return TradingService(Registry()), clients, signers

    async def _wallet(self, gateway):
        return gateway._trader.wallet_address

    @pytest.mark.asyncio
    @pytest.mark.parametrize("snapshot", [False, True])
    async def test_a_warm_session_does_not_reconstruct_and_audit_a_discarded_signer(
        self, monkeypatch, armed, snapshot
    ) -> None:
        from trading import session
        from trading.service import _WalletState

        service, clients, signers = self._service(monkeypatch)
        state = _WalletState(wallet=service._registry.wallet) if snapshot else None
        for _ in range(2):
            assert await service._run_on_session(_Config(), self._wallet, state=state) == "deposit-address"
        assert service._registry.reads == (0 if snapshot else 2)
        assert service._registry.audits == [("a1", "trading_service.privy_sign")]
        assert len(signers) == len(clients) == 1
        assert signers[0]._client._reuse_connections is True
        session.shutdown()
        assert clients[0].closed is True
        assert signers[0]._client._closed is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", ["config", "wallet"])
    async def test_a_warm_session_does_not_bypass_current_signing_validation(
        self, monkeypatch, armed, missing
    ) -> None:
        service, clients, signers = self._service(monkeypatch)
        assert await service._run_on_session(_Config(), self._wallet) == "deposit-address"
        if missing == "config":
            monkeypatch.delenv("PRIVY_APP_ID")
            error = ConfigError
        else:
            service._registry.wallet = {}
            error = WalletUnavailableError
        with pytest.raises(error):
            await service._run_on_session(_Config(), self._wallet)
        assert len(clients) == len(signers) == 1
        assert len(service._registry.audits) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["create", "enter", "exit", "enter_exit"])
    async def test_an_sdk_lifecycle_failure_does_not_leak_the_privy_client(
        self, monkeypatch, armed, failure
    ) -> None:
        from trading import session
        from trading.clients import polymarket_adapter

        service, clients, signers = self._service(monkeypatch, failure=failure)
        if failure == "exit":
            assert await service._run_on_session(_Config(), self._wallet) == "deposit-address"
            session.shutdown()
        else:
            with pytest.raises(RuntimeError, match=f"SDK {failure.split('_')[0]} failed"):
                await service._run_on_session(_Config(), self._wallet)
        assert len(signers) == 1
        assert signers[0]._client._closed is True
        assert not polymarket_adapter._SIGNERS
        assert session.pooled_wallet_count() == 0
        if clients:
            assert clients[0].closed is True


class TestPrivyConfig:
    """Tier-0: the credentials that decide whether a key leaves this process.

    All four or nothing. A partial set that returned a usable object would send
    a request Privy answers with a 401 naming nothing; failing closed here names
    the missing variable instead.
    """

    _VARS = (
        "PRIVY_APP_ID",
        "PRIVY_APP_SECRET",
        "PRIVY_AUTHORIZATION_KEY",
        "PRIVY_OWNER_QUORUM_ID",
    )

    def _set_all(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRIVY_APP_ID", "app-1")
        monkeypatch.setenv("PRIVY_APP_SECRET", "SECRET-VALUE")
        monkeypatch.setenv("PRIVY_AUTHORIZATION_KEY", "AUTH-KEY-VALUE")
        monkeypatch.setenv("PRIVY_OWNER_QUORUM_ID", "quorum-1")

    def test_all_four_present_yields_the_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._set_all(monkeypatch)
        config = privy_config()
        assert config is not None
        assert config.app_id == "app-1"
        assert config.owner_quorum_id == "quorum-1"

    @pytest.mark.parametrize("missing", _VARS)
    def test_any_one_missing_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, missing: str
    ) -> None:
        self._set_all(monkeypatch)
        monkeypatch.delenv(missing, raising=False)
        assert privy_config() is None

    def test_repr_never_echoes_the_secret_or_the_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._set_all(monkeypatch)
        rendered = repr(privy_config())
        assert "SECRET-VALUE" not in rendered
        assert "AUTH-KEY-VALUE" not in rendered


class TestSharedWalletGates:
    """One wallet, several agents — the gates that keep them from colliding.

    Both degrade to "allow" when the registry predates user wallets, because a
    sandbox-side registry has neither method and refusing there would break
    paper trading rather than protect anything.
    """

    def _service(self, registry):
        service = TradingService.__new__(TradingService)
        service._registry = registry
        return service

    def test_a_market_another_live_agent_holds_is_refused(self) -> None:
        from trading.domain.models import OrderRequest

        class _Registry:
            user_id = "sb-user-1"

            def list_agents(self):
                other = _Config()
                other.agent_id = "other"
                other.trading_mode = "live"
                other.trading_paused = False
                other.name = "Atlas"
                return [other]

            def list_simulated_positions(self, *, agent_id="", status=""):
                class _Row:
                    agent_id = "other"
                    condition_id = "0xCOND"

                return [_Row()]

            def load_user_wallet(self):
                return None

        request = OrderRequest(
            token_id="t1", condition_id="0xcond", side="BUY", size=1, price=0.5
        )
        with pytest.raises(OperationBlocked, match="Atlas"):
            self._service(_Registry())._assert_market_not_claimed(_Config(), request)

    def test_a_sell_is_never_blocked_by_the_claim(self) -> None:
        # A sell is an exit. Blocking it would trap the agent in the position it
        # is trying to leave.
        from trading.domain.models import OrderRequest

        class _Registry:
            user_id = "sb-user-1"

            def list_agents(self):  # pragma: no cover - must not be consulted
                raise AssertionError("a sell must not scan for claims")

        request = OrderRequest(
            token_id="t1", condition_id="0xcond", side="SELL", size=1, price=0.5
        )
        assert (
            self._service(_Registry())._assert_market_not_claimed(_Config(), request)
            is None
        )

    def test_a_registry_without_user_wallets_does_not_block_trading(self) -> None:
        class _Registry:
            user_id = "sb-user-1"

        service = self._service(_Registry())
        assert service._assert_stake_fits_shared_wallet(_Config(), stake_usd=10.0) is None


class TestSessionTuning:
    """Tier-0: how much of the control plane can be signing at once.

    Every signature is a blocking synchronous call, so a shard signs one order
    at a time and this number is how many owners can have an order in flight.
    Both are clamped rather than trusted: a zero would leave nothing to
    dispatch to, and a garbage value must not take live trading down.
    """

    def test_the_shard_count_defaults_to_four(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("TRADING_SESSION_SHARDS", raising=False)
        assert session_shard_count() == 4

    def test_a_zero_shard_count_is_floored_to_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRADING_SESSION_SHARDS", "0")
        assert session_shard_count() == 1

    def test_an_absurd_shard_count_is_capped_at_thirty_two(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRADING_SESSION_SHARDS", "5000")
        assert session_shard_count() == 32

    def test_an_unparseable_shard_count_falls_back_to_the_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRADING_SESSION_SHARDS", "four")
        assert session_shard_count() == 4

    def test_the_session_ttl_defaults_to_five_minutes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("TRADING_SESSION_TTL_S", raising=False)
        assert session_ttl_s() == 300.0

    def test_a_zero_ttl_is_honoured_so_every_order_rebuilds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Not floored: rebuilding per order is the pre-pooling behaviour, and
        # keeping it reachable is the escape hatch if pooling ever misbehaves
        # against a live venue.
        monkeypatch.setenv("TRADING_SESSION_TTL_S", "0")
        assert session_ttl_s() == 0.0


class TestReservationWiring:
    """When an order's notional is held, and when it is let go.

    A deterministic interleaving of two orders is not schedulable here — the
    loop runs each continuation to its next await, so the double-reserve this
    guards against cannot be reproduced on demand. What *is* pinnable is the
    ordering that makes it impossible: the hold exists before the venue sees
    the order, and ``assert_stake_fits_pool`` reads holds live rather than from
    the snapshot (``test_allocation.py``). Those two together are the
    guarantee; a test that staged the race would only be asserting the
    scheduler's mood.
    """

    def _service(self, monkeypatch: pytest.MonkeyPatch, *, status, seen: list):
        from trading.allocation import WalletExposure, in_flight_usd
        from trading.service import _WalletState

        class _Registry:
            user_id = "sb-user-1"

            def list_agents(self):
                return []

        service = TradingService.__new__(TradingService)
        service._registry = _Registry()
        service._public = None

        monkeypatch.setattr(
            TradingService,
            "_read_wallet_state",
            lambda _self: _WalletState(
                address=ADDRESS, balance_usd=1000.0, exposure=WalletExposure()
            ),
        )

        async def _book(_self, _request):
            await asyncio.sleep(0)

        monkeypatch.setattr(TradingService, "_assert_book_within_policy", _book)

        class _Record:
            fill_price = None
            exchange_order_id = "x1"

        _Record.status = status

        async def _submit(_self, _config, _action, **_kw):
            seen.append(in_flight_usd("sb-user-1"))
            return _Record()

        monkeypatch.setattr(TradingService, "_run_on_session", _submit)
        return service

    @pytest.mark.asyncio
    async def test_the_notional_is_already_held_when_the_venue_sees_the_order(
        self, armed: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Reserve-then-submit, never the reverse. Polymarket sizes the next
        # order against the whole wallet minus everything resting, so a hold
        # taken after submission leaves a window where another of this owner's
        # agents can be told there is money that is already spoken for.
        from trading.allocation import clear_reservations
        from trading.domain.order_state import OrderStatus

        clear_reservations()
        seen: list[float] = []
        service = self._service(monkeypatch, status=OrderStatus.LIVE, seen=seen)
        request = OrderRequest(
            token_id="t1", condition_id="0xcond", side="BUY", size=1, price=0.5
        )
        await service.execute_order(_Config(), request, stake_usd=40.0)
        clear_reservations()
        assert seen == [40.0]

    @pytest.mark.asyncio
    async def test_a_sell_takes_no_hold(
        self, armed: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A SELL of shares already owned returns pUSD rather than claiming it,
        # so the sell paths pass stake_usd=None. The wrong behavior: a GTC
        # target sell reserved its position's stake, and because a GTC order
        # rests, that hold was never released and never superseded by a row —
        # it keyed on "tgt_", while the row kept the entry's "buy_" key.
        from trading.allocation import clear_reservations, in_flight_usd
        from trading.domain.order_state import OrderStatus

        clear_reservations()
        seen: list[float] = []
        service = self._service(monkeypatch, status=OrderStatus.LIVE, seen=seen)
        request = OrderRequest(
            token_id="t1", condition_id="0xcond", side="SELL", size=1, price=0.5
        )
        await service.execute_order(_Config(), request, stake_usd=None)
        held = in_flight_usd("sb-user-1")
        clear_reservations()
        assert seen == [0.0]
        assert held == 0.0

    @pytest.mark.asyncio
    async def test_a_resting_order_keeps_its_hold_after_submission(
        self, armed: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from trading.allocation import clear_reservations, in_flight_usd
        from trading.domain.order_state import OrderStatus

        clear_reservations()
        service = self._service(monkeypatch, status=OrderStatus.LIVE, seen=[])
        request = OrderRequest(
            token_id="t1", condition_id="0xcond", side="BUY", size=1, price=0.5
        )
        await service.execute_order(_Config(), request, stake_usd=40.0)
        held = in_flight_usd("sb-user-1")
        clear_reservations()
        assert held == 40.0

    @pytest.mark.asyncio
    async def test_a_terminal_order_releases_its_hold(
        self, armed: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Filled capital is real spend the balance already reflects, so holding
        # it too would charge the owner twice.
        from trading.allocation import clear_reservations, in_flight_usd
        from trading.domain.order_state import OrderStatus

        clear_reservations()
        service = self._service(monkeypatch, status=OrderStatus.MATCHED, seen=[])
        request = OrderRequest(
            token_id="t1", condition_id="0xcond", side="BUY", size=1, price=0.5
        )
        await service.execute_order(_Config(), request, stake_usd=40.0)
        held = in_flight_usd("sb-user-1")
        clear_reservations()
        assert held == 0.0

    @pytest.mark.asyncio
    async def test_a_lost_submission_answer_does_not_release_its_hold(
        self, armed: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from trading.allocation import clear_reservations, in_flight_usd
        from trading.domain.order_state import OrderStatus

        clear_reservations()
        service = self._service(monkeypatch, status=OrderStatus.LIVE, seen=[])

        async def _boom(_self, _config, _action, **_kw):
            raise RuntimeError("venue unreachable")

        monkeypatch.setattr(TradingService, "_run_on_session", _boom)
        request = OrderRequest(
            token_id="t1", condition_id="0xcond", side="BUY", size=1, price=0.5
        )
        with pytest.raises(RuntimeError, match="venue unreachable"):
            await service.execute_order(_Config(), request, stake_usd=40.0)
        held = in_flight_usd("sb-user-1")
        clear_reservations()
        assert held == 40.0


class TestOrderIntentExpiry:
    """Tier-0: the deadline the sandbox stamps on every order intent.

    An intent that could not be submitted inside its window would execute at a
    price the agent never saw, so it dies here — first, before any other gate
    spends anything on an order that is already dead.
    """

    def _request(self, expires_at: int | None) -> OrderRequest:
        return OrderRequest(
            token_id="t1",
            condition_id="0xcond",
            side="BUY",
            size=Decimal("1"),
            price=Decimal("0.5"),
            expires_at=expires_at,
        )

    def test_an_expired_intent_is_refused(self, service: TradingService) -> None:
        with pytest.raises(OrderExpiredError):
            service._assert_intent_fresh(self._request(int(time.time()) - 1))

    def test_a_fresh_intent_passes(self, service: TradingService) -> None:
        assert service._assert_intent_fresh(self._request(int(time.time()) + 60)) is None

    def test_an_undated_intent_stays_valid(self, service: TradingService) -> None:
        # A control-plane-local caller never dates its intents.
        assert service._assert_intent_fresh(self._request(None)) is None

    @pytest.mark.asyncio
    async def test_a_stale_intent_dies_before_the_arming_gate(
        self, service: TradingService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No arming fixture: if the deadline were checked after ``_assert_armed``
        # this would raise ConfigError instead, and every refusal of a stale
        # order would look like a disarmed deployment.
        monkeypatch.delenv("TRADING_ENV", raising=False)
        with pytest.raises(OrderExpiredError):
            await service.execute_order(
                _Config(), self._request(int(time.time()) - 1), stake_usd=50.0
            )


class TestOrderIntentTtl:
    """Tier-0: the window an intent gets, clamped rather than trusted."""

    def test_the_ttl_defaults_to_two_minutes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ORDER_INTENT_TTL_S", raising=False)
        assert order_intent_ttl_s() == 120.0

    def test_a_tiny_ttl_is_floored_at_five_seconds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ORDER_INTENT_TTL_S", "0")
        assert order_intent_ttl_s() == 5.0

    def test_an_absurd_ttl_is_capped_at_one_hour(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ORDER_INTENT_TTL_S", "999999")
        assert order_intent_ttl_s() == 3600.0

    def test_an_unparseable_ttl_falls_back_to_the_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ORDER_INTENT_TTL_S", "soon")
        assert order_intent_ttl_s() == 120.0


def test_a_user_with_no_wallet_is_refused_after_one_registry_read(monkeypatch) -> None:
    """No row means no wallet. The refusal must not read the registry a second time on the event loop."""
    import asyncio
    from types import SimpleNamespace

    from trading.execution_errors import WalletUnavailableError
    from trading.service import TradingService

    for name, value in {
        "POLYMARKET_BUILDER_API_KEY": "k", "POLYMARKET_BUILDER_API_SECRET": "c2VjcmV0",
        "POLYMARKET_BUILDER_API_PASSPHRASE": "p", "PRIVY_APP_ID": "a", "PRIVY_APP_SECRET": "s",
        "PRIVY_AUTHORIZATION_KEY": "k", "PRIVY_OWNER_QUORUM_ID": "q",
    }.items():
        monkeypatch.setenv(name, value)
    reads: list[int] = []

    def load_user_wallet():
        reads.append(1)
        return None

    registry = SimpleNamespace(user_id="u1", load_user_wallet=load_user_wallet)
    with pytest.raises(WalletUnavailableError):
        asyncio.run(TradingService(registry)._run_on_session(SimpleNamespace(agent_id="a1"), lambda gateway: None))
    assert reads == [1]


def test_an_id_from_a_removed_venue_is_refused_by_name_not_sent_to_polymarket() -> None:
    from trading.execution_errors import OperationBlocked
    from trading.service import _assert_polymarket_id

    _assert_polymarket_id("0x" + "ab" * 32, "market")
    for legacy in ("hyperliquid:7173", "jupiter:mfrggzdf", "limitless:some-market"):
        with pytest.raises(OperationBlocked, match="no longer supported"):
            _assert_polymarket_id(legacy, "market")
