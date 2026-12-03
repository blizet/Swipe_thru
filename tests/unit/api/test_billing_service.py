"""Account-level prepaid CP wallet, Stripe top-ups, and agent lifecycle tests."""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock

import billing.rates as rates
import billing.service as billing
from billing.cp_wallet import (
    InsufficientCpError,
    MemoryCpStore,
    apply_credit,
    apply_debit,
    ensure_onboarding_grant,
    finalize_reservation,
    reserve,
    write_off_negative_balance,
)
from fastapi.testclient import TestClient

import api.server as server
import api.routers.agents as agent_routes
from agents.access import require_agent_access
from api.auth import AuthedUser


class FakeBillingStore:
    def __init__(self) -> None:
        self.profiles: dict[str, dict[str, object]] = {
            "sb-user": {
                "user_id": "sb-user",
                "subscription_status": "none",
                "stripe_customer_id": None,
            }
        }

    def get_by_user_id(self, user_id: str):
        return self.profiles.get(user_id)

    def get_by_stripe_customer_id(self, customer_id: str):
        return next(
            (
                profile
                for profile in self.profiles.values()
                if profile.get("stripe_customer_id") == customer_id
            ),
            None,
        )

    def upsert_subscription_fields(self, user_id: str, **fields):
        profile = self.profiles.setdefault(user_id, {"user_id": user_id})
        profile.update(fields)
        return profile


@dataclass
class FakeConfig:
    agent_id: str
    status: str = "Active"
    billing_paused: bool = False
    pause_reason: str = ""
    paused_from_status: str = ""
    sandbox_status: str = "healthy"

    @property
    def is_active(self) -> bool:
        return self.status == "Active"


class FakeRegistry:
    rows: dict[str, list[FakeConfig]] = {}
    updates: list[tuple[str, str, bool]] = []

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id

    def list_agents(self):
        return self.rows[self.user_id]

    def update(self, config: FakeConfig, *, mirror: bool = True):
        self.updates.append((config.agent_id, config.status, mirror))
        return config


def _subscription(*, status: str = "active") -> dict[str, object]:
    return {
        "id": "sub_123",
        "customer": "cus_123",
        "status": status,
        "cancel_at_period_end": False,
        "current_period_end": 1_800_000_000,
        "items": {"data": [{"price": {"id": "price_99"}}]},
        "metadata": {"conduence_user_id": "sb-user"},
    }


def _seed_wallet(store, user_id: str = "sb-user", *, millicp: int = 500_000):
    """Seed an explicit starting balance.

    Only two tests below are *about* the onboarding grant. The rest just wanted
    "a wallet with some CP in it" and reached for ``ensure_onboarding_grant``,
    which tied ten assertions to a product constant — so raising
    ``ONBOARDING_CP`` broke tests that had nothing to do with onboarding, and
    one of them (the last-CP reserve race) silently stopped testing its own
    invariant because the wallet was no longer near the floor.
    """
    wallet, _row, _inserted = apply_credit(
        store,
        user_id=user_id,
        millicp=int(millicp),
        meter_key="test_seed",
        idempotency_key=f"test-seed:{user_id}:{millicp}",
        lifetime_granted=True,
    )
    return wallet


def _paid_checkout(*, amount_total: int = 500, currency: str = "usd") -> dict[str, object]:
    return {
        "id": "evt_cs_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_1",
                "mode": "payment",
                "payment_status": "paid",
                "amount_total": amount_total,
                "currency": currency,
                "client_reference_id": "sb-user",
                "payment_intent": "pi_1",
                "customer": "cus_123",
                "metadata": {"product": "cp_topup", "conduence_user_id": "sb-user"},
            }
        },
    }


def test_rate_card_literals_use_active_blaxel_pricing() -> None:
    assert rates.ONBOARDING_CP == 20_000
    assert rates.ONBOARDING_MILLICP == 20_000_000
    assert rates.ACCESS_GRANT_CP == 1_000
    assert rates.ACCESS_GRANT_MILLICP == 1_000_000
    assert rates.MONTHLY_ALLOWANCE_CP == 4_000
    assert rates.MONTHLY_ALLOWANCE_MILLICP == 4_000_000
    assert rates.TOPUP_CP == 1_000
    assert rates.TOPUP_MILLICP == 1_000_000
    assert rates.AGENT_FLOOR_CP == 10
    assert rates.AGENT_FLOOR_MILLICP == 10_000
    assert rates.TOPUP_AMOUNT_CENTS == 500
    assert rates.MIN_TOPUP_AMOUNT_CENTS == 500
    assert rates.MAX_TOPUP_AMOUNT_CENTS == 100_000
    assert rates.CP_PER_USD == 200
    assert rates.TOPUP_CURRENCY == "usd"
    assert rates.millicp_for_topup_cents(500) == 1_000_000
    assert rates.millicp_for_topup_cents(800) == 1_600_000
    assert rates.topup_cents_from_usd(8) == 800
    assert rates.WAKE_MILLICP == 0
    assert rates.INCOMING_EVENT_MILLICP == 500
    assert rates.INPUT_TOKENS_PER_CP == 7_000
    assert rates.OUTPUT_TOKENS_PER_CP == 1_000
    assert rates.CACHED_INPUT_TOKENS_PER_CP == 70_000
    assert rates.VOICE_MILLICP_PER_MINUTE == 2_000
    assert rates.millicp_for_pool_slot_seconds(90) == 69
    assert rates.price_for_mcp_memory_seconds(90, 2048)["millicp"] == 252
    assert rates.RATE_CARD_VERSION == "v5"
    assert rates.millicp_for_tokens(input_tokens=7_000) == 1_000
    assert rates.millicp_for_tokens(output_tokens=1_000) == 1_000
    assert rates.millicp_for_tokens(input_tokens=70_000, cache_read_tokens=70_000) == 1_000
    assert rates.WEB_SEARCH_TOOLS == frozenset({"websearch", "web-research"})
    assert "web_search" not in rates.WEB_SEARCH_TOOLS


def test_onboarding_grant_is_exactly_20000_cp_once(monkeypatch) -> None:
    store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)

    wallet = billing.grant_onboarding_cp("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 20_000_000
    assert wallet.lifetime_granted_millicp == 20_000_000

    again = billing.grant_onboarding_cp("sb-user")
    assert again.available_millicp == 20_000_000
    assert len(store.list_ledger("sb-user")) == 1


def test_monthly_allowance_sweep_calls_durable_store(monkeypatch) -> None:
    class Store:
        def rpc_credit_due_monthly_cp_allowances(self):
            return 3

    monkeypatch.setattr(billing, "get_billing_store", lambda: Store())
    assert billing.credit_due_monthly_allowances() == 3
    assert billing._grant_label("monthly-allowance:user:1") == "Monthly credit grant"


def test_onboarding_grant_leaves_an_earlier_grant_untouched(monkeypatch) -> None:
    store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)
    apply_credit(
        store,
        user_id="sb-user",
        millicp=1_000_000,
        meter_key="onboarding_grant",
        idempotency_key="onboarding-grant:sb-user",
        lifetime_granted=True,
    )

    wallet = billing.grant_onboarding_cp("sb-user")
    assert wallet.available_millicp == 1_000_000
    assert wallet.lifetime_granted_millicp == 1_000_000
    assert len(store.list_ledger("sb-user")) == 1


def test_access_grant_adds_1000_cp_once_on_top_of_the_sign_in_grant(monkeypatch) -> None:
    store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)

    billing.grant_onboarding_cp("sb-user")
    wallet = billing.grant_access_cp("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 21_000_000
    assert wallet.lifetime_granted_millicp == 21_000_000

    again = billing.grant_access_cp("sb-user")
    assert again.available_millicp == 21_000_000
    assert sorted(row["meter_key"] for row in store.list_ledger("sb-user")) == [
        "access_grant",
        "onboarding_grant",
    ]


def test_access_grant_does_not_count_when_durable_rpc_fails(monkeypatch) -> None:
    class FailingGrantStore(MemoryCpStore):
        def rpc_record_cp_access_grant(self, **_kwargs):
            raise RuntimeError("record_cp_access_grant unavailable")

    store = FailingGrantStore()
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)

    assert billing.grant_access_cp("sb-user") is None
    assert store.list_ledger("sb-user") == []


