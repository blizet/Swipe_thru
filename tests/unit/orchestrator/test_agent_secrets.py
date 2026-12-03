"""Agent API responses and PATCH paths must never expose LLM API keys."""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from agents.config import AgentConfig, GraphBinding
from agents.lifecycle import (
    provision_agent_runtime,
    push_current_open_positions,
    sync_agent_routes,
    update_agent_config,
)
from fleet import ingestion_client
from fleet.route_store import (
    TriggerSandboxRoute,
)
from fleet.manager import ProvisionResult
from triggers.store import AgentTriggerLink
from agents.schema import DEFAULT_TOOL_CATALOG, deploy_form_schema
from contracts.agent.scoring_policy import ScoringPolicy
from agents.store import AgentRegistry, JsonFileAgentStore
import agents.store as store_module


def _config_with_secret() -> AgentConfig:
    config = AgentConfig(
        user_id="secret-user",
        agent_id="agent-secret",
        name="SecretBot",
        user_prompt="hunt mispriced BTC markets",
        tool_catalog=["find_markets"],
        llm_provider="openai",
        model="gpt-5-mini",
    )
    return config


def test_to_api_dict_never_contains_llm_api_key() -> None:
    config = _config_with_secret()
    api = config.to_api_dict()

    assert "llm_api_key" not in api
    assert "api_key" not in api
    assert "proxy_secret" not in api
    assert "azure_api_key" not in api


def test_position_snapshot_is_durable_before_dispatcher_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-commit book is recorded before the dispatcher can acknowledge it."""
    from fleet import position_outbox

    class Store:
        row: dict | None = None
        delivered: list[str] = []

        def enqueue_position_snapshot(self, **kwargs) -> None:
            self.row = {
                "snapshot_id": kwargs["snapshot_id"],
                "user_id": kwargs["user_id"],
                "agent_id": kwargs["agent_id"],
                "position_version": kwargs["position_version"],
                "open_positions": kwargs["open_positions"],
            }

        def list_pending_position_snapshots(self, *, limit: int) -> list[dict]:
            return [self.row] if self.row is not None else []

        def mark_position_snapshot_attempt(self, _snapshot_id: str) -> None:
            return None

        def mark_position_snapshot_delivered(self, snapshot_id: str) -> None:
            self.delivered.append(snapshot_id)

    store = Store()
    sent: list[dict] = []
    registry = SimpleNamespace(
        list_simulated_positions=lambda **_kwargs: [
            SimpleNamespace(to_dict=lambda: {"position_id": "p1"})
        ]
    )
    monkeypatch.setattr(position_outbox, "get_route_store", lambda **_kwargs: store)
    monkeypatch.setattr(
        position_outbox.ingestion_client,
        "push_open_positions",
        lambda body: sent.append(body) or True,
    )

    assert position_outbox.enqueue_current_open_positions(
        registry, user_id="u1", agent_id="a1"
    ) is True
    assert store.row is not None
    assert sent[0]["open_positions"] == [{"position_id": "p1"}]
    assert store.delivered == [store.row["snapshot_id"]]


def test_failed_position_delivery_stays_in_control_plane_outbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dispatcher outage leaves the persisted snapshot pending for CP retry."""
    from fleet import position_outbox

    class Store:
        attempts: list[str] = []
        delivered: list[str] = []

        def list_pending_position_snapshots(self, *, limit: int) -> list[dict]:
            return [
                {
                    "snapshot_id": "ps1",
                    "user_id": "u1",
                    "agent_id": "a1",
                    "position_version": 10,
                    "open_positions": [],
                }
            ]

        def mark_position_snapshot_attempt(self, snapshot_id: str) -> None:
            self.attempts.append(snapshot_id)

        def mark_position_snapshot_delivered(self, snapshot_id: str) -> None:
            self.delivered.append(snapshot_id)

    store = Store()
    monkeypatch.setattr(position_outbox, "get_route_store", lambda **_kwargs: store)
    monkeypatch.setattr(position_outbox.ingestion_client, "push_open_positions", lambda _body: False)

    assert position_outbox.flush_position_snapshot_outbox() is False
    assert store.attempts == ["ps1"]
    assert store.delivered == []


def test_deploy_form_schema_omits_llm_api_key() -> None:
    schema = deploy_form_schema()
    keys = [f["key"] for f in schema["fields"]]
    assert "llm_api_key" not in keys
    assert "llm_provider" not in keys
    assert "llm_complexity" not in keys
    model = next(f for f in schema["fields"] if f["key"] == "model")
    assert [opt["value"] for opt in model["options"]] == [
        "grok-4.7",
        "gpt-6-sol",
        "DeepSeek-V4.1-Flash",
    ]
    status = next(f for f in schema["fields"] if f["key"] == "status")
    assert [opt["value"] for opt in status["options"]] == ["Active", "Paused"]


def test_new_agent_default_contains_every_agent_facing_tool() -> None:
    schema = deploy_form_schema()
    field = next(f for f in schema["fields"] if f["key"] == "tool_catalog")
    catalog_names = {tool["name"] for tool in schema["catalog"]["tools"]}

    assert set(DEFAULT_TOOL_CATALOG) == catalog_names
    assert set(field["default"]) == catalog_names


def test_selected_model_pins_one_foundry_model_for_every_loop_state() -> None:
    """A selected deployment must not vary across a trading loop's states."""
    from contracts.agent.model_profiles import AGENT_MODEL_IDS, model_binding_for_state

    for model in AGENT_MODEL_IDS:
        assert [
            model_binding_for_state(model, state).model
            for state in ("load_context", "reasoning", "decision")
        ] == [model, model, model]


def test_each_agent_model_thinks_hardest_where_the_trade_is_decided() -> None:
    from contracts.agent.model_profiles import AGENT_MODEL_IDS, reasoning_effort_for_state

    states = ("load_context", "reasoning", "decision")
    assert {
        model: [reasoning_effort_for_state(model, state) for state in states]
        for model in AGENT_MODEL_IDS
    } == {
        "grok-4.7": ["low", "low", "low"],
        "gpt-6-sol": ["medium", "high", "high"],
        "DeepSeek-V4.1-Flash": [None, None, None],
    }
    # A JSON repair thinks as hard as the stage it repairs.
    assert reasoning_effort_for_state("gpt-6-sol", "decision_repair") == "high"
    assert reasoning_effort_for_state("gpt-6-sol", "shortlist") is None


def test_retired_agent_models_run_on_their_replacement() -> None:
    from contracts.agent.model_profiles import normalize_agent_model

    assert normalize_agent_model("grok-4.6") == "grok-4.7"
    assert normalize_agent_model("FW-DeepSeek-V4-Pro") == "DeepSeek-V4.1-Flash"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "_store", JsonFileAgentStore(tmp_path))
    reg = AgentRegistry("secret-user")
    reg.create(_config_with_secret())
    return reg


@pytest.mark.asyncio
async def test_update_agent_config_ignores_secret_keys(registry, monkeypatch) -> None:
    config = registry.get("agent-secret")
    assert config is not None
    config.graphs = [GraphBinding(graph_id="g-mem-1", priority=1)]

    monkeypatch.setattr(
        "agents.lifecycle.sync_agent_routes",
        lambda _cfg, **kwargs: 0,
    )
    monkeypatch.setattr(registry, "_provision_memory_graphs", lambda _cfg, **_kw: None)

    updated, error, synced = await update_agent_config(
        registry,
        config,
        {
            "llm_api_key": "sk-should-not-stick",
            "api_key": "also-ignored",
            "proxy_secret": "nope",
            "user_prompt": "new prompt without leaking keys",
        },
    )
    assert error is None
    assert synced is True
    assert updated.user_prompt == "new prompt without leaking keys"
    api = updated.to_api_dict()
    assert "llm_api_key" not in api
    assert "sk-should-not-stick" not in str(api)
    assert not hasattr(updated, "_pending_llm_api_key")


def _no_op_sandbox_sync(monkeypatch, registry) -> None:
    monkeypatch.setattr(
        "agents.lifecycle.sync_agent_routes", lambda _cfg, **kwargs: 0
    )
    monkeypatch.setattr(registry, "_provision_memory_graphs", lambda _cfg, **_kw: None)


@pytest.mark.asyncio
async def test_update_agent_config_refuses_live_without_confirmation(
    registry, monkeypatch
) -> None:
    """Switching paper -> live must never touch the wallet unconfirmed."""
    config = registry.get("agent-secret")
    assert config is not None
    _no_op_sandbox_sync(monkeypatch, registry)

    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("wallet provisioning must not run without confirmation")

    monkeypatch.setattr(
        "trading.wallet_provisioning.provision_user_wallet", _fail_if_called
    )

    updated, error, synced = await update_agent_config(
        registry, config, {"trading_mode": "live"}
    )
    assert error == "Live mode places real CLOB orders. Confirm before switching."
    assert updated.trading_mode == "paper"


def _save_wallet_row(registry) -> str:
    """Persist a user-wallet row the way the explicit wallet route leaves it."""
    registry.save_user_wallet(
        privy_wallet_id="pw-1",
        signer_address="0x" + "a" * 40,
        wallet_address="0x" + "d" * 40,
    )
    return "0x" + "d" * 40


@pytest.mark.asyncio
async def test_update_agent_config_refuses_live_when_no_wallet_exists(
    registry, monkeypatch
) -> None:
    """Switching paper -> live must never create a wallet on its own."""
    config = registry.get("agent-secret")
    assert config is not None
    _no_op_sandbox_sync(monkeypatch, registry)

    updated, error, synced = await update_agent_config(
        registry, config, {"trading_mode": "live", "confirmed": True}
    )
    assert error == "Create your trading wallet before switching to live mode."
    assert updated.trading_mode == "paper"
    assert registry.load_user_wallet() is None


@pytest.mark.asyncio
async def test_update_agent_config_refuses_live_when_balance_unreadable(
    registry, monkeypatch
) -> None:
    """The solvency check fails closed: no verified balance, no live mode."""
    config = registry.get("agent-secret")
    assert config is not None
    _save_wallet_row(registry)
    _no_op_sandbox_sync(monkeypatch, registry)

    def _rpc_down(_address):
        raise OSError("rpc endpoint unreachable")

    monkeypatch.setattr("trading.wallet_balance.get_pusd_balance", _rpc_down)

    updated, error, synced = await update_agent_config(
        registry, config, {"trading_mode": "live", "confirmed": True}
    )
    assert error == "Could not verify your wallet's balance. Retry the switch in a moment."
    assert updated.trading_mode == "paper"


@pytest.mark.asyncio
async def test_update_agent_config_refuses_live_when_balance_is_short(
    registry, monkeypatch
) -> None:
    """An allocation the wallet cannot back is refused with the numbers."""
    config = registry.get("agent-secret")
    assert config is not None
    config.scoring_policy = ScoringPolicy.from_dict(
        {"starting_capital_usd": 100}
    )
    _save_wallet_row(registry)
    _no_op_sandbox_sync(monkeypatch, registry)

    monkeypatch.setattr(
        "trading.wallet_balance.get_pusd_balance", lambda _a: 10
    )

    updated, error, synced = await update_agent_config(
        registry, config, {"trading_mode": "live", "confirmed": True}
    )
    assert error is not None and "$100.00" in error and "$10.00" in error
    assert updated.trading_mode == "paper"


@pytest.mark.asyncio
async def test_update_agent_config_staying_live_needs_no_reconfirmation(
    registry, monkeypatch
) -> None:
    """A patch that leaves an already-live agent live must not touch the wallet."""
    config = registry.get("agent-secret")
    assert config is not None
    config.trading_mode = "live"
    config.wallet_address = "0x" + "d" * 40
    config.graphs = [GraphBinding(graph_id="g-mem-1", priority=1)]
    _no_op_sandbox_sync(monkeypatch, registry)

    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("an already-live agent must not be re-provisioned")

    monkeypatch.setattr(
        "trading.wallet_provisioning.provision_user_wallet", _fail_if_called
    )

    updated, error, synced = await update_agent_config(
        registry, config, {"trading_mode": "live", "trading_paused": False}
    )
    assert error is None
    assert updated.trading_mode == "live"


@pytest.mark.asyncio
async def test_provision_stays_testing_when_model_mirror_fails(registry, monkeypatch) -> None:
    """Pooled provision that cannot mirror the LLM columns stays Test-hing
    with no live routes instead of silently activating against a bad row."""
    config = registry.get("agent-secret")
    assert config is not None

    class FakeManager:
        enabled = True

        async def provision(self, *_args, **_kwargs):
            return ProvisionResult(
                model=None,
                created=True,
                error="upsert model binding failed: 400",
            )

    class FakeStore:
        def __init__(self):
            self.disabled = []

        def disable_agent_routes(self, user_id, agent_id):
            self.disabled.append((user_id, agent_id))

    store = FakeStore()

    monkeypatch.setattr(
        "agents.lifecycle.get_sandbox_manager",
        lambda: FakeManager(),
    )
    monkeypatch.setattr(
        "agents.lifecycle.get_route_store",
        lambda require=False: store,
    )
    monkeypatch.setattr(
        "agents.lifecycle.sync_agent_routes",
        lambda _config, **_kwargs: 0,
    )
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion",
        lambda _payload: False,
    )

    updated, error = await provision_agent_runtime(
        registry,
        config,
    )

    assert error == "upsert model binding failed: 400"
    assert updated.status == "Testing"
    assert store.disabled == [(config.user_id, config.agent_id)]


@pytest.mark.asyncio
async def test_provision_stays_testing_when_model_binding_is_missing(
    registry, monkeypatch
) -> None:
    """A successful call without its durable model binding is not provisioned."""
    config = registry.get("agent-secret")
    assert config is not None

    class FakeManager:
        async def provision(self, *_args, **_kwargs):
            return ProvisionResult(model=None, created=True, error=None)

    class FakeStore:
        def disable_agent_routes(self, *_args):
            return 0

    monkeypatch.setattr(
        "agents.lifecycle.get_sandbox_manager", lambda: FakeManager()
    )
    monkeypatch.setattr(
        "agents.lifecycle.get_route_store",
        lambda require=False: FakeStore(),
    )
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion", lambda _payload: True
    )

    updated, error = await provision_agent_runtime(registry, config)

    assert error == "model binding was not created"
    assert updated.status == "Testing"


@pytest.mark.asyncio
async def test_provision_activates_after_route_publish(registry, monkeypatch) -> None:
    """Pooled provision: mirror the model, publish routes, then go Active."""
    config = registry.get("agent-secret")
    assert config is not None
    config.status = "Testing"

    class FakeManager:
        enabled = True

        async def provision(self, *_args, **_kwargs):
            return ProvisionResult(
                model=SimpleNamespace(),
                created=True,
                error=None,
            )

    monkeypatch.setattr(
        "agents.lifecycle.get_sandbox_manager",
        lambda: FakeManager(),
    )
    monkeypatch.setattr(
        "agents.lifecycle.get_route_store",
        lambda require=False: None,
    )
    monkeypatch.setattr(
        "agents.lifecycle.sync_agent_routes",
        lambda _config, **_kwargs: 1,
    )
    monkeypatch.setattr(
        "agents.lifecycle.assign_triggers_to_agent",
        lambda **_kwargs: None,
    )

    updated, error = await provision_agent_runtime(
        registry,
        config,
    )

    assert error is None
    assert updated.status == "Active"
    assert registry.get(config.agent_id).status == "Active"


@pytest.mark.asyncio
async def test_provision_pushes_testing_then_active_routes(
    registry, monkeypatch
) -> None:
    """Create first publishes a Testing snapshot, then the Active route set."""
    config = registry.get("agent-secret")
    assert config is not None
    config.status = "Testing"
    config.enabled_triggers = ["trigger-1"]
    calls: list[tuple] = []

    class FakeManager:
        enabled = True

        async def provision(self, *_args, **_kwargs):
            return ProvisionResult(model=SimpleNamespace(), created=True, error=None)

    def capture_push(cfg):
        calls.append(("config", cfg.status))
        return True

    def capture_sync(cfg, **kwargs):
        calls.append(("routes", cfg.status, bool(kwargs.get("require_ingestion_refresh"))))
        return 1

    monkeypatch.setattr("agents.lifecycle.get_sandbox_manager", lambda: FakeManager())
    monkeypatch.setattr("agents.lifecycle.get_route_store", lambda require=False: object())
    monkeypatch.setattr("agents.lifecycle.push_config_snapshot", capture_push)
    monkeypatch.setattr("agents.lifecycle.sync_agent_routes", capture_sync)
    monkeypatch.setattr("agents.lifecycle.assign_triggers_to_agent", lambda **_k: None)
    refreshes: list[dict] = []
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion",
        lambda payload: refreshes.append(dict(payload)) or True,
    )
    monkeypatch.setattr("fleet.ingestion_client.ingestion_base_url", lambda: "https://dispatcher.test")

    updated, error = await provision_agent_runtime(registry, config)

    assert error is None
    assert updated.status == "Active"
    assert calls[0] == ("config", "Testing")
    assert calls[-1] == ("routes", "Active", True)
    assert any(
        r.get("action") == "agent_status"
        and r.get("agent_status") == "active"
        and r.get("agent_id") == config.agent_id
        for r in refreshes
    )