def test_onboarding_grant_does_not_count_when_durable_rpc_fails(monkeypatch) -> None:
    class FailingGrantStore(MemoryCpStore):
        def rpc_record_cp_onboarding_grant(self, **_kwargs):
            raise RuntimeError("record_cp_onboarding_grant unavailable")

    store = FailingGrantStore()
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)

    wallet = billing.grant_onboarding_cp("sb-user")
    assert wallet is None
    stored = store.get_wallet("sb-user")
    assert stored is None or stored.available_millicp == 0
    assert store.list_ledger("sb-user") == []


def test_successful_topup_credits_exactly_1000_cp(monkeypatch) -> None:
    profiles = FakeBillingStore()
    store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_billing_store", lambda: profiles)
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    FakeRegistry.rows = {"sb-user": []}

    billing.handle_webhook_event(_paid_checkout())

    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 1_000_000
    payments = store.list_payments("sb-user")
    assert len(payments) == 1
    assert payments[0]["millicp"] == 1_000_000
    assert payments[0]["status"] == "paid"


def test_duplicate_checkout_webhook_does_not_credit_twice(monkeypatch) -> None:
    profiles = FakeBillingStore()
    store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_billing_store", lambda: profiles)
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    FakeRegistry.rows = {"sb-user": []}

    billing.handle_webhook_event(_paid_checkout())
    billing.handle_webhook_event(_paid_checkout())

    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 1_000_000
    assert len(store.list_payments("sb-user")) == 1
    assert len(store.list_ledger("sb-user")) == 1


def test_below_min_or_foreign_currency_refuses_cp_credit(monkeypatch) -> None:
    profiles = FakeBillingStore()
    store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_billing_store", lambda: profiles)
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)

    billing.handle_webhook_event(_paid_checkout(amount_total=499))
    billing.handle_webhook_event(_paid_checkout(currency="eur"))
    billing.handle_webhook_event(_paid_checkout(amount_total=100_001))
    billing.handle_webhook_event(_paid_checkout(amount_total=550))

    assert store.get_wallet("sb-user") is None
    assert store.list_payments("sb-user") == []


def test_eight_dollar_topup_credits_1600_cp_once(monkeypatch) -> None:
    profiles = FakeBillingStore()
    store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_billing_store", lambda: profiles)
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    FakeRegistry.rows = {"sb-user": []}

    billing.handle_webhook_event(_paid_checkout(amount_total=800))
    billing.handle_webhook_event(_paid_checkout(amount_total=800))

    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 1_600_000
    payments = store.list_payments("sb-user")
    assert len(payments) == 1
    assert payments[0]["millicp"] == 1_600_000
    assert payments[0]["amount_cents"] == 800
    assert payments[0]["label"] == "1,600 CP top-up"
    assert len(store.list_ledger("sb-user")) == 1


def test_refund_reverses_topup_cp_without_going_negative(monkeypatch) -> None:
    profiles = FakeBillingStore()
    store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_billing_store", lambda: profiles)
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    FakeRegistry.rows = {"sb-user": []}
    monkeypatch.setenv("BILLING_ENFORCED", "true")

    billing.handle_webhook_event(_paid_checkout())
    billing.handle_webhook_event(
        {
            "id": "evt_ref_1",
            "type": "charge.refunded",
            "data": {
                "object": {
                    "payment_intent": "pi_1",
                    "customer": "cus_123",
                }
            },
        }
    )

    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 0
    statuses = {row["status"] for row in store.list_payments("sb-user")}
    assert "refunded" in statuses


def test_subscription_sync_persists_account_level_state_without_gating(monkeypatch) -> None:
    store = FakeBillingStore()
    monkeypatch.setattr(billing, "get_billing_store", lambda: store)

    profile = billing.sync_from_subscription_object(_subscription())

    assert profile is not None
    assert profile["stripe_customer_id"] == "cus_123"
    assert profile["stripe_subscription_id"] == "sub_123"
    assert profile["subscription_status"] == "active"
    assert profile["subscription_price_id"] == "price_99"


def test_failed_invoice_is_legacy_and_does_not_pause_agents(monkeypatch) -> None:
    store = FakeBillingStore()
    store.profiles["sb-user"]["stripe_customer_id"] = "cus_123"
    FakeRegistry.rows = {"sb-user": [FakeConfig("active")]}
    FakeRegistry.updates = []
    monkeypatch.setattr(billing, "get_billing_store", lambda: store)
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    monkeypatch.setattr(billing, "sync_agent_routes", lambda config: None)
    monkeypatch.setenv("BILLING_ENFORCED", "true")

    billing.handle_webhook_event(
        {
            "type": "invoice.payment_failed",
            "data": {
                "object": {
                    "customer": "cus_123",
                    "subscription": "sub_123",
                }
            },
        }
    )

    assert store.profiles["sb-user"]["subscription_status"] == "past_due"
    assert FakeRegistry.rows["sb-user"][0].status == "Active"
    assert FakeRegistry.rows["sb-user"][0].billing_paused is False


def test_unknown_webhook_is_a_noop(monkeypatch) -> None:
    FakeRegistry.rows = {"sb-user": [FakeConfig("active")]}
    FakeRegistry.updates = []
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    monkeypatch.setattr(billing, "sync_agent_routes", lambda config: None)

    billing.handle_webhook_event({"type": "radar.early_fraud_warning.created", "data": {}})

    assert FakeRegistry.rows["sb-user"][0].status == "Active"
    assert FakeRegistry.updates == []


def test_low_cp_blocks_agent_creation(monkeypatch) -> None:
    async def current_user() -> AuthedUser:
        return AuthedUser(user_id="sb-user", email="trader@example.com")

    deploy = MagicMock(side_effect=AssertionError("deploy_agent must not run"))
    # Phase 2 router split: the agents endpoints resolve these from
    # api.routers.agents.
    monkeypatch.setattr(agent_routes, "config_status", SimpleNamespace(ready=True))
    monkeypatch.setattr(agent_routes, "zep", object())
    monkeypatch.setattr(agent_routes, "deploy_agent", deploy)
    monkeypatch.setattr(billing, "can_run_agent", lambda user_id: False)
    monkeypatch.setenv("BILLING_ENFORCED", "true")
    monkeypatch.setitem(
        server.app.dependency_overrides, server.get_current_user, current_user
    )
    monkeypatch.setitem(server.app.dependency_overrides, require_agent_access, current_user)
    try:
        response = TestClient(server.app).post(
            "/api/agents",
            json={"name": "Blocked"},
        )
    finally:
        server.app.dependency_overrides.pop(server.get_current_user, None)
        server.app.dependency_overrides.pop(require_agent_access, None)

    assert response.status_code == 402
    assert response.json()["action"] == "cp_topup_required"
    deploy.assert_not_called()


def test_agent_creation_does_not_report_deployed_until_provision_completes(
    monkeypatch,
) -> None:
    """POST /api/agents replies deployed only after the lifecycle completes."""
    class Config:
        agent_id = "agent-awaits-provision"
        name = "WaitBot"
        trading_mode = "paper"
        user_prompt = ""
        status = "Testing"

        def to_api_dict(self):
            return {"agent_id": self.agent_id, "status": self.status}

    config = Config()
    registry = SimpleNamespace(has_user_wallet=lambda: True)
    calls: list[str] = []

    async def current_user() -> AuthedUser:
        return AuthedUser(user_id="sb-user", email="trader@example.com")

    def mark_provisioning(_registry, candidate):
        calls.append("mark_testing")
        candidate.status = "Testing"
        return candidate

    async def provision(_registry, candidate):
        calls.append("provision")
        candidate.status = "Active"
        return candidate, None

    monkeypatch.setattr(agent_routes, "config_status", SimpleNamespace(ready=True))
    monkeypatch.setattr(agent_routes, "zep", object())
    monkeypatch.setattr(agent_routes, "AgentRegistry", lambda *_args, **_kwargs: registry)
    monkeypatch.setattr(agent_routes, "deploy_agent", lambda *_args: (config, None))
    monkeypatch.setattr(billing, "can_run_agent", lambda _user_id: True)
    monkeypatch.setattr(billing, "reserve_first_wake", lambda **_kwargs: None)
    monkeypatch.setattr("storage.user_profile_store.ensure_user_profile", lambda _user: None)
    monkeypatch.setattr(
        "agents.lifecycle.mark_agent_provisioning", mark_provisioning
    )
    monkeypatch.setattr(
        "agents.lifecycle.provision_agent_runtime", provision
    )
    monkeypatch.setitem(
        server.app.dependency_overrides, server.get_current_user, current_user
    )
    monkeypatch.setitem(server.app.dependency_overrides, require_agent_access, current_user)
    try:
        response = TestClient(server.app).post("/api/agents", json={"name": "WaitBot"})
    finally:
        server.app.dependency_overrides.pop(server.get_current_user, None)
        server.app.dependency_overrides.pop(require_agent_access, None)

    assert calls == ["mark_testing", "provision"]
    assert response.status_code == 200
    assert response.json()["action"] == "agent_deployed"
    assert response.json()["agent"]["status"] == "Active"