@pytest.mark.asyncio
async def test_provision_pushes_active_agent_status_after_active_write(
    registry, monkeypatch
) -> None:
    """Create must push agent_status=active after the Active write.

    Hydrate defaulting a missing status to active is a drift backstop, not
    the create handoff — the dispatcher would stay on Testing without this.
    """
    config = registry.get("agent-secret")
    assert config is not None
    config.status = "Testing"
    config.enabled_triggers = ["trigger-1"]
    refreshes: list[dict] = []

    class FakeManager:
        enabled = True

        async def provision(self, *_args, **_kwargs):
            return ProvisionResult(model=SimpleNamespace(), created=True, error=None)

    monkeypatch.setattr("agents.lifecycle.get_sandbox_manager", lambda: FakeManager())
    monkeypatch.setattr("agents.lifecycle.get_route_store", lambda require=False: object())
    monkeypatch.setattr("agents.lifecycle.push_config_snapshot", lambda _cfg: True)
    monkeypatch.setattr("agents.lifecycle.sync_agent_routes", lambda _cfg, **_k: 1)
    monkeypatch.setattr("agents.lifecycle.assign_triggers_to_agent", lambda **_k: None)
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion",
        lambda payload: refreshes.append(dict(payload)) or True,
    )
    monkeypatch.setattr(
        "fleet.ingestion_client.ingestion_base_url", lambda: "https://dispatcher.test"
    )

    updated, error = await provision_agent_runtime(registry, config)

    assert error is None
    assert updated.status == "Active"
    status_pushes = [r for r in refreshes if r.get("action") == "agent_status"]
    assert status_pushes[-1]["agent_status"] == "active"
    assert status_pushes[-1]["agent_id"] == config.agent_id


@pytest.mark.asyncio
async def test_provision_does_not_succeed_when_active_push_fails(
    registry, monkeypatch
) -> None:
    config = registry.get("agent-secret")
    assert config is not None
    config.status = "Testing"
    config.enabled_triggers = ["trigger-1"]

    class FakeManager:
        async def provision(self, *_args, **_kwargs):
            return ProvisionResult(model=SimpleNamespace(), created=True, error=None)

    def fail_sync(*_args, **_kwargs):
        raise RuntimeError("dispatcher 503")

    monkeypatch.setattr("agents.lifecycle.get_sandbox_manager", lambda: FakeManager())
    monkeypatch.setattr("agents.lifecycle.get_route_store", lambda require=False: object())
    monkeypatch.setattr("agents.lifecycle.push_config_snapshot", lambda _cfg: True)
    monkeypatch.setattr("agents.lifecycle.sync_agent_routes", fail_sync)
    monkeypatch.setattr("agents.lifecycle.assign_triggers_to_agent", lambda **_k: None)
    monkeypatch.setattr("agents.lifecycle.refresh_ingestion", lambda _payload: True)
    monkeypatch.setattr("fleet.ingestion_client.ingestion_base_url", lambda: "https://dispatcher.test")

    updated, error = await provision_agent_runtime(registry, config)

    assert error is not None
    assert "route sync failed" in error
    assert updated.status != "Active" or error.startswith("route sync")


def test_position_push_failure_is_not_a_successful_callback() -> None:
    """Dispatcher rejection of the post-persist book is not a 2xx/success path."""
    from pathlib import Path

    # Both position writers live here now: paper booking answers 502, the live
    # entry commit raises. The run callback in internal_runtime writes no book.
    trading = (Path(__file__).resolve().parents[3] / "app" / "api" / "routers" / "internal_trading.py").read_text(
        encoding="utf-8"
    )
    assert "dispatcher did not accept the position snapshot" in trading
    assert "status_code=502" in trading
    assert "raise RuntimeError" in trading


@pytest.mark.asyncio
async def test_provision_does_not_activate_when_trigger_assignment_fails(
    registry, monkeypatch
) -> None:
    """A selected trigger must attach before its agent can become Active."""
    config = registry.get("agent-secret")
    assert config is not None
    config.status = "Testing"
    config.enabled_triggers = ["trigger-1"]
    calls: list[str] = []

    class FakeManager:
        async def provision(self, *_args, **_kwargs):
            calls.append("model_binding")
            return ProvisionResult(model=SimpleNamespace(), created=True, error=None)

    class FakeStore:
        def disable_agent_routes(self, *_args):
            calls.append("disable_routes")
            return 0

    def fail_assignment(**_kwargs):
        calls.append("assign_trigger")
        raise RuntimeError("trigger write rejected")

    def fail_if_routes_publish(*_args, **_kwargs):
        raise AssertionError("routes must not publish before trigger assignment")

    monkeypatch.setattr(
        "agents.lifecycle.get_sandbox_manager", lambda: FakeManager()
    )
    monkeypatch.setattr(
        "agents.lifecycle.get_route_store",
        lambda require=False: FakeStore(),
    )
    monkeypatch.setattr(
        "agents.lifecycle.assign_triggers_to_agent", fail_assignment
    )
    monkeypatch.setattr(
        "agents.lifecycle.sync_agent_routes",
        fail_if_routes_publish,
    )
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion", lambda _payload: True
    )

    updated, error = await provision_agent_runtime(registry, config)

    assert error == "trigger assignment failed: trigger write rejected"
    assert updated.status == "Testing"
    assert calls == ["model_binding", "assign_trigger", "disable_routes"]


def test_create_rejects_missing_graph_provision_ids(registry, monkeypatch) -> None:
    """A graph provision that returns no IDs cannot leave a deployable config."""
    registry._zep = object()
    config = AgentConfig(
        user_id="secret-user",
        agent_id="agent-missing-provision-id",
        name="MissingProvisionId",
        graphs=[GraphBinding(graph_id="graph-1", priority=1)],
    )
    monkeypatch.setattr(registry, "_provision_memory_graphs", lambda _config, **_kw: None)

    with pytest.raises(
        store_module.AgentStoreError,
        match="Knowledge-graph provisioning did not return an ID",
    ):
        registry.create(config)

    assert registry.get(config.agent_id) is None


def test_create_removes_partial_row_when_config_write_fails(registry, monkeypatch) -> None:
    """A config failure after a registry insert leaves no retry-blocking row."""
    deleted: list[str] = []
    rows: set[str] = set()

    class PartialWriteStore:
        def load(self, _user_id):
            return []

        def load_open_markets(self, _user_id):
            return {}

        def upsert(self, candidate):
            rows.add(candidate.agent_id)
            raise RuntimeError("agent_configs rejected the row")

        def delete(self, _user_id, agent_id):
            deleted.append(agent_id)
            rows.discard(agent_id)

    config = AgentConfig(
        user_id="secret-user",
        agent_id="agent-config-write-failure",
        name="ConfigWriteFailure",
    )
    monkeypatch.setattr(registry, "_store", PartialWriteStore())

    with pytest.raises(
        store_module.AgentStoreError,
        match="Could not save the agent configuration",
    ):
        registry.create(config)

    assert deleted == ["agent-config-write-failure"]
    assert rows == set()


def test_route_sync_rejects_selected_trigger_without_provider_id(monkeypatch) -> None:
    """A route cannot be deployed with only a Conduence trigger ID."""
    config = AgentConfig(
        user_id="route-user",
        agent_id="agent-route",
        name="RouteBot",
        enabled_triggers=["trigger-without-provider"],
    )

    class FakeStore:
        def upsert_route(self, **_kwargs):
            raise AssertionError("missing provider IDs must not create routes")

    monkeypatch.setattr(
        "agents.lifecycle.get_route_store",
        lambda require=False: FakeStore(),
    )
    monkeypatch.setattr(
        "agents.lifecycle.list_user_triggers",
        lambda _user_id: [
            AgentTriggerLink(
                user_id="route-user",
                trigger_id="trigger-without-provider",
                newsliquid_strategy_id=None,
            )
        ],
    )

    with pytest.raises(RuntimeError, match="missing provider strategy IDs"):
        sync_agent_routes(config, enabled=True, require_ingestion_refresh=True)


def test_strict_route_sync_reports_ingestion_refresh_failure(monkeypatch) -> None:
    config = AgentConfig(
        user_id="route-user",
        agent_id="agent-route",
        name="RouteBot",
        enabled_triggers=["strat-1"],
    )

    class FakeStore:
        def disable_agent_routes(self, *_args):
            return 0

        def upsert_route(self, **kwargs):
            return TriggerSandboxRoute(
                user_id=kwargs["user_id"],
                agent_id=kwargs["agent_id"],
                trigger_id=kwargs["trigger_id"],
                provider_strategy_id=kwargs["provider_strategy_id"],
                enabled=kwargs["enabled"],
            )

    monkeypatch.setattr(
        "agents.lifecycle.get_route_store",
        lambda require=False: FakeStore(),
    )
    monkeypatch.setattr(
        "agents.lifecycle.list_user_triggers",
        lambda _user_id: [
            AgentTriggerLink(
                user_id="route-user",
                trigger_id="strat-1",
                agent_id="agent-route",
                newsliquid_strategy_id=123,
            )
        ],
    )
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion",
        lambda _payload: False,
    )

    with pytest.raises(RuntimeError, match="route push failed for provider"):
        sync_agent_routes(config, require_ingestion_refresh=True)


@pytest.mark.asyncio
async def test_deleting_an_agent_removes_its_route_rows_not_just_disables_them(
    monkeypatch,
) -> None:
    """A disabled row still names an agent_registry row that no longer exists."""
    from agents import lifecycle as lifecycle_module

    calls: list[str] = []

    class _Store:
        def delete_routes_for_agent(self, user_id, agent_id) -> int:
            calls.append(f"delete:{user_id}:{agent_id}")
            return 2

        def disable_agent_routes(self, _user_id, _agent_id) -> int:
            calls.append("disable")
            return 0

        def delete_model_binding(self, _user_id, _agent_id) -> None:
            calls.append("delete_model_binding")

    class _Store2:
        def delete_open_markets_for_agent(self, _user_id, _agent_id) -> None:
            calls.append("delete_markets")

    class _Registry:
        user_id = "del-user"
        _store = _Store2()

        def list_agents(self):
            return []

        def delete(self, agent_id: str) -> None:
            calls.append(f"registry_delete:{agent_id}")

    config = AgentConfig(
        user_id="del-user",
        agent_id="agent-del",
        name="DelBot",
    )
    monkeypatch.setattr(lifecycle_module, "get_route_store", lambda **_k: _Store())
    monkeypatch.setattr(lifecycle_module, "refresh_ingestion", lambda _p: True)
    monkeypatch.setattr(lifecycle_module, "list_user_triggers", lambda _u: [])
    monkeypatch.setattr(
        lifecycle_module, "trigger_store", lambda: SimpleNamespace(upsert=lambda _l: _l)
    )
    await lifecycle_module.delete_agent(_Registry(), config)

    assert "delete:del-user:agent-del" in calls
    assert "disable" not in calls


def test_pausing_removes_the_agent_from_the_mapping_table(monkeypatch) -> None:
    """A paused agent must stop being fanned out to, not be waked then rejected."""
    config = AgentConfig(
        user_id="pause-user",
        agent_id="agent-pause",
        name="PauseBot",
        enabled_triggers=["t1"],
    )
    pushed: list[dict] = []

    class _Store:
        def __init__(self) -> None:
            self.disabled: list[tuple[str, str]] = []

        def disable_agent_routes(self, user_id, agent_id) -> int:
            self.disabled.append((user_id, agent_id))
            return 1

    store = _Store()
    monkeypatch.setattr(
        "agents.lifecycle.get_route_store", lambda require=False: store
    )
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion",
        lambda payload: pushed.append(dict(payload)) or True,
    )

    assert sync_agent_routes(config, enabled=False) == 1
    assert store.disabled == [("pause-user", "agent-pause")]
    assert pushed == [{"action": "remove_agent", "agent_id": "agent-pause"}]


def test_a_paused_status_alone_disables_routes(monkeypatch) -> None:
    """Low-CP and billing pauses call sync_agent_routes with no explicit flag."""
    config = AgentConfig(
        user_id="paused-status-user",
        agent_id="agent-paused-status",
        name="PausedBot",
        enabled_triggers=["t1"],
        status="Paused",
    )

    class _Store:
        def __init__(self) -> None:
            self.disabled = 0

        def disable_agent_routes(self, _user_id, _agent_id) -> int:
            self.disabled += 1
            return 1

        def reconcile_agent_trigger_routes(self, **_kwargs):
            raise AssertionError("a paused agent must not be given live routes")

    store = _Store()
    monkeypatch.setattr(
        "agents.lifecycle.get_route_store", lambda require=False: store
    )
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion", lambda _payload: True
    )

    assert sync_agent_routes(config) == 1
    assert store.disabled == 1


def test_route_push_carries_the_persisted_route_version(monkeypatch) -> None:
    """The mapping table drops an upsert older than the entry it holds."""
    config = AgentConfig(
        user_id="version-user",
        agent_id="agent-version",
        name="VersionBot",
        enabled_triggers=["t1"],
    )

    class _Store:
        def reconcile_agent_trigger_routes(self, **_kwargs) -> int:
            return 1

        def list_agent_routes(self, _user_id, _agent_id):
            return [
                TriggerSandboxRoute(
                    user_id="version-user",
                    agent_id="agent-version",
                    trigger_id="t1",
                    provider_strategy_id=123,
                    route_version=7,
                )
            ]

    pushed: list[dict] = []
    monkeypatch.setattr(
        "agents.lifecycle.get_route_store", lambda require=False: _Store()
    )
    monkeypatch.setattr(
        "agents.lifecycle.list_user_triggers",
        lambda _user_id: [
            AgentTriggerLink(
                user_id="version-user", trigger_id="t1", newsliquid_strategy_id=123
            )
        ],
    )
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion",
        lambda payload: pushed.append(dict(payload)) or True,
    )

    assert sync_agent_routes(config, require_ingestion_refresh=True) == 1
    assert [entry["action"] for entry in pushed] == ["upsert"]
    assert pushed[0]["route_version"] == 7
    assert pushed[0]["trigger_id"] == "t1"


def test_route_reconciliation_matches_selection_without_touching_sibling(
    monkeypatch,
) -> None:
    """Deselection removes only this agent's route; shared sibling fan-out stays."""
    config = AgentConfig(
        user_id="route-user",
        agent_id="agent-a",
        name="RouteBot",
        enabled_triggers=["t1", "t2"],
    )

    class _Store:
        def __init__(self) -> None:
            self.rows = {
                "agent-a": [
                    TriggerSandboxRoute(
                        user_id="route-user",
                        agent_id="agent-a",
                        trigger_id="stale",
                        provider_strategy_id=999,
                    )
                ],
                "agent-b": [
                    TriggerSandboxRoute(
                        user_id="route-user",
                        agent_id="agent-b",
                        trigger_id="t1",
                        provider_strategy_id=123,
                    )
                ],
            }

        def reconcile_agent_trigger_routes(self, *, agent_id, routes, **_kwargs):
            self.rows[agent_id] = [
                TriggerSandboxRoute(
                    user_id="route-user",
                    agent_id=agent_id,
                    trigger_id=row["trigger_id"],
                    provider_strategy_id=row["provider_strategy_id"],
                    enabled=row["enabled"],
                )
                for row in routes
            ]
            return len(routes)

        def list_agent_routes(self, _user_id, agent_id):
            return list(self.rows.get(agent_id, []))

    store = _Store()
    links = [
        AgentTriggerLink(
            user_id="route-user",
            trigger_id="t1",
            newsliquid_strategy_id=123,
        ),
        AgentTriggerLink(
            user_id="route-user",
            trigger_id="t2",
            newsliquid_strategy_id=456,
        ),
    ]
    monkeypatch.setattr(
        "agents.lifecycle.get_route_store",
        lambda require=False: store,
    )
    monkeypatch.setattr(
        "agents.lifecycle.list_user_triggers", lambda _user_id: links
    )
    monkeypatch.setattr(
        "agents.lifecycle.refresh_ingestion", lambda _payload: True
    )

    assert sync_agent_routes(config, require_ingestion_refresh=True) == 2
    config.enabled_triggers = ["t2"]
    assert sync_agent_routes(config, require_ingestion_refresh=True) == 1
    assert [row.trigger_id for row in store.rows["agent-a"]] == ["t2"]
    assert [row.trigger_id for row in store.rows["agent-b"]] == ["t1"]