def test_debit_to_zero_pauses_only_this_users_active_agents(monkeypatch) -> None:
    cp_store = MemoryCpStore()
    _seed_wallet(cp_store)
    FakeRegistry.rows = {
        "sb-user": [FakeConfig("mine"), FakeConfig("other-user-should-not-see")],
        "other": [FakeConfig("theirs")],
    }
    FakeRegistry.updates = []
    monkeypatch.setattr(billing, "get_cp_store", lambda: cp_store)
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    monkeypatch.setattr(billing, "sync_agent_routes", lambda config: None)
    monkeypatch.setenv("BILLING_ENFORCED", "true")

    apply_debit(
        cp_store,
        user_id="sb-user",
        millicp=500_000,
        meter_key="wake",
        idempotency_key="wake:evt-1",
        enforce=True,
    )
    wallet = cp_store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 0
    assert billing.maybe_pause_for_balance("sb-user", wallet.available_millicp) == 2
    assert FakeRegistry.rows["sb-user"][0].pause_reason == "low_cp"
    assert FakeRegistry.rows["other"][0].status == "Active"


def test_pause_triggers_only_at_zero_or_negative_balance(monkeypatch) -> None:
    """The 10 CP floor no longer pauses anyone, and the zero/negative hard
    stop does not depend on the enforcement flag."""
    cp_store = MemoryCpStore()
    _seed_wallet(cp_store)
    FakeRegistry.rows = {"sb-user": [FakeConfig("mine")]}
    FakeRegistry.updates = []
    monkeypatch.setattr(billing, "get_cp_store", lambda: cp_store)
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    monkeypatch.setattr(billing, "sync_agent_routes", lambda config: None)
    monkeypatch.delenv("BILLING_ENFORCED", raising=False)
    monkeypatch.delenv("CP_BILLING_ENFORCED", raising=False)

    assert billing.is_billing_enforced() is False
    # 49 CP is fine now — running dry is allowed, hitting zero is not.
    assert billing.maybe_pause_for_balance("sb-user", 49_000) == 0
    assert FakeRegistry.rows["sb-user"][0].status == "Active"
    assert billing.maybe_pause_for_balance("sb-user", 0) == 1
    assert FakeRegistry.rows["sb-user"][0].pause_reason == "low_cp"
    assert FakeRegistry.rows["sb-user"][0].status == "Paused"
    # Negative balances pause too (a wallet can be driven below zero).
    FakeRegistry.rows["sb-user"].clear()
    FakeRegistry.rows["sb-user"].append(FakeConfig("mine"))
    assert billing.maybe_pause_for_balance("sb-user", -100_000) == 1
    assert FakeRegistry.rows["sb-user"][0].status == "Paused"


def test_wallet_meets_resume_min_requires_strictly_more_than_100_cp(
    monkeypatch,
) -> None:
    """Exactly 100 CP refuses; one millicp over resumes. A missing wallet
    fails closed."""
    store = MemoryCpStore()
    apply_credit(
        store,
        user_id="sb-user",
        millicp=100_000,
        meter_key="seed",
        idempotency_key="seed:exactly-100",
    )
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)

    assert billing.wallet_meets_resume_min("sb-user") is False

    apply_credit(
        store,
        user_id="sb-user",
        millicp=1,
        meter_key="seed",
        idempotency_key="seed:plus-one",
    )
    assert billing.wallet_meets_resume_min("sb-user") is True
    assert billing.wallet_meets_resume_min("ghost-user") is False


def test_agent_gate_holds_the_floor_with_the_flag_unset(monkeypatch) -> None:
    cp_store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_cp_store", lambda: cp_store)
    monkeypatch.delenv("BILLING_ENFORCED", raising=False)
    monkeypatch.delenv("CP_BILLING_ENFORCED", raising=False)

    apply_debit(
        cp_store,
        user_id="sb-user",
        millicp=0,
        meter_key="noop",
        idempotency_key="create-wallet",
        enforce=False,
    )
    assert billing.can_run_agent("sb-user") is False
    apply_credit(
        cp_store,
        user_id="sb-user",
        millicp=50_000,
        meter_key="topup",
        idempotency_key="exactly-the-floor",
    )
    assert billing.can_run_agent("sb-user") is True


def test_debit_never_takes_the_wallet_below_zero() -> None:
    """Retroactive cost posts in full but collects only what is there."""
    store = MemoryCpStore()
    apply_credit(
        store,
        user_id="sb-user",
        millicp=12_000,
        meter_key="topup",
        idempotency_key="seed",
    )
    wallet, row, inserted = apply_debit(
        store,
        user_id="sb-user",
        millicp=40_000,
        meter_key="sandbox_active_compute",
        idempotency_key="underwater",
        allow_negative=True,
    )
    assert inserted is True
    assert wallet.available_millicp == 0
    assert wallet.lifetime_spent_millicp == 12_000
    assert row["millicp"] == 40_000
    assert row["balance_after_millicp"] == 0
    assert row["metadata"]["uncollected_millicp"] == 28_000


def test_a_measured_debit_always_posts_and_never_raises() -> None:
    """Cost already incurred must not be refused, at any balance.

    Refusing would discard the charge and — since a metered debit can run
    inside a live wake — raise into that wake. Only pre-flight paths refuse.
    """
    store = MemoryCpStore()
    apply_credit(
        store,
        user_id="sb-user",
        millicp=1_000,
        meter_key="topup",
        idempotency_key="seed",
    )
    wallet, row, inserted = apply_debit(
        store,
        user_id="sb-user",
        millicp=9_000,
        meter_key="tokens",
        idempotency_key="late-tokens",
        enforce=True,
    )
    assert inserted is True
    assert wallet.available_millicp == 0
    assert row["millicp"] == 9_000
    assert row["metadata"]["uncollected_millicp"] == 8_000


def test_the_floor_is_inclusive_ten_cp_still_buys_work() -> None:
    """10 CP holds; one millicp under it does not."""
    store = MemoryCpStore()
    assert rates.can_spend(rates.AGENT_FLOOR_MILLICP) is True
    assert rates.can_spend(rates.AGENT_FLOOR_MILLICP - 1) is False
    apply_credit(
        store,
        user_id="sb-user",
        millicp=10_000,
        meter_key="topup",
        idempotency_key="seed",
    )
    held = reserve(
        store,
        user_id="sb-user",
        millicp=1_000,
        meter_key="tokens",
        idempotency_key="at-floor",
        enforce=True,
    )
    assert held.millicp == 1_000
    try:
        reserve(
            store,
            user_id="sb-user",
            millicp=1_000,
            meter_key="tokens",
            idempotency_key="below-floor",
            enforce=True,
        )
    except InsufficientCpError:
        assert store.get_wallet("sb-user").available_millicp == 9_000
    else:
        raise AssertionError("a hold below the floor must be refused")


def test_the_only_low_balance_warning_is_at_the_floor() -> None:
    """No warning at 100 CP (the sign-in grant); it starts at 10 CP."""
    assert rates.warning_level(100_000) == "none"
    assert rates.warning_level(rates.AGENT_FLOOR_MILLICP + 1) == "none"
    assert rates.warning_level(rates.AGENT_FLOOR_MILLICP) == "floor"
    assert rates.warning_level(0) == "floor"


def test_reserve_is_refused_at_the_floor() -> None:
    store = MemoryCpStore()
    apply_credit(
        store,
        user_id="sb-user",
        millicp=9_000,
        meter_key="topup",
        idempotency_key="seed",
    )
    try:
        reserve(
            store,
            user_id="sb-user",
            millicp=5_000,
            meter_key="tokens",
            idempotency_key="chat-below-floor",
            enforce=True,
        )
    except InsufficientCpError:
        wallet = store.get_wallet("sb-user")
        assert wallet is not None
        assert wallet.available_millicp == 9_000
        assert wallet.reserved_millicp == 0
    else:
        raise AssertionError("a hold under the floor must be refused")