def test_per_agent_sandbox_helpers_are_gone() -> None:
    """Nothing addresses a single agent's own VM any more.

    The whole per-user fleet is retired: no module models a per-user capacity
    ladder, and the manager keeps only what provisions and checks a shared
    pool node. A method that came back here would be a caller that thinks it
    can reach one agent's sandbox -- on a pool node that is somebody else's.
    """
    import importlib

    import fleet.manager as manager

    for gone in ("fleet.capacity", "fleet.fair_share"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(gone)

    assert not hasattr(manager, "sandbox_name_for")
    assert not hasattr(manager, "_sandbox_env")
    assert not hasattr(manager.SandboxManager, "_provision_inner")
    assert not hasattr(manager.SandboxManager, "swap_sandbox")
    # Dead control-plane surface: every one of these addressed a VM the
    # control plane believed it owned.
    for method in (
        "push_config",
        "push_state",
        "running_wakes",
        "deliver_wake",
        "wake",
        "interrupt",
        "forget_agent",
        "delete_sandbox",
    ):
        assert not hasattr(manager.SandboxManager, method), method


async def _true() -> bool:
    return True


@pytest.mark.asyncio
async def test_a_stale_orchestrator_image_tag_is_reported_at_boot(monkeypatch) -> None:
    """A pinned tag that no longer exists must not wait for a customer to find it."""
    from fleet.manager import SandboxManager

    manager = SandboxManager()
    manager._enabled = True

    class _Gone:
        @staticmethod
        async def get(_name):
            raise RuntimeError("404 sandbox not found")

    monkeypatch.setitem(
        sys.modules, "blaxel.core", SimpleNamespace(SandboxInstance=_Gone)
    )
    result = await manager.verify_orchestrator_image()
    assert result["ok"] is False
    assert result["checked"] is True
    assert "404" in result["error"]


async def _false() -> bool:
    return False


@pytest.mark.asyncio
async def test_editing_a_paused_agent_saves_without_a_sandbox_handshake(
    monkeypatch,
) -> None:
    """There is no VM to push config to,so a paused agent's edit is a plain
    durable save — no "sandbox did not accept" error can exist any more."""
    from agents import lifecycle as lifecycle_module

    monkeypatch.setattr(lifecycle_module, "sync_agent_routes", lambda _c, **_k: 1)
    monkeypatch.setattr(lifecycle_module, "get_route_store", lambda **_k: None)

    class _Registry:
        user_id = "sb-1"

        def update(self, _config, **_kw):
            return None

        def get(self, _agent_id):
            return None

    for state in ("Paused", "Active"):
        config = _config_with_secret()
        config.status = state
        config.graphs = [GraphBinding(graph_id="graph-1", priority=1)]
        config.sync_primary_graph_fields()
        _cfg, err, synced = await lifecycle_module.update_agent_config(
            _Registry(), config, {"user_prompt": "edited"}
        )
        assert synced is True
        assert err is None, f"a {state} agent edit must not report a failed save: {err!r}"
        assert _cfg.user_prompt == "edited"


# --- sandbox pool allocator -------------------------------------------------


def test_a_failed_position_read_does_not_tell_the_sandbox_the_book_is_empty(
    monkeypatch,
) -> None:
    """Regression: a Supabase blip used to send ``open_positions: []``.

    This payload rides along with an ORDINARY config edit (update_agent_config
    — e.g. saving a Kelly fraction) and with Resume. ``_apply_state_payload``
    rewrites the book whenever ``open_positions`` is a list, and an empty list
    is indistinguishable from "genuinely flat" — so a failed read told the
    sandbox it held nothing. It would then neither close those positions nor
    veto re-entering a market it already held.

    Omitting the key is what makes the consumer's ``isinstance(..., list)``
    guard work.
    """
    import agents.lifecycle as lifecycle

    class _Boom:
        def __init__(self, *a, **k):
            pass

        def list_simulated_positions(self, **k):
            raise RuntimeError("supabase 503")

        def realized_summary(self, **k):
            return {"realized_pnl_usd": 42.0}

    monkeypatch.setattr(lifecycle, "AgentRegistry", _Boom)
    payload = lifecycle.open_positions_state_payload(_Config())

    assert "open_positions" not in payload
    # Banked P&L has its own guard: sharing one try meant a positions failure
    # also reset equity to starting capital.
    assert payload["realized_pnl_usd"] == 42.0


def test_a_successful_read_still_reseeds_the_book(monkeypatch) -> None:
    import agents.lifecycle as lifecycle

    class _Ok:
        def __init__(self, *a, **k):
            pass

        def list_simulated_positions(self, **k):
            return [_Position()]

        def realized_summary(self, **k):
            return {"realized_pnl_usd": 42.0}

    monkeypatch.setattr(lifecycle, "AgentRegistry", _Ok)
    payload = lifecycle.open_positions_state_payload(_Config())

    assert [p["position_id"] for p in payload["open_positions"]] == ["p1"]
    assert payload["position_version"] == 123


def test_max_slots_normalization_clamps_to_the_bounds_the_editor_advertises() -> None:
    """Zero and garbage must fall back to the default, not stop the agent.

    This value reaches the dispatcher's admission gate and, from there, the
    dispatcher's memory. Two bounds matter more than the literature: a zero or
    a missing field must not silently halt trading, and a typo must not aim an
    unbounded fan-out at the fleet.
    """
    from agents.config import (
        DEFAULT_AGENT_MAX_SLOTS,
        MAX_AGENT_MAX_SLOTS,
        normalize_max_slots,
    )

    assert normalize_max_slots(5) == 5
    assert normalize_max_slots(0) == DEFAULT_AGENT_MAX_SLOTS
    assert normalize_max_slots(-3) == DEFAULT_AGENT_MAX_SLOTS
    assert normalize_max_slots(None) == DEFAULT_AGENT_MAX_SLOTS
    assert normalize_max_slots("garbage") == DEFAULT_AGENT_MAX_SLOTS
    assert normalize_max_slots(5000) == MAX_AGENT_MAX_SLOTS
    assert normalize_max_slots("64") == 64


def test_max_slots_survives_the_config_round_trip() -> None:
    """The dispatcher endpoint and its editor screen both lean on these."""
    from agents.config import AgentConfig, normalize_max_slots

    created = AgentConfig(
        user_id="u1", agent_id="a1", name="A1", max_slots=12
    )
    assert created.max_slots == 12

    replayed = AgentConfig.from_dict(created.to_registry_dict())
    assert replayed.max_slots == 12
    assert created.to_api_dict()["max_slots"] == 12

    legacy = AgentConfig.from_dict({"user_id": "u1", "agent_id": "a9", "name": "old"})
    assert legacy.max_slots == normalize_max_slots(None)


@pytest.mark.asyncio
async def test_health_check_retries_a_booting_worker_until_it_answers(
    monkeypatch,
) -> None:
    """A transient connection refusal must not persist an otherwise-ready VM unhealthy."""
    from fleet.manager import SandboxManager

    attempts = {"fetch": 0}

    class _Sandbox:
        async def fetch(self, *_args, **_kwargs):
            attempts["fetch"] += 1
            if attempts["fetch"] < 3:
                raise ConnectionRefusedError("worker booting")
            return SimpleNamespace(status_code=200)

    class _SandboxInstance:
        @staticmethod
        async def get(_name):
            return _Sandbox()

    manager = SandboxManager()
    manager._enabled = True
    monkeypatch.setenv("BLAXEL_HEALTH_RETRY_DELAY_S", "0.001")
    monkeypatch.setitem(
        sys.modules,
        "blaxel.core",
        SimpleNamespace(SandboxInstance=_SandboxInstance),
    )

    assert await manager.health_check("orch-user-ready", timeout_s=0.05) is True
    assert attempts["fetch"] == 3
    assert "orch-user-ready" not in manager._health_errors


@pytest.mark.asyncio
async def test_provision_mirrors_only_the_model_binding(monkeypatch) -> None:
    """Pooled provision writes the LLM mirror with no VM shaped fields."""
    from fleet.manager import SandboxManager
    from agents.config import AgentConfig
    import fleet.manager as manager_module

    saved: list = []

    class _Store:
        def upsert_model_binding(self, binding):
            saved.append(binding)
            return binding

    monkeypatch.setattr(manager_module, "get_route_store", lambda **_: _Store())
    manager = SandboxManager()
    agent_b = AgentConfig(
        user_id="count-user",
        agent_id="agent-b",
        name="B",
        user_prompt="b",
        llm_provider="openai",
        model="gpt-5-mini",
    )
    result = await manager.provision(agent_b, llm_provider="openai", model="gpt-5-mini")
    assert result.error is None
    assert result.created is True
    assert saved[0].llm_provider == "openai"
    assert saved[0].model == "gpt-5-mini"


@pytest.mark.asyncio
async def test_resume_persists_active_before_syncing_routes(monkeypatch) -> None:
    """Single durable status write reopens the gate; routes follow it."""
    import agents.lifecycle as lifecycle_module

    monkeypatch.setattr(lifecycle_module, "_wallet_exceeds_resume_min", lambda _u: True)
    monkeypatch.setattr(
        lifecycle_module,
        "restore_agent_provider_strategies",
        lambda *_a, **_k: 0,
    )

    events: list[str] = []

    class _Registry:
        def update(self, _config):
            events.append("registry_update")

    def _sync_routes(_config, **_kwargs) -> int:
        events.append("routes")
        return 1

    config = _config_with_secret()
    config.status = "Paused"
    monkeypatch.setattr(lifecycle_module, "get_route_store", lambda **_k: None)
    monkeypatch.setattr(lifecycle_module, "sync_agent_routes", _sync_routes)

    updated, error, changed = await lifecycle_module.resume_agent_runtime(
        _Registry(), config
    )

    assert error is None
    assert changed is True
    assert updated.status == "Active"
    assert updated.pause_reason == ""
    assert (events.index("registry_update"), events.index("routes")) == (0, 1)


@pytest.mark.asyncio
async def test_pause_persists_status_and_closes_the_dispatch_gate(monkeypatch) -> None:
    """One durable status write; gate-close push first, then route teardown —
    no sandbox handshake, no compare-and-set."""
    import agents.lifecycle as lifecycle_module

    torn_down: list[tuple[str, str]] = []
    monkeypatch.setattr(
        lifecycle_module,
        "disable_agent_provider_strategies",
        lambda user_id, agent_id: torn_down.append((user_id, agent_id)),
    )

    class _Registry:
        def update(self, _config):
            configs.append(_config.status)

    configs: list[str] = []
    refreshes: list[dict] = []

    class _Store:
        def __init__(self):
            self.disabled: list[tuple[str, str]] = []

        def disable_agent_routes(self, user_id, agent_id):
            self.disabled.append((user_id, agent_id))
            return 1

    store = _Store()
    config = _config_with_secret()
    config.status = "Active"
    monkeypatch.setattr(lifecycle_module, "get_route_store", lambda **_k: store)
    monkeypatch.setattr(
        lifecycle_module, "refresh_ingestion", lambda p: refreshes.append(dict(p))
    )

    updated, error, changed = await lifecycle_module.pause_agent_runtime(
        _Registry(), config
    )
    assert error is None
    assert changed is True
    assert updated.status == "Paused"
    assert configs == ["Paused"]
    assert torn_down == [("secret-user", "agent-secret")]
    assert store.disabled == [("secret-user", "agent-secret")]
    # Gate close first, then the teardown's remove_agent.
    assert [r["action"] for r in refreshes] == ["agent_status", "remove_agent"]
    assert refreshes[0]["agent_status"] == "paused"


async def _true() -> bool:
    return True


@pytest.mark.asyncio
async def test_a_stale_orchestrator_image_tag_is_reported_at_boot(monkeypatch) -> None:
    """A pinned tag that no longer exists must not wait for a customer to find it."""
    from fleet.manager import SandboxManager

    manager = SandboxManager()
    manager._enabled = True

    class _Gone:
        @staticmethod
        async def get(_name):
            raise RuntimeError("404 sandbox not found")

    monkeypatch.setitem(
        sys.modules, "blaxel.core", SimpleNamespace(SandboxInstance=_Gone)
    )
    result = await manager.verify_orchestrator_image()
    assert result["ok"] is False
    assert result["checked"] is True
    assert "404" in result["error"]


async def _false() -> bool:
    return False


@pytest.mark.asyncio
async def test_editing_a_paused_agent_saves_without_a_sandbox_handshake(
    monkeypatch,
) -> None:
    """There is no VM to push config to,so a paused agent's edit is a plain
    durable save — no "sandbox did not accept" error can exist any more."""
    from agents import lifecycle as lifecycle_module

    monkeypatch.setattr(lifecycle_module, "sync_agent_routes", lambda _c, **_k: 1)
    monkeypatch.setattr(lifecycle_module, "get_route_store", lambda **_k: None)

    class _Registry:
        user_id = "sb-1"

        def update(self, _config, **_kw):
            return None

        def get(self, _agent_id):
            return None

    for state in ("Paused", "Active"):
        config = _config_with_secret()
        config.status = state
        config.graphs = [GraphBinding(graph_id="graph-1", priority=1)]
        config.sync_primary_graph_fields()
        _cfg, err, synced = await lifecycle_module.update_agent_config(
            _Registry(), config, {"user_prompt": "edited"}
        )
        assert synced is True
        assert err is None, f"a {state} agent edit must not report a failed save: {err!r}"
        assert _cfg.user_prompt == "edited"


# --- sandbox pool allocator -------------------------------------------------


class _Position:
    def to_dict(self):
        return {"position_id": "p1", "condition_id": "0x1", "status": "open"}


class _Config:
    agent_id = "a1"
    user_id = "u1"
    updated_at = 123


def test_a_pool_sandbox_env_never_names_one_owner() -> None:
    """USER_ID on a shared VM is the single-tenant assumption pooling removes;
    MAX_CONCURRENT_WAKES must be the node's whole slot count, since the
    allocator has already refused anything beyond it."""
    from fleet.manager import _pool_sandbox_env

    pooled = _pool_sandbox_env(pool_index=2, memory_mb=2048, total_slots=10)

    assert "USER_ID" not in pooled
    assert pooled["POOL_INDEX"] == "2"
    assert pooled["MAX_CONCURRENT_WAKES"] == "10"
    shared = {"UNIFIED_MCP_URL", "CONTROL_PLANE_URL", "WAKE_AUTH_TOKEN", "WAKE_PORT"}
    assert shared <= set(pooled)
    # The role marker the worker image reads. USER_SANDBOX_RUNTIME was the
    # per-user name and is no longer stamped; readers still accept it so a
    # pool VM on a previous image keeps executing live orders.
    assert pooled["POOL_SANDBOX_RUNTIME"] == "1"
    assert "USER_SANDBOX_RUNTIME" not in pooled


def test_pool_sandbox_env_forwards_llm_timeouts(monkeypatch) -> None:
    """Without these stamps the worker keeps the code defaults and never sees
    a stall budget or ceiling the fleet env overrides."""
    from fleet.manager import _pool_sandbox_env

    monkeypatch.setenv("LLM_GROK_STALL_TIMEOUT_S", "240")
    monkeypatch.setenv("LLM_CALL_CEILING_TIMEOUT_S", "900")
    monkeypatch.delenv("LLM_GPT_STALL_TIMEOUT_S", raising=False)
    monkeypatch.delenv("LLM_STALL_TIMEOUT_S", raising=False)

    pooled = _pool_sandbox_env(pool_index=0, memory_mb=2048, total_slots=4)

    assert pooled["LLM_GROK_STALL_TIMEOUT_S"] == "240"
    assert pooled["LLM_CALL_CEILING_TIMEOUT_S"] == "900"
    assert "LLM_GPT_STALL_TIMEOUT_S" not in pooled
    assert "LLM_STALL_TIMEOUT_S" not in pooled


# ---------------------------------------------------------------------------
# Control plane -> dispatcher open-positions push (run-persist side effect)
# ---------------------------------------------------------------------------


class _FakeDispatcherResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


class _FakeDispatcherClient:
    """httpx.Client stand-in: records one POST, replies with a fixed status."""

    def __init__(self, *args, response: _FakeDispatcherResponse, **kwargs) -> None:
        del args, kwargs
        self._response = response
        self.sent: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        return None

    def post(self, url, *, headers, json):
        self.sent = {"url": url, "headers": headers, "body": json}
        return self._response


def _fake_dispatcher_client(
    monkeypatch: pytest.MonkeyPatch,
    response: _FakeDispatcherResponse,
) -> _FakeDispatcherClient:
    client = _FakeDispatcherClient(response=response)
    monkeypatch.setattr(
        ingestion_client.httpx, "Client", lambda *a, **k: client
    )
    monkeypatch.setattr(
        ingestion_client, "ingestion_base_url", lambda: "https://dispatcher"
    )
    return client


@pytest.mark.asyncio
async def test_resume_is_refused_when_the_wallet_is_at_or_under_100_cp(
    monkeypatch,
) -> None:
    """The 100 CP gate runs before anything else; a refused resume touches
    neither the durable state machine nor the provider triggers."""
    import agents.lifecycle as lifecycle_module

    monkeypatch.setattr(
        lifecycle_module, "_wallet_exceeds_resume_min", lambda _u: False
    )
    recreated: list[bool] = []
    monkeypatch.setattr(
        lifecycle_module,
        "restore_agent_provider_strategies",
        lambda *_a, **_k: recreated.append(True),
    )

    config = _config_with_secret()
    config.status = "Paused"

    updated, error, changed = await lifecycle_module.resume_agent_runtime(
        type("_Registry", (), {})(), config
    )

    assert changed is False
    assert error is not None and "100 CP" in error
    assert updated.status == "Paused"
    assert recreated == []


class _FakeTriggerLink:
    def __init__(self, agent_id, trigger_id, sid=None, enabled=True, form=None):
        self.agent_id = agent_id
        self.trigger_id = trigger_id
        self.newsliquid_strategy_id = sid
        self.enabled = enabled
        self.raw_config = {"form": form, "newsliquid": {}} if form is not None else None


class _ListTriggerStore:
    def __init__(self, links):
        self.links = links

    def list_for_user(self, _user_id):
        return list(self.links)

    def upsert(self, link):
        return link


def test_restore_agent_provider_strategies_enables_in_place_and_recreates_only_missing(
    monkeypatch,
) -> None:
    """A link with a strategy id is re-enabled on the provider, keeping its id
    (no create call); only a link without an id is re-created. Another agent's
    links are never touched."""
    import agents.lifecycle as lifecycle_module

    links = [
        _FakeTriggerLink("agent-1", "trig-a", sid=None, enabled=False, form={"name": "A"}),
        _FakeTriggerLink("agent-1", "trig-b", sid=7, enabled=False, form={"name": "B"}),
        _FakeTriggerLink("agent-2", "trig-a", sid=9),
    ]
    created: list[dict] = []
    enabled_calls: list[tuple[str, bool]] = []

    monkeypatch.setattr(
        "triggers.store.trigger_store", lambda: _ListTriggerStore(links)
    )
    monkeypatch.setattr(
        "clients.newsliquid.create_trigger",
        lambda form: created.append(dict(form)) or {"id": 123},
    )
    monkeypatch.setattr(
        "clients.newsliquid.set_trigger_enabled",
        lambda sid, enabled: enabled_calls.append((sid, enabled)) or {"id": int(sid)},
    )

    count = lifecycle_module.restore_agent_provider_strategies(
        "u1", "agent-1", ["trig-a", "trig-b"]
    )

    assert count == 1
    assert created == [{"name": "A"}]
    assert enabled_calls == [("7", True)]
    assert links[0].newsliquid_strategy_id == 123
    assert links[0].enabled is True
    assert links[1].newsliquid_strategy_id == 7
    assert links[1].enabled is True
    assert links[1].raw_config["newsliquid"]["enabled"] is True
    assert links[2].newsliquid_strategy_id == 9


def test_restore_recreates_when_the_provider_lost_the_strategy(monkeypatch) -> None:
    """Enable answering 404 (strategy gone) falls back to re-creating from the
    stored form; the new id replaces the dead one."""
    import agents.lifecycle as lifecycle_module
    from clients.newsliquid import NewsLiquidTriggerError

    links = [_FakeTriggerLink("agent-1", "trig-a", sid=7, enabled=False, form={"name": "A"})]

    def _enable(_sid, _enabled):
        raise NewsLiquidTriggerError("Strategy does not exist", status_code=404)

    monkeypatch.setattr(
        "triggers.store.trigger_store", lambda: _ListTriggerStore(links)
    )
    monkeypatch.setattr("clients.newsliquid.set_trigger_enabled", _enable)
    monkeypatch.setattr("clients.newsliquid.create_trigger", lambda form: {"id": 55})

    count = lifecycle_module.restore_agent_provider_strategies("u1", "agent-1", ["trig-a"])

    assert count == 1
    assert links[0].newsliquid_strategy_id == 55
    assert links[0].enabled is True


def test_restore_raises_on_a_provider_error_instead_of_recreating(monkeypatch) -> None:
    """A non-404 enable failure aborts the resume; creating a second strategy
    next to one that still exists would duplicate it."""
    import agents.lifecycle as lifecycle_module
    from clients.newsliquid import NewsLiquidTriggerError

    links = [_FakeTriggerLink("agent-1", "trig-a", sid=7, enabled=False, form={"name": "A"})]
    created: list[dict] = []

    def _enable(_sid, _enabled):
        raise NewsLiquidTriggerError("upstream down", status_code=502)

    monkeypatch.setattr(
        "triggers.store.trigger_store", lambda: _ListTriggerStore(links)
    )
    monkeypatch.setattr("clients.newsliquid.set_trigger_enabled", _enable)
    monkeypatch.setattr(
        "clients.newsliquid.create_trigger",
        lambda form: created.append(dict(form)) or {"id": 1},
    )

    with pytest.raises(NewsLiquidTriggerError):
        lifecycle_module.restore_agent_provider_strategies("u1", "agent-1", ["trig-a"])
    assert created == []
    assert links[0].newsliquid_strategy_id == 7


def test_restore_agent_provider_strategies_refuses_a_formless_trigger(
    monkeypatch,
) -> None:
    """A wanted trigger whose stored form is missing raises; silently
    resuming with half the triggers is worse than refusing."""
    import agents.lifecycle as lifecycle_module

    links = [
        _FakeTriggerLink("agent-1", "trig-a", sid=None, enabled=False),
    ]
    monkeypatch.setattr(
        "triggers.store.trigger_store", lambda: _ListTriggerStore(links)
    )

    with pytest.raises(RuntimeError, match="no stored form"):
        lifecycle_module.restore_agent_provider_strategies("u1", "agent-1", ["trig-a"])


def test_disable_agent_provider_strategies_keeps_ids_and_only_touches_that_agent(
    monkeypatch,
) -> None:
    """Pause disables on the provider and keeps the strategy id and stored form.
    A 404 clears the id (resume re-creates); another provider failure is logged
    and leaves the id in place. Other agents' links are untouched."""
    import agents.lifecycle as lifecycle_module
    from clients.newsliquid import NewsLiquidTriggerError

    links = [
        _FakeTriggerLink("agent-1", "trig-a", sid=5, form={"name": "A"}),
        _FakeTriggerLink("agent-1", "trig-b", sid=6, form={"name": "B"}),
        _FakeTriggerLink("agent-1", "trig-c", sid=7, form={"name": "C"}),
        _FakeTriggerLink("agent-2", "trig-a", sid=8),
    ]
    calls: list[tuple[str, bool]] = []

    def _disable(sid: str, enabled: bool) -> dict:
        calls.append((sid, enabled))
        if sid == "6":
            raise NewsLiquidTriggerError("provider down", status_code=502)
        if sid == "7":
            raise NewsLiquidTriggerError("Strategy does not exist", status_code=404)
        return {"id": int(sid)}

    monkeypatch.setattr(
        "triggers.store.trigger_store", lambda: _ListTriggerStore(links)
    )
    monkeypatch.setattr("clients.newsliquid.set_trigger_enabled", _disable)

    failures = lifecycle_module.disable_agent_provider_strategies("u1", "agent-1")

    # Only the 502 counts; the 404 is a strategy the provider no longer has.
    assert failures == 1
    assert calls == [("5", False), ("6", False), ("7", False)]
    assert links[0].newsliquid_strategy_id == 5 and links[0].enabled is False
    assert links[0].raw_config["form"] == {"name": "A"}
    assert links[0].raw_config["newsliquid"]["enabled"] is False
    assert links[1].newsliquid_strategy_id == 6 and links[1].enabled is False
    assert links[2].newsliquid_strategy_id is None and links[2].enabled is False
    assert links[3].newsliquid_strategy_id == 8 and links[3].enabled is True


@pytest.mark.asyncio
async def test_resume_reports_a_rejected_provider_token_as_a_server_problem(
    monkeypatch,
) -> None:
    """A 401 from NewsLiquid means Conduence's own token is bad. Resume must say
    so instead of echoing the provider's raw "Invalid token", must not reopen
    the agent, and must leave it Paused."""
    import agents.lifecycle as lifecycle_module
    from clients.newsliquid import NewsLiquidTriggerError

    monkeypatch.setattr(lifecycle_module, "_wallet_exceeds_resume_min", lambda _u: True)

    def _restore(*_a, **_k):
        raise NewsLiquidTriggerError("Invalid token", status_code=401)

    monkeypatch.setattr(lifecycle_module, "restore_agent_provider_strategies", _restore)

    class _Registry:
        def update(self, _config):
            raise AssertionError("a failed restore must not persist Active")

    config = _config_with_secret()
    config.status = "Paused"
    updated, error, changed = await lifecycle_module.resume_agent_runtime(
        _Registry(), config
    )

    assert changed is False
    assert updated.status == "Paused"
    assert error == lifecycle_module.PROVIDER_AUTH_USER_MESSAGE
    assert "Invalid token" not in error


@pytest.mark.asyncio
async def test_resume_keeps_the_provider_message_for_other_failures(monkeypatch) -> None:
    import agents.lifecycle as lifecycle_module
    from clients.newsliquid import NewsLiquidTriggerError

    monkeypatch.setattr(lifecycle_module, "_wallet_exceeds_resume_min", lambda _u: True)

    def _restore(*_a, **_k):
        raise NewsLiquidTriggerError("upstream down", status_code=502)

    monkeypatch.setattr(lifecycle_module, "restore_agent_provider_strategies", _restore)

    config = _config_with_secret()
    config.status = "Paused"
    _updated, error, changed = await lifecycle_module.resume_agent_runtime(
        type("_Registry", (), {})(), config
    )

    assert changed is False
    assert error == "could not restore triggers: upstream down"


@pytest.mark.asyncio
async def test_pause_still_succeeds_when_the_provider_rejects_the_disable(
    monkeypatch,
) -> None:
    """Pause must not depend on the provider (the low-CP billing pause runs
    through it), but a failed disable has to be counted for ops."""
    import agents.lifecycle as lifecycle_module

    counted: list[str] = []
    monkeypatch.setattr(
        lifecycle_module, "disable_agent_provider_strategies", lambda *_a: 2
    )
    monkeypatch.setattr(lifecycle_module, "incr", lambda name, *a, **k: counted.append(name))
    monkeypatch.setattr(lifecycle_module, "refresh_ingestion", lambda _p: True)
    monkeypatch.setattr(lifecycle_module, "sync_agent_routes", lambda *_a, **_k: 0)

    class _Registry:
        def update(self, _config):
            return None

    config = _config_with_secret()
    config.status = "Active"
    updated, error, changed = await lifecycle_module.pause_agent_runtime(
        _Registry(), config
    )

    assert error is None and changed is True and updated.status == "Paused"
    assert "agent_pause_provider_disable_failed" in counted
    assert "agent_pause_transitions" in counted


def test_delete_agent_provider_strategies_deletes_and_clears_only_that_agents_links(
    monkeypatch,
) -> None:
    """Provider DELETE per this agent's strategies; ids cleared and links
    disabled, the stored form kept, other agents' links untouched. A failing
    provider delete is logged, not raised."""
    import agents.lifecycle as lifecycle_module

    links = [
        _FakeTriggerLink("agent-1", "trig-a", sid=5, form={"name": "A"}),
        _FakeTriggerLink("agent-1", "trig-b", sid=6, form={"name": "B"}),
        _FakeTriggerLink("agent-2", "trig-a", sid=8),
    ]
    deleted: list[str] = []

    def _delete(sid: str) -> None:
        if sid == "6":
            raise RuntimeError("provider down")
        deleted.append(sid)

    monkeypatch.setattr(
        "triggers.store.trigger_store", lambda: _ListTriggerStore(links)
    )
    monkeypatch.setattr(
        "clients.newsliquid.delete_trigger", _delete
    )

    lifecycle_module.delete_agent_provider_strategies("u1", "agent-1")

    assert deleted == ["5"]
    assert links[0].newsliquid_strategy_id is None and links[0].enabled is False
    assert links[1].newsliquid_strategy_id is None and links[1].enabled is False
    assert links[2].newsliquid_strategy_id == 8
    assert links[0].raw_config == {"form": {"name": "A"}, "newsliquid": {}}


def test_push_open_positions_posts_the_book_to_internal_positions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A push lands on the dispatcher's positions endpoint with the caller's payload."""
    client = _fake_dispatcher_client(monkeypatch, _FakeDispatcherResponse(204))

    ok = ingestion_client.push_open_positions(
        {
            "agent_id": "agent-1",
            "user_id": "user-1",
            "open_positions": [{"position_id": "p1", "status": "open"}],
            "position_version": 7,
        }
    )

    assert ok is True
    assert client.sent["url"] == "https://dispatcher/internal/positions"
    assert client.sent["body"] == {
        "agent_id": "agent-1",
        "user_id": "user-1",
        "open_positions": [{"position_id": "p1", "status": "open"}],
        "position_version": 7,
    }


def test_push_open_positions_reports_false_on_a_rejected_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_dispatcher_client(monkeypatch, _FakeDispatcherResponse(500, "boom"))

    assert (
        ingestion_client.push_open_positions({"agent_id": "a", "open_positions": []})
        is False
    )


def test_push_open_positions_skips_when_the_dispatcher_url_is_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ingestion_client, "ingestion_base_url", lambda: "")
    built: list[bool] = []

    def _boom(*args, **kwargs):
        built.append(True)
        raise AssertionError("httpx.Client must not be built without a base URL")

    monkeypatch.setattr(ingestion_client.httpx, "Client", _boom)

    assert (
        ingestion_client.push_open_positions({"agent_id": "a", "open_positions": []})
        is False
    )
    assert built == []


def test_push_current_open_positions_snapshots_the_post_persist_book(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pushed book is whatever the registry holds AFTER patches — not a
    sandbox-side view. One persisted run whose patches changed the book maps
    to exactly one dispatcher push carrying the fresh open rows."""
    pushed: list[dict] = []

    class _Row:
        def __init__(self, position_id: str) -> None:
            self.position_id = position_id

        def to_dict(self) -> dict:
            return {"position_id": self.position_id, "status": "open"}

    class _FakeRegistry:
        def __init__(self) -> None:
            self.rows = [_Row("fresh-row")]

        def list_simulated_positions(self, *, agent_id: str, status: str):
            assert agent_id == "agent-1"
            assert status == "open"
            return list(self.rows)

    monkeypatch.setattr(
        "fleet.ingestion_client.push_open_positions",
        lambda payload: pushed.append(payload) or True,
    )

    ok = push_current_open_positions(
        _FakeRegistry(), user_id="user-1", agent_id="agent-1"
    )

    assert ok is True
    assert len(pushed) == 1
    assert pushed[0]["agent_id"] == "agent-1"
    assert pushed[0]["user_id"] == "user-1"
    assert pushed[0]["open_positions"] == [{"position_id": "fresh-row", "status": "open"}]
    assert isinstance(pushed[0]["position_version"], int)


def test_sandbox_gateway_token_survives_the_stripped_bl_api_key(monkeypatch) -> None:
    """Regression: every sandbox was created with an empty gateway token.

    ``_sandbox_mcp_env`` runs inside the event dispatcher, which is denied
    MCP_GATEWAY_TOKEN on purpose and whose BL_API_KEY the platform strips. Both
    resolved to "", so the workers' wake-complete POSTs and self-heartbeats
    answered 401 and slot release fell back to the 5-minute occupancy poll.
    """
    from fleet.manager import _sandbox_mcp_env

    monkeypatch.delenv("MCP_GATEWAY_TOKEN", raising=False)
    monkeypatch.delenv("BL_API_KEY", raising=False)
    monkeypatch.setenv("SELF_HEARTBEAT_TOKEN", "bl_heartbeat")
    assert _sandbox_mcp_env()["MCP_GATEWAY_TOKEN"] == "bl_heartbeat"

    # Precedence is unchanged where the preferred names do exist.
    monkeypatch.setenv("MCP_GATEWAY_TOKEN", "bl_mcp")
    assert _sandbox_mcp_env()["MCP_GATEWAY_TOKEN"] == "bl_mcp"

    # And the sandbox never learns the BL_API_KEY name itself.
    assert "BL_API_KEY" not in _sandbox_mcp_env()


def test_a_rate_limited_memory_recheck_failed_the_deploy_of_a_provisioned_agent(
    registry, monkeypatch
) -> None:
    """Zep's FREE plan answered 429 on the third re-check of the same graph in
    one deploy, and the agent fell back to Testing: "persist Active failed".
    A graph whose Zep ids were already provisioned is re-checked once per
    process, and a failed re-check keeps those ids."""
    import time

    from zep_cloud.core.api_error import ApiError

    import graph.store as graph_store_module
    from graph.store import AgentGraph

    calls: list[str] = []

    class RateLimitedZep:
        class user:
            @staticmethod
            def add(**_kwargs):
                calls.append("user.add")
                raise ApiError(status_code=429, body="Rate limit exceeded for FREE plan")

    stored = AgentGraph(user_id="secret-user", graph_id="g-mem-1", zep_user_id="zu-1", thread_id="th-1")
    monkeypatch.setattr(graph_store_module, "get_user_graph", lambda _user, _graph: stored)
    monkeypatch.setattr(graph_store_module, "_confirmed", {})
    registry._zep = RateLimitedZep()

    config = registry.get("agent-secret")
    config.graphs = [GraphBinding(graph_id="g-mem-1", priority=1, zep_user_id="zu-1")]
    config.status = "Active"
    registry.update(config, mirror=True)

    assert registry.get("agent-secret").status == "Active"
    assert [g.zep_user_id for g in registry.get("agent-secret").graphs] == ["zu-1"]

    graph_store_module._confirmed["secret-user|g-mem-1"] = time.monotonic()
    calls.clear()
    registry.update(config, mirror=True)
    assert calls == []