def test_unenforced_reserve_is_capped_at_the_available_balance() -> None:
    """With the flag off a hold still cannot manufacture a negative balance."""
    store = MemoryCpStore()
    apply_credit(
        store,
        user_id="sb-user",
        millicp=2_000,
        meter_key="topup",
        idempotency_key="seed",
    )
    held = reserve(
        store,
        user_id="sb-user",
        millicp=5_000,
        meter_key="tokens",
        idempotency_key="chat-unenforced",
        enforce=False,
    )
    wallet = store.get_wallet("sb-user")
    assert held.millicp == 2_000
    assert wallet is not None
    assert wallet.available_millicp == 0
    assert wallet.reserved_millicp == 2_000


def test_finalize_settles_a_held_reservation_below_the_floor() -> None:
    """A finalize is not new work: it posts and clamps rather than raising."""
    store = MemoryCpStore()
    apply_credit(
        store,
        user_id="sb-user",
        millicp=51_000,
        meter_key="topup",
        idempotency_key="seed",
    )
    held = reserve(
        store,
        user_id="sb-user",
        millicp=5_000,
        meter_key="tokens",
        idempotency_key="chat-3",
        enforce=True,
    )
    apply_debit(
        store,
        user_id="sb-user",
        millicp=46_000,
        meter_key="sandbox_active_compute",
        idempotency_key="drain-below-floor",
        allow_negative=True,
    )
    assert store.get_wallet("sb-user").available_millicp == 0
    wallet, row = finalize_reservation(store, held, actual_millicp=4_000)
    assert wallet.available_millicp == 1_000
    assert wallet.reserved_millicp == 0
    assert row is not None
    assert row["millicp"] == 4_000


def test_chat_stops_at_the_floor_with_the_enforcement_flag_unset(monkeypatch) -> None:
    """Everything stops at 10 CP, chat included — not just agent scheduling."""
    from billing.meter import reserve_chat_turn

    store = MemoryCpStore()
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.delenv("BILLING_ENFORCED", raising=False)
    monkeypatch.delenv("CP_BILLING_ENFORCED", raising=False)
    apply_credit(
        store,
        user_id="sb-user",
        millicp=9_000,
        meter_key="topup",
        idempotency_key="seed",
    )
    try:
        reserve_chat_turn(user_id="sb-user", surface="shape", turn_id="t-1")
    except InsufficientCpError:
        wallet = store.get_wallet("sb-user")
        assert wallet is not None
        assert wallet.available_millicp == 9_000
        assert wallet.reserved_millicp == 0
    else:
        raise AssertionError("a chat turn below the floor must be refused")


class _ProfileBalance:
    """Durable ``user_profiles`` stand-in. No wallet table, no socket."""

    def __init__(self, by_user: dict[str, int]) -> None:
        self.by_user = dict(by_user)

    def get_profile_balance(self, user_id: str) -> dict[str, int | str] | None:
        millicp = self.by_user.get(user_id)
        if millicp is None:
            return None
        return {
            "user_id": user_id,
            "available_millicp": millicp,
            "lifetime_credited_millicp": millicp,
            "lifetime_consumed_millicp": 0,
            "balance_updated_at": "2026-09-27T00:00:00+00:00",
        }


def test_an_empty_memory_wallet_refuses_a_funded_profile(monkeypatch) -> None:
    """Chat reserve must spend the profile balance, not the empty in-process wallet.

    With ``cp_wallets`` gone the memory wallet starts at 0. Treating that 0 as
    the balance refuses an account that still has CP on ``user_profiles``.
    """
    from billing.meter import reserve_chat_turn
    from billing.store import HybridCpStore

    memory = MemoryCpStore()
    store = HybridCpStore(memory, _ProfileBalance({"sb-user": 999_972_500}))
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)

    held = reserve_chat_turn(user_id="sb-user", surface="shape", turn_id="t-funded")

    assert held is not None
    assert held.millicp == 5_000
    seen = store.get_wallet("sb-user")
    assert seen is not None
    assert seen.available_millicp == 999_967_500
    assert seen.reserved_millicp == 5_000
    # A Zep graph id is not an account. No profile row means no spendable CP.
    try:
        reserve_chat_turn(
            user_id="sb-user-orchestrator-graph-g1",
            surface="shape",
            turn_id="t-zep",
        )
    except InsufficientCpError:
        pass
    else:
        raise AssertionError("a graph id with no profile must not spend the account")


def test_a_profile_under_the_floor_still_refuses_a_chat_hold(monkeypatch) -> None:
    from billing.meter import reserve_chat_turn
    from billing.store import HybridCpStore

    store = HybridCpStore(MemoryCpStore(), _ProfileBalance({"sb-user": 9_000}))
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    try:
        reserve_chat_turn(user_id="sb-user", surface="shape", turn_id="t-floor")
    except InsufficientCpError:
        wallet = store.get_wallet("sb-user")
        assert wallet is not None
        assert wallet.available_millicp == 9_000
        assert wallet.reserved_millicp == 0
    else:
        raise AssertionError("a profile under 10 CP must still refuse a chat hold")


def test_write_off_repairs_a_negative_wallet_and_keeps_both_books_balanced() -> None:
    """granted - spent = available must hold after the repair, and be >= 0.

    Reproduces the production wallet: 500 CP granted, 589.98 CP debited,
    -89.98 CP available.
    """
    store = MemoryCpStore()
    _seed_wallet(store)
    apply_debit(
        store,
        user_id="sb-user",
        millicp=589_980,
        meter_key="sandbox_active_compute",
        idempotency_key="historic-overspend",
        allow_negative=True,
    )
    # Force the pre-fix state the repair exists to clean up; the clamp now
    # prevents it, but wallets that already went underwater still need it.
    stored = store.get_wallet("sb-user")
    assert stored is not None
    stored.available_millicp = -89_980
    stored.lifetime_spent_millicp = 589_980
    store.upsert_wallet(stored)

    wallet, repaired = write_off_negative_balance(store, "sb-user")
    assert repaired is True
    assert wallet.available_millicp == 0
    assert wallet.lifetime_granted_millicp == 500_000
    assert wallet.lifetime_spent_millicp == 500_000
    assert (
        wallet.lifetime_granted_millicp - wallet.lifetime_spent_millicp
        == wallet.available_millicp
    )
    ledger = store.list_ledger("sb-user", limit=50)
    net = sum(
        row["millicp"] if row["direction"] == "credit" else -row["millicp"]
        for row in ledger
    )
    assert net == 0
    writeoff = [row for row in ledger if row["meter_key"] == "writeoff"]
    assert len(writeoff) == 1
    assert writeoff[0]["millicp"] == 89_980

    # Idempotent: nothing moved, so a second run is a no-op.
    again, repeated = write_off_negative_balance(store, "sb-user")
    assert repeated is False
    assert again.available_millicp == 0


def test_usage_by_service_segments_sum_to_lifetime_spent(monkeypatch) -> None:
    """The donut's denominator must be the total printed beside it.

    It used to aggregate only the loaded page of the ledger and skip token rows
    entirely, so it read 49.56 CP under a 589.98 CP total.
    """
    store = MemoryCpStore()
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)
    apply_credit(
        store,
        user_id="sb-user",
        millicp=600_000,
        meter_key="topup",
        idempotency_key="seed",
    )
    debits = [
        (540_420, "tokens", {"category": "llm_reasoning"}),
        (43_230, "tool_provider:exa", {"category": "tool_provider"}),
        (50, "mcp_active_compute", {"category": "mcp_active_compute"}),
        (6_000, "incoming_event", {"category": "incoming_event"}),
        (280, "sandbox_active_compute", {"category": "agent_sandbox_compute"}),
        (20, "voice", {"surface": "voice"}),
    ]
    for index, (millicp, meter_key, metadata) in enumerate(debits):
        apply_debit(
            store,
            user_id="sb-user",
            millicp=millicp,
            meter_key=meter_key,
            idempotency_key=f"row-{index}",
            metadata=metadata,
        )

    summary = billing.usage_by_service("sb-user")
    by_service = {row["service"]: row["millicp"] for row in summary["services"]}
    assert by_service["tokens"] == 540_420
    assert by_service["tools"] == 43_280
    assert by_service["events"] == 6_000
    assert by_service["sandbox"] == 280
    assert by_service["other"] == 20
    assert summary["total_millicp"] == 590_000
    assert summary["entry_count"] == len(debits)
    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert summary["total_millicp"] == wallet.lifetime_spent_millicp


def test_every_meter_key_lands_in_exactly_one_service_bucket() -> None:
    """An unbucketed meter would silently shrink the chart's total."""
    assert rates.service_for_meter("tokens") == "tokens"
    assert rates.service_for_meter("", "llm_reasoning") == "tokens"
    assert rates.service_for_meter("tool_provider:predexon") == "tools"
    assert rates.service_for_meter("mcp_active_compute") == "tools"
    assert rates.service_for_meter("incoming_event") == "events"
    assert rates.service_for_meter("sandbox_active_compute") == "sandbox"
    assert rates.service_for_meter("voice") == "other"
    assert rates.service_for_meter("") == "other"
    assert set(rates.USAGE_SERVICES) == {
        "tokens",
        "tools",
        "events",
        "sandbox",
        "other",
    }


def test_zero_sweep_pauses_wallets_the_debit_path_missed(monkeypatch) -> None:
    """The backstop behind every best-effort in-process pause."""

    class FakeFloorStore(MemoryCpStore):
        def list_wallets_below_floor(self, floor_millicp: int):
            assert floor_millicp == 1  # below 1 millicp: zero or negative
            return [
                {"user_id": "sb-user", "available_millicp": 0, "version": 7}
            ]

    store = FakeFloorStore()
    FakeRegistry.rows = {"sb-user": [FakeConfig("stranded")]}
    FakeRegistry.updates = []
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    monkeypatch.setattr(billing, "sync_agent_routes", lambda config: None)
    monkeypatch.setattr(billing, "_swept_wallet_versions", {})

    assert billing.sweep_wallets_below_floor() == 1
    assert FakeRegistry.rows["sb-user"][0].status == "Paused"
    assert FakeRegistry.rows["sb-user"][0].pause_reason == "low_cp"


def test_zero_sweep_skips_an_idle_wallet_stuck_at_zero(monkeypatch) -> None:
    """A user who never tops up stays at zero forever.

    Re-reading the agent registry for every such wallet on every pass is the
    cost this skip exists to avoid; ``list_agents`` caches for only 45s.
    """
    reads: list[str] = []

    class CountingRegistry(FakeRegistry):
        def list_agents(self):
            reads.append(self.user_id)
            return FakeRegistry.rows[self.user_id]

    class FakeFloorStore(MemoryCpStore):
        def list_wallets_below_floor(self, floor_millicp: int):
            return [
                {"user_id": "sb-user", "available_millicp": 0, "version": 7}
            ]

    store = FakeFloorStore()
    FakeRegistry.rows = {"sb-user": [FakeConfig("stranded")]}
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)
    monkeypatch.setattr(billing, "AgentRegistry", CountingRegistry)
    monkeypatch.setattr(billing, "sync_agent_routes", lambda config: None)
    monkeypatch.setattr(billing, "_swept_wallet_versions", {})

    assert billing.sweep_wallets_below_floor() == 1
    assert reads == ["sb-user"]
    # Same wallet version: nothing has moved, so the registry is not re-read.
    assert billing.sweep_wallets_below_floor() == 0
    assert reads == ["sb-user"]


def test_token_millicp_rounds_once_across_components() -> None:
    # 20 uncached input = 20/7 millicp; 40 cached = 40/70. Sum is 3.428,
    # which rounds to 3. Rounding each component first would yield 3 + 1 = 4.
    assert rates.millicp_for_tokens(input_tokens=60, cache_read_tokens=40) == 3


def test_cached_input_replaces_normal_input_cost() -> None:
    # A fully cached 7k-token prompt costs 100 millicp, not 1,100: cache reads
    # are a subset of input_tokens and must not also be billed at full price.
    assert rates.millicp_for_tokens(input_tokens=7_000, cache_read_tokens=7_000) == 100


def test_overlapping_reserves_cannot_both_spend_the_last_cp() -> None:
    import threading

    store = MemoryCpStore()
    _seed_wallet(store)
    # Land exactly on the floor, so the first hold to win the lock drops the
    # wallet below it and the loser is refused. Draining to 1 CP would now
    # refuse both, which tests the floor rather than the race.
    apply_debit(
        store,
        user_id="sb-user",
        millicp=490_000,
        meter_key="wake",
        idempotency_key="drain",
        enforce=True,
    )
    results: list[object] = []
    errors: list[str] = []

    def worker(key: str) -> None:
        try:
            results.append(
                reserve(
                    store,
                    user_id="sb-user",
                    millicp=1_000,
                    meter_key="tokens",
                    idempotency_key=key,
                    enforce=True,
                )
            )
        except InsufficientCpError:
            errors.append(key)

    first = threading.Thread(target=worker, args=("a",))
    second = threading.Thread(target=worker, args=("b",))
    first.start()
    second.start()
    first.join()
    second.join()
    assert len(results) == 1
    assert len(errors) == 1
    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 9_000
    assert wallet.reserved_millicp == 1_000


def test_duplicate_reserve_idempotency_is_a_noop() -> None:
    store = MemoryCpStore()
    _seed_wallet(store)
    first = reserve(
        store,
        user_id="sb-user",
        millicp=1_000,
        meter_key="tokens",
        idempotency_key="same",
        enforce=True,
    )
    second = reserve(
        store,
        user_id="sb-user",
        millicp=1_000,
        meter_key="tokens",
        idempotency_key="same",
        enforce=True,
    )
    assert first.reservation_id == second.reservation_id
    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.reserved_millicp == 1_000
    assert wallet.available_millicp == 499_000


def test_a_failed_cp_debit_is_counted_and_never_reaches_the_caller(monkeypatch) -> None:
    # The wrong behavior: a CP-store outage stopped billing silently, announced
    # only by a log line, so unmetered usage looked identical to no usage.
    # Failing open is deliberate — an outage must not kill an in-flight wake —
    # but it has to be observable.
    from billing.meter import charge_pool_slot_seconds
    from core.telemetry import get_trace_stats

    class _BrokenStore:
        """No ``rpc_apply_debit``, so ``apply_debit`` takes the in-memory path
        and dies on the first read."""

        def get_ledger_by_idempotency(self, user_id: str, idempotency_key: str):
            raise RuntimeError("cp store unreachable")

    monkeypatch.setattr("billing.meter.get_cp_store", lambda: _BrokenStore())
    monkeypatch.setenv("CP_BILLING_ENFORCED", "true")
    before = get_trace_stats().get("cp_debit_failed", 0)

    charge_pool_slot_seconds(
        user_id="sb-user",
        seconds=1,
        pool_index=1,
        slot_index=0,
        event_id="evt-boom",
    )

    assert get_trace_stats().get("cp_debit_failed", 0) == before + 1


def test_charge_incoming_event_debits_half_cp_once_per_event(monkeypatch) -> None:
    from billing.meter import charge_incoming_event

    store = MemoryCpStore()
    _seed_wallet(store)
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setenv("CP_BILLING_ENFORCED", "true")
    charge_incoming_event(user_id="sb-user", agent_id="a1", event_id="")
    charge_incoming_event(user_id="sb-user", agent_id="a1", event_id="evt-9")
    charge_incoming_event(user_id="sb-user", agent_id="a1", event_id="evt-9")

    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 499_500
    rows = [
        row
        for row in store.list_ledger("sb-user")
        if row["meter_key"] == "incoming_event"
    ]
    assert len(rows) == 1
    assert rows[0]["millicp"] == 500
    assert rows[0]["metadata"]["provider"] == "newsliquid"


def test_insufficient_cp_rejects_before_provider(monkeypatch) -> None:
    from billing.meter import metered_generate_reply

    store = MemoryCpStore()
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setenv("CP_BILLING_ENFORCED", "true")
    called: list[int] = []

    def fake_generate(*_args, **_kwargs):
        called.append(1)
        return "should not run"

    try:
        metered_generate_reply(
            object(), user_id="sb-user", surface="chat", generate=fake_generate
        )
    except InsufficientCpError:
        pass
    else:
        raise AssertionError("metered generate must reject before the provider")
    assert called == []


def test_token_finalize_debits_actual_usage(monkeypatch) -> None:
    from billing.meter import finalize_chat_turn, reserve_chat_turn

    store = MemoryCpStore()
    _seed_wallet(store)
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setenv("CP_BILLING_ENFORCED", "true")
    held = reserve_chat_turn(user_id="sb-user", surface="chat", turn_id="t1")
    assert held is not None
    finalize_chat_turn(
        held,
        {"input_tokens": 7_000, "output_tokens": 0, "cache_read_tokens": 0},
    )
    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 499_000
    assert wallet.reserved_millicp == 0


def test_a_measured_turn_row_says_how_much_of_it_was_tools(monkeypatch) -> None:
    """The units carry tokens only; paid tool calls are in the same amount. The
    row has to say so, or a 40 CP turn over 12k tokens cannot be reconciled."""
    from billing.meter import finalize_chat_turn, reserve_chat_turn

    store = MemoryCpStore()
    _seed_wallet(store)
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setenv("CP_BILLING_ENFORCED", "true")
    held = reserve_chat_turn(user_id="sb-user", surface="brainstorm", turn_id="t-tools")
    finalize_chat_turn(
        held,
        {
            "input_tokens": 7_000, "output_tokens": 300, "cache_read_tokens": 0,
            "millicp": 2_700, "tool_millicp": 2_400, "tools": ["websearch"], "model_calls": 2,
        },
        actual_millicp=2_700,
    )
    row = store.list_ledger("sb-user")[0]
    meta = row["metadata"]
    assert row["millicp"] == 2_700
    assert (meta["price_source"], meta["tool_millicp"], meta["token_millicp"]) == ("measured_turn", 2_400, 300)
    assert meta["tools"] == ["websearch"] and meta["model_calls"] == 2
    # A turn priced from tokens alone keeps its label.
    again = reserve_chat_turn(user_id="sb-user", surface="chat", turn_id="t-plain")
    finalize_chat_turn(again, {"input_tokens": 7_000})
    plain = store.list_ledger("sb-user")[0]["metadata"]
    assert plain["price_source"] == "configured_legacy_token_rate"
    assert "tool_millicp" not in plain


def test_list_usage_and_payments_are_isolated_by_user_id(monkeypatch) -> None:
    store = MemoryCpStore()
    ensure_onboarding_grant(store, "alice")
    ensure_onboarding_grant(store, "bob")
    apply_debit(
        store,
        user_id="alice",
        millicp=1_000,
        meter_key="wake",
        idempotency_key="wake:alice",
        enforce=True,
    )
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)

    alice_usage = billing.list_usage("alice")
    bob_usage = billing.list_usage("bob")
    alice_pay = billing.list_payment_history("alice")
    bob_pay = billing.list_payment_history("bob")

    alice_ids = {row["entry_id"] for row in alice_usage["entries"]}
    bob_ids = {row["entry_id"] for row in bob_usage["entries"]}
    assert alice_ids.isdisjoint(bob_ids)
    assert len(alice_usage["entries"]) == 2
    assert len(bob_usage["entries"]) == 1
    assert alice_pay["payments"] == []
    assert bob_pay["payments"] == []


def test_billing_lists_stay_empty_when_cp_tables_are_missing(monkeypatch) -> None:
    class MissingTables:
        def list_payments(self, *args, **kwargs):
            raise RuntimeError("404")

        def list_ledger(self, *args, **kwargs):
            raise RuntimeError("404")

    monkeypatch.setattr(billing, "get_cp_store", lambda: MissingTables())
    assert billing.list_payment_history("sb-user")["payments"] == []
    assert billing.list_usage("sb-user")["entries"] == []


def test_checkout_session_uses_price_data_unit_amount(monkeypatch) -> None:
    class FakeStripe:
        last_params: dict | None = None

        class Customer:
            @staticmethod
            def create(**kwargs):
                return {"id": "cus_new"}

        class checkout:
            class Session:
                @staticmethod
                def create(**kwargs):
                    FakeStripe.last_params = kwargs
                    return {"url": "https://checkout.stripe.com/c/pay/cs_test"}

    monkeypatch.setenv("FRONTEND_URL", "http://localhost:3000")
    monkeypatch.delenv("STRIPE_PRICE_ID", raising=False)
    monkeypatch.setattr(billing, "get_billing_store", lambda: FakeBillingStore())
    monkeypatch.setattr(billing, "get_stripe_client", lambda: FakeStripe)
    url = billing.create_checkout_session(
        AuthedUser(user_id="sb-user", email="a@b.c"),
        amount_cents=800,
    )
    assert url == "https://checkout.stripe.com/c/pay/cs_test"
    params = FakeStripe.last_params
    assert params is not None
    item = params["line_items"][0]
    assert "price" not in item
    assert item["price_data"]["unit_amount"] == 800
    assert item["price_data"]["currency"] == "usd"
    assert item["price_data"]["product_data"]["description"] == "1,600 CP"
    assert params["metadata"]["product"] == "cp_topup"
    assert params["metadata"]["amount_cents"] == "800"


def test_checkout_rejects_amount_below_minimum(monkeypatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", "http://localhost:3000")
    monkeypatch.setattr(billing, "get_billing_store", lambda: FakeBillingStore())
    monkeypatch.setattr(billing, "get_stripe_client", lambda: object())
    try:
        billing.create_checkout_session(
            AuthedUser(user_id="sb-user", email="a@b.c"),
            amount_cents=400,
        )
    except ValueError as exc:
        assert "whole-dollar" in str(exc)
        return
    raise AssertionError("expected ValueError")


def test_checkout_rejects_non_whole_dollar_amount() -> None:
    try:
        rates.millicp_for_topup_cents(550)
    except ValueError as exc:
        assert "whole-dollar" in str(exc)
        return
    raise AssertionError("expected ValueError")


def test_unpriced_tool_writes_zero_cp_shadow_row(monkeypatch) -> None:
    from billing.meter import charge_completed_run

    store = MemoryCpStore()
    _seed_wallet(store)
    run = SimpleNamespace(
        user_id="sb-user",
        agent_id="a1",
        run_id="run-1",
        wake_duration_ms=0,
        tool_calls=[{"tool": "opennews", "tool_call_id": "t1"}],
        context_snapshot={},
    )
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setattr("billing.meter._fetch_langsmith_usage", lambda _tid: None)
    charge_completed_run(run)
    rows = [row for row in store.list_ledger("sb-user") if row["meter_key"] == "wake"]
    assert len(rows) == 1
    assert rows[0]["millicp"] == 0
    tools = rows[0]["metadata"]["tools"]
    assert tools[0]["pricing_status"] == "unpriced"
    assert tools[0]["millicp"] == 0


def test_completed_tool_records_provider_and_active_mcp_compute(monkeypatch) -> None:
    from billing.meter import charge_completed_run, tool_call_millicp

    store = MemoryCpStore()
    _seed_wallet(store)
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setattr("billing.meter._fetch_langsmith_usage", lambda _tid: None)
    run = SimpleNamespace(
        user_id="sb-user",
        agent_id="a1",
        run_id="run-priced-tool",
        wake_duration_ms=0,
        tool_calls=[
            {
                "tool": "websearch",
                "tool_call_id": "search-1",
                "arguments": {"query": "oil", "limit": 5},
                "resource_usage": {
                    "measurement_scope": "unified_mcp_function",
                    "active_wall_ms": 2000,
                    "allocation_method": "direct",
                },
            }
        ],
        context_snapshot={},
    )

    charge_completed_run(run)
    rows = [row for row in store.list_ledger("sb-user") if row["meter_key"] == "wake"]
    assert len(rows) == 1
    wake = rows[0]
    assert wake["metadata"]["tool_provider_millicp"] == 2400
    assert wake["metadata"]["mcp_compute_millicp"] == 6
    assert wake["millicp"] == 2406
    assert (
        tool_call_millicp(
            tool_name="websearch",
            arguments={"query": "oil", "limit": 5},
            resource_usage={"active_wall_ms": 2000},
        )
        == 2406
    )


def test_market_data_tools_add_no_cp_to_a_wake(monkeypatch) -> None:
    from billing.meter import charge_completed_run, tool_call_millicp

    store = MemoryCpStore()
    _seed_wallet(store)
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setattr("billing.meter._fetch_langsmith_usage", lambda _tid: None)
    compute = {"measurement_scope": "unified_mcp_function", "active_wall_ms": 2000}
    free = ("find_markets", "get_market_snapshot", "get_event_bundle")
    run = SimpleNamespace(
        user_id="sb-user",
        agent_id="a1",
        run_id="run-free-tools",
        wake_duration_ms=0,
        tool_calls=[
            {
                "tool": "websearch",
                "tool_call_id": "search-1",
                "arguments": {"query": "oil", "limit": 5},
                "resource_usage": compute,
            },
            *(
                {"tool": name, "tool_call_id": name, "resource_usage": compute}
                for name in free
            ),
        ],
        context_snapshot={},
    )

    charge_completed_run(run)
    wake = next(r for r in store.list_ledger("sb-user") if r["meter_key"] == "wake")
    assert wake["millicp"] == 2406
    assert wake["metadata"]["tool_provider_millicp"] == 2400
    assert wake["metadata"]["mcp_compute_millicp"] == 6
    assert [tool["tool"] for tool in wake["metadata"]["tools"]] == ["websearch"]
    assert [
        tool_call_millicp(tool_name=name, resource_usage={"active_wall_ms": 2000})
        for name in free
    ] == [0, 0, 0]


def test_attach_tool_call_cp_matches_the_wake_debit() -> None:
    from billing.meter import attach_tool_call_cp, tool_call_millicp

    free = attach_tool_call_cp(
        {
            "tool_name": "find_markets",
            "resource_usage": {"active_wall_ms": 2000, "cpu_total_ms": 12},
        }
    )
    assert free["resource_usage"]["cp_millicp"] == 0
    assert free["resource_usage"]["cpu_total_ms"] == 12

    priced = attach_tool_call_cp(
        {
            "tool": "websearch",
            "arguments": {"query": "oil", "limit": 5},
            "resource_usage": {"active_wall_ms": 2000},
        }
    )
    assert priced["resource_usage"]["cp_millicp"] == tool_call_millicp(
        tool_name="websearch",
        arguments={"query": "oil", "limit": 5},
        resource_usage={"active_wall_ms": 2000},
    )

    skipped = attach_tool_call_cp(
        {"tool_name": "websearch", "skip_reason": "skipped_duplicate_call"}
    )
    assert skipped["resource_usage"]["cp_millicp"] == 0

    kept = attach_tool_call_cp(
        {"tool_name": "websearch", "resource_usage": {"cp_millicp": 250}}
    )
    assert kept["resource_usage"]["cp_millicp"] == 250


def test_reserve_rejects_when_available_cp_is_insufficient() -> None:
    store = MemoryCpStore()
    _seed_wallet(store)
    try:
        reserve(
            store,
            user_id="sb-user",
            millicp=500_001,
            meter_key="tokens",
            idempotency_key="chat-1",
            enforce=True,
        )
    except InsufficientCpError:
        wallet = store.get_wallet("sb-user")
        assert wallet is not None
        assert wallet.available_millicp == 500_000
    else:
        raise AssertionError("reserve must reject an oversize hold")


def test_finalize_reservation_debits_actual_not_the_hold() -> None:
    store = MemoryCpStore()
    _seed_wallet(store)
    held = reserve(
        store,
        user_id="sb-user",
        millicp=5_000,
        meter_key="tokens",
        idempotency_key="chat-2",
        enforce=True,
    )
    wallet, row = finalize_reservation(store, held, actual_millicp=1_000)
    assert wallet.available_millicp == 499_000
    assert wallet.reserved_millicp == 0
    assert row is not None
    assert row["millicp"] == 1_000


def test_completed_run_bills_occupancy_once_on_the_wake_row(monkeypatch) -> None:
    from billing.meter import charge_completed_run
    from billing.rates import millicp_for_pool_slot_seconds

    store = MemoryCpStore()
    _seed_wallet(store)
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setattr("billing.meter._fetch_langsmith_usage", lambda _tid: None)
    occupancy = millicp_for_pool_slot_seconds(90)
    charge_completed_run(
        SimpleNamespace(
            user_id="sb-user",
            agent_id="a1",
            run_id="run-overlap-1",
            wake_duration_ms=90_000,
            resource_usage={},
            tool_calls=[],
            context_snapshot={},
        )
    )
    charge_completed_run(
        SimpleNamespace(
            user_id="sb-user",
            agent_id="a2",
            run_id="run-overlap-2",
            wake_duration_ms=90_000,
            resource_usage={},
            tool_calls=[],
            context_snapshot={},
        )
    )
    sandbox = [
        r for r in store.list_ledger("sb-user") if r.get("meter_key") == "sandbox_active_compute"
    ]
    assert sandbox == []
    wakes = [r for r in store.list_ledger("sb-user") if r.get("meter_key") == "wake"]
    assert len(wakes) == 2
    assert {row["millicp"] for row in wakes} == {occupancy}


def test_completed_run_bills_langsmith_tokens_when_the_read_succeeds(monkeypatch) -> None:
    from billing.meter import charge_completed_run

    store = MemoryCpStore()
    _seed_wallet(store)
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setattr(
        "billing.meter._fetch_langsmith_usage",
        lambda _tid: {"input_tokens": 7_000, "output_tokens": 0, "cache_read_tokens": 0},
    )
    charge_completed_run(
        SimpleNamespace(
            user_id="sb-user",
            agent_id="a1",
            run_id="run-ls-1",
            wake_duration_ms=0,
            langsmith_trace_id="tr-1",
            tool_calls=[],
            context_snapshot={
                "llm_call_trail": [{"input_tokens": 1, "output_tokens": 0, "cache_read_tokens": 0}]
            },
        )
    )
    row = next(r for r in store.list_ledger("sb-user") if r["meter_key"] == "wake")
    assert row["millicp"] == 1_000
    assert row["metadata"]["token_source"] == "langsmith"
    assert row["metadata"]["langsmith_trace_id"] == "tr-1"


def test_judge_calls_are_billed_on_top_of_langsmith_tokens(monkeypatch) -> None:
    """The guardrail's judge runs outside the wake's trace; only the trail has it."""
    from billing.meter import charge_completed_run

    store = MemoryCpStore()
    _seed_wallet(store)
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setattr(
        "billing.meter._fetch_langsmith_usage",
        lambda _tid: {"input_tokens": 7_000, "output_tokens": 0, "cache_read_tokens": 0},
    )
    charge_completed_run(
        SimpleNamespace(
            user_id="sb-user",
            agent_id="a1",
            run_id="run-ls-judge",
            wake_duration_ms=0,
            langsmith_trace_id="tr-2",
            tool_calls=[],
            context_snapshot={
                "llm_call_trail": [
                    {"step": "reasoning", "input_tokens": 99_000, "output_tokens": 0, "cache_read_tokens": 0},
                    {"step": "guard_judge", "input_tokens": 700, "output_tokens": 0, "cache_read_tokens": 0},
                ]
            },
        )
    )
    row = next(r for r in store.list_ledger("sb-user") if r["meter_key"] == "wake")
    assert row["millicp"] == 1_100  # 7,000 from LangSmith + 700 judge tokens, not the 99,000 model row
    assert row["metadata"]["token_source"] == "langsmith"


def test_completed_run_falls_back_to_llm_call_trail_when_langsmith_unread(
    monkeypatch,
) -> None:
    from billing.meter import charge_completed_run

    store = MemoryCpStore()
    _seed_wallet(store)
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setattr("billing.meter._fetch_langsmith_usage", lambda _tid: None)
    charge_completed_run(
        SimpleNamespace(
            user_id="sb-user",
            agent_id="a1",
            run_id="run-trail-1",
            wake_duration_ms=0,
            langsmith_trace_id="tr-missing",
            tool_calls=[],
            context_snapshot={
                "llm_call_trail": [
                    {"input_tokens": 7_000, "output_tokens": 0, "cache_read_tokens": 0}
                ]
            },
        )
    )
    row = next(r for r in store.list_ledger("sb-user") if r["meter_key"] == "wake")
    assert row["millicp"] == 1_000
    assert row["metadata"]["token_source"] == "trail_fallback"


def test_durable_wake_debit_to_zero_pauses_runtime(monkeypatch) -> None:
    from billing.meter import charge_completed_run
    from billing.rates import millicp_for_pool_slot_seconds

    occupancy = millicp_for_pool_slot_seconds(90)
    store = MemoryCpStore()
    _seed_wallet(store, millicp=occupancy)
    FakeRegistry.rows = {"sb-user": [FakeConfig("mine")]}
    FakeRegistry.updates = []
    monkeypatch.setattr("billing.meter.get_cp_store", lambda: store)
    monkeypatch.setattr(billing, "get_cp_store", lambda: store)
    monkeypatch.setattr(billing, "AgentRegistry", FakeRegistry)
    monkeypatch.setattr(billing, "sync_agent_routes", lambda config: None)
    monkeypatch.setattr("billing.meter._fetch_langsmith_usage", lambda _tid: None)
    charge_completed_run(
        SimpleNamespace(
            user_id="sb-user",
            agent_id="mine",
            run_id="run-empty",
            wake_duration_ms=90_000,
            resource_usage={},
            tool_calls=[],
            context_snapshot={},
        )
    )
    wallet = store.get_wallet("sb-user")
    assert wallet is not None
    assert wallet.available_millicp == 0
    assert FakeRegistry.rows["sb-user"][0].pause_reason == "low_cp"
    assert FakeRegistry.rows["sb-user"][0].status == "Paused"


def test_usage_and_payments_read_cp_usage_and_cp_topups(monkeypatch) -> None:
    class OptionAStore:
        def list_cp_usage(self, user_id, *, limit=50, offset=0):
            del user_id, limit, offset
            return [
                {
                    "usage_id": "u-wake",
                    "created_at": "t",
                    "agent_id": "a1",
                    "usage_kind": "wake",
                    "consumed_millicp": 3_100,
                    "rate_card_version": "v5",
                    "billing_breakdown": {
                        "token_millicp": 1_000,
                        "tool_provider_millicp": 2_000,
                        "mcp_compute_millicp": 6,
                        "occupancy_millicp": 94,
                        "token_source": "langsmith",
                    },
                },
                {
                    "usage_id": "u-evt",
                    "created_at": "t",
                    "agent_id": "a1",
                    "usage_kind": "trigger_event",
                    "consumed_millicp": 500,
                    "billing_breakdown": {},
                },
            ]

        def list_cp_topups(self, user_id, *, limit=50, offset=0):
            del user_id, limit, offset
            return [
                {
                    "top_up_id": "tp1",
                    "created_at": "t",
                    "payment_status": "succeeded",
                    "amount_paid_minor": 500,
                    "credited_millicp": 1_000_000,
                    "currency": "usd",
                    "stripe_checkout_session_id": "cs_1",
                    "stripe_receipt_url": "https://r",
                }
            ]

        def list_ledger(self, *args, **kwargs):
            raise AssertionError("cp_ledger must not be read")

        def list_payments(self, *args, **kwargs):
            raise AssertionError("cp_payments must not be read")

        def usage_by_service(self, *args, **kwargs):
            raise AssertionError("legacy usage_by_service must not be read")

    monkeypatch.setattr(billing, "get_cp_store", lambda: OptionAStore())
    usage = billing.list_usage("sb-user")
    assert {row["entry_id"] for row in usage["entries"]} == {"u-wake", "u-evt"}
    assert {row["entry_id"]: row["surface"] for row in usage["entries"]} == {
        "u-wake": "agent",
        "u-evt": "trigger",
    }
    donut = billing.usage_by_service("sb-user")
    by_service = {row["service"]: row["millicp"] for row in donut["services"]}
    assert by_service["tokens"] == 1_000
    assert by_service["tools"] == 2_006
    assert by_service["sandbox"] == 94
    assert by_service["events"] == 500
    assert donut["total_millicp"] == 3_600
    assert donut["entry_count"] == 2
    pay = billing.list_payment_history("sb-user")
    assert pay["payments"][0]["payment_id"] == "tp1"
    assert pay["payments"][0]["millicp"] == 1_000_000
    assert pay["payments"][0]["amount_cents"] == 500
    assert pay["payments"][0]["status"] == "succeeded"


def test_charge_wake_helper_is_gone() -> None:
    import billing.meter as meter

    assert not hasattr(meter, "charge_wake")


# ---------------------------------------------------------------------------
# Thread-ladder pricing: CP rises per thread, tier upgrades are free
# ---------------------------------------------------------------------------


def test_one_pool_slot_hour_is_2760_millicp() -> None:
    """The literal a pooled account is billed. A slot-second is the unit they
    buy, and getting it wrong by a rounding step is a wrong invoice."""
    from billing.rates import millicp_for_pool_slot_seconds

    assert millicp_for_pool_slot_seconds(1) == 1
    assert millicp_for_pool_slot_seconds(60) == 46
    assert millicp_for_pool_slot_seconds(600) == 460
    assert millicp_for_pool_slot_seconds(3600) == 2760
    assert millicp_for_pool_slot_seconds(0) == 0
    assert millicp_for_pool_slot_seconds(-5) == 0


def test_a_slot_second_is_exactly_one_sixth_of_a_base_node_second() -> None:
    """The whole point of pooling: a per-user VM bills the entire node to one
    customer at 1/6 utilisation, and this bills a sixth of it.

    The divisor is a literal in ``rates`` on purpose -- it used to be read
    from fleet capacity config, which meant a published price could move
    because an ops env var did.
    """
    from billing import rates

    node_hour = int(
        rates.price_from_usd(
            rates._tier_usd_per_second(rates._POOL_SLOT_BASE_TIER_MEMORY_MB) * 3600
        )["millicp"]
    )
    slot_hour = rates.millicp_for_pool_slot_seconds(3600)

    assert rates._POOL_SLOT_BASE_TIER_MEMORY_MB == 2048
    assert rates._POOL_SLOT_BASE_TIER_THREADS == 6
    assert node_hour == 16_560
    assert slot_hour * rates._POOL_SLOT_BASE_TIER_THREADS == node_hour


def test_runway_is_reported_at_the_pool_slot_rate() -> None:
    """Every account is pooled, so there is exactly one rate to report at.

    The estimate used to branch over a whole-node memory tier and a thread
    ladder; picking the wrong branch under-reported a pooled account's runway
    by 6x, which is the ratio those branches differed by.
    """
    from billing.rates import estimated_active_seconds_remaining

    # A literal, not a ratio: the result truncates to whole seconds, so a
    # ratio assertion would be checking the rounding rather than the rate.
    assert estimated_active_seconds_remaining(1_000_000_000) == 1_304_347_826
    assert estimated_active_seconds_remaining(0) == 0
    assert estimated_active_seconds_remaining(-1) == 0


def test_a_replayed_slot_release_bills_once(monkeypatch) -> None:
    """Slots are released three ways -- worker callback, dispatcher finally,
    lease reaper -- so the same release arriving twice is ordinary, and the
    idempotency key is the only thing stopping it billing twice."""
    from billing import meter

    posted: list[dict] = []
    monkeypatch.setattr(meter, "_charge", lambda **kw: posted.append(kw))

    for _ in range(3):
        meter.charge_pool_slot_seconds(
            user_id="u1",
            seconds=12.0,
            pool_index=2,
            slot_index=7,
            event_id="evt-9",
            agent_id="a1",
        )

    assert len({p["idempotency_key"] for p in posted}) == 1
    assert posted[0]["idempotency_key"] == "pool-slot:2:7:evt-9:0"
    assert posted[0]["meter_key"] == "sandbox_active_compute"
    assert posted[0]["millicp"] == 9


def test_a_slot_with_no_owner_or_no_time_is_never_billed(monkeypatch) -> None:
    from billing import meter

    posted: list[dict] = []
    monkeypatch.setattr(meter, "_charge", lambda **kw: posted.append(kw))

    meter.charge_pool_slot_seconds(
        user_id="", seconds=10, pool_index=1, slot_index=0, event_id="e"
    )
    meter.charge_pool_slot_seconds(
        user_id="u1", seconds=0, pool_index=1, slot_index=0, event_id="e"
    )
    assert posted == []


def test_a_hung_langsmith_read_held_the_run_persist_past_its_timeout(monkeypatch) -> None:
    """``with ThreadPoolExecutor`` joined the reader thread on exit, so a hung
    LangSmith read blocked the run-persist request until it finished and the
    5 s bound applied to nothing. The read is abandoned at the timeout."""
    import sys
    import threading
    import types

    from billing import meter

    release = threading.Event()
    finished = threading.Event()

    class HungClient:
        def read_run(self, _trace_id):
            release.wait(1.0)
            finished.set()

    monkeypatch.setitem(sys.modules, "langsmith", types.SimpleNamespace(Client=HungClient))
    monkeypatch.setattr(meter, "LANGSMITH_READ_TIMEOUT_S", 0.05)
    try:
        assert meter._fetch_langsmith_usage("trace-1") is None
        assert not finished.is_set()  # returned while the read was still hung
    finally:
        release.set()

