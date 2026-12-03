"""Agent registry, plus the wake entry point end to end."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from agents.config import AgentConfig
from agents.store import AgentRegistry, AgentStoreError, JsonFileAgentStore
import agents.store as store_module


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "_store", JsonFileAgentStore(tmp_path))
    store_module._list_cache.clear()
    return AgentRegistry("sb-test-user")


def _config(name: str = "Bob") -> AgentConfig:
    return AgentConfig(
        user_id="sb-test-user",
        name=name,
        user_prompt="hunt mispriced BTC markets",
        tool_catalog=["find_markets", "search_news_advanced"],
    )


def test_a_cleared_take_profit_id_is_written_once_not_on_every_later_save(registry) -> None:
    from contracts.runtime.position import SimulatedPosition

    position = SimulatedPosition(
        user_id="sb-test-user", agent_id="a", condition_id="0x1", target_sell_order_id="x1"
    )
    position.clear_target_sell()
    registry.save_simulated_position(position)
    assert position._target_cleared is False


def test_registry_create_list_roundtrip(registry) -> None:
    created = registry.create(_config())
    agents = registry.list_agents()
    assert [a.name for a in agents] == ["Bob"]
    assert agents[0].agent_id == created.agent_id
    assert agents[0].user_prompt == "hunt mispriced BTC markets"


def test_registry_rejects_duplicate_names(registry) -> None:
    registry.create(_config())
    with pytest.raises(AgentStoreError):
        registry.create(_config(name="bob"))


def test_registry_isolated_between_users(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(store_module, "_store", JsonFileAgentStore(tmp_path))
    AgentRegistry("sb-user-1").create(
        AgentConfig(
            user_id="sb-user-1",
            name="Bob",
            tool_catalog=["find_markets"],
        )
    )
    assert AgentRegistry("sb-user-2").list_agents() == []


def _market(condition_id="0x1", *, price=0.45, question="BTC 100k?"):
    return {
        "conditionId": condition_id,
        "slug": f"btc-{condition_id}",
        "question": question,
        "outcomes": ["Yes", "No"],
        "outcomePrices": [price, round(1.0 - price, 4)],
        "yes_ask": price,
        "no_ask": round(1.0 - price, 4),
        "min_order_size": 5,
        "fee_rate": 0,
        "fee_exponent": 1,
    }


def _scripted(*, load_context, reasoning, decision):
    queues = {
        "load_context": list(load_context),
        "reasoning": list(reasoning),
        "decision": list(decision),
    }

    def _call(settings, **kwargs):
        step = str(
            (kwargs.get("context_meta") or {}).get("loop_step") or ""
        ).removesuffix("_repair")
        queue = queues.get(step) or []
        if not queue:
            raise AssertionError(f"no scripted response for step {step!r}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        return item if isinstance(item, str) else json.dumps(item)

    return _call


def _tools(markets):
    async def _call(name, arguments=None, **kwargs):
        return {"tool": name, "success": True, "data": {"markets": markets}, "error": None}

    return _call


def _enter(condition_id="0x1", *, confidence=0.9):
    return {
        "working_state": {"thesis": "BTC upside"},
        "act": "enter",
        "entries": [
            {
                "condition_id": condition_id,
                "side": "YES",
                "estimated_probability": 0.7,
                "market_probability": 0.45,
                "confidence": confidence,
                "stake_usd": 25.0,
                "rationale": "price lags spot",
                "exit_conditions": [
                    {"type": "take_profit", "threshold": 0.65},
                    {"type": "stop_loss", "threshold": 0.35},
                ],
            }
        ],
        "summary": "long BTC",
    }


def test_an_entry_commits_a_priced_paper_enter_operation(registry, monkeypatch) -> None:
    """The wake books nothing itself: its entry leaves on the intent, priced."""
    from orchestrator.runtime.pipeline import run_agent_goal
    import orchestrator.loop.executor as loop_executor
    import orchestrator.loop.llm as loop_llm

    config = registry.create(_config())
    monkeypatch.setattr(
        loop_llm,
        "generate_reply",
        _scripted(
            load_context=[{"plan": "find markets", "calls": [{"tool": "find_markets", "arguments": {"query": "btc"}}]}],
            reasoning=["BTC looks underpriced"],
            decision=[_enter()],
        ),
    )
    monkeypatch.setattr(loop_executor, "call_agent_tool", _tools([_market("0x1")]))

    result = asyncio.run(
        run_agent_goal(
            zep=None,
            settings=SimpleNamespace(llm_provider="anthropic", model="x"),
            registry=registry,
            config=config,
            goal="find BTC markets aligned with my views",
            trigger={"trigger_id": "strat-test", "agent_status": "active"},
        )
    )

    assert result.success, result.error
    assert result.final_action == "enter_position"
    assert result.newly_monitored == 1
    intent = result.run_payload["execution_intent"]
    assert intent["trading_mode"] == "paper"
    assert [
        (op["kind"], op["condition_id"], op["entry_price"]) for op in intent["operations"]
    ] == [("enter", "0x1", 0.45)]
    assert registry.list_simulated_positions(agent_id=config.agent_id, status="open") == []


def test_normalize_wake_facts_reads_camelcase_created_at() -> None:
    from orchestrator.runtime.wake_facts import normalize_wake_facts

    facts = normalize_wake_facts(
        event=SimpleNamespace(
            kind="trigger",
            event_id="e1",
            source="newsliquid",
            payload={
                "headline": "BTC rallies",
                "summary": "BTC rallies",
                "createdAt": "not-a-clock",
                "raw": {"createdAt": "not-a-clock", "text": "BTC rallies"},
            },
        ),
        trigger={},
    )
    assert facts["provider_ts"] == "not-a-clock"


def test_event_details_from_event_persists_newsliquid_event_clocks() -> None:
    from orchestrator.runtime.pipeline import event_details_from_event

    details = event_details_from_event(
        SimpleNamespace(
            source="newsliquid",
            payload={
                "headline": "BTC",
                "summary": "rallies",
                "provider_created_at": "2026-01-01T00:00:00Z",
                "provider_created_at_ms": 1_767_225_600_000,
                "wss_received_at": "2026-01-01T00:00:10.250Z",
                "wss_received_at_ms": 1_767_225_610_250,
                "wake_request_sent_at_ms": 1_767_225_610_400,
                "wake_accepted_at_ms": 1_767_225_610_460,
                "worker_dequeued_at_ms": 1_767_225_610_500,
                "agent_started_at_ms": 1_767_225_610_520,
                "wss_to_agent_started_ms": 270,
                "ingestion_semaphore_wait_ms": 12,
                "sandbox_lock_wait_ms": 3,
                "newsliquid_event_to_wake_start_ms": 12_345,
                "newsliquid_event_to_wake_accept_ms": 8_000,
                "event_time_source": "newsliquid.createdAt",
                "raw": {"text": "BTC", "createdAt": "2026-01-01T00:00:00Z"},
            },
        )
    )
    assert details["provider_created_at"] == "2026-01-01T00:00:00Z"
    assert details["provider_created_at_ms"] == 1_767_225_600_000
    assert details["wss_received_at"] == "2026-01-01T00:00:10.250Z"
    assert details["wss_received_at_ms"] == 1_767_225_610_250
    assert details["wake_request_sent_at_ms"] == 1_767_225_610_400
    assert details["wake_accepted_at_ms"] == 1_767_225_610_460
    assert details["worker_dequeued_at_ms"] == 1_767_225_610_500
    assert details["agent_started_at_ms"] == 1_767_225_610_520
    assert details["wss_to_agent_started_ms"] == 270
    assert details["ingestion_semaphore_wait_ms"] == 12
    assert details["sandbox_lock_wait_ms"] == 3
    assert details["newsliquid_event_to_wake_start_ms"] == 12_345
    assert details["newsliquid_event_to_wake_accept_ms"] == 8_000
    assert details["event_time_source"] == "newsliquid.createdAt"

    skewed = event_details_from_event(
        SimpleNamespace(
            source="newsliquid",
            payload={
                "headline": "BTC",
                "summary": "rallies",
                "clock_skew_suspected": True,
            },
        )
    )
    assert skewed["clock_skew_suspected"] is True


def test_partial_user_wallet_write_updates_the_existing_profile(
    monkeypatch,
) -> None:
    """A partial wallet update must target its already-created profile row."""
    from agents.store import SupabaseAgentStore

    calls: list[tuple[str, str, dict]] = []

    class _Resp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

        def raise_for_status(self):
            return None

    def _patch(url, **kwargs):
        calls.append(("PATCH", url, kwargs))
        return _Resp([{"user_id": "sb-1"}])

    def _post(url, **kwargs):
        calls.append(("POST", url, kwargs))
        return _Resp([])

    monkeypatch.setattr(store_module.http_pool, "patch", _patch)
    monkeypatch.setattr(store_module.http_pool, "post", _post)

    store = SupabaseAgentStore("https://example.test", "service-key")
    store.upsert_user_wallet(
        "sb-1", {"privy_wallet_id": "pw-1", "wallet_address": "0xBBB"}
    )

    assert [method for method, _, _ in calls] == ["PATCH"]
    assert calls[0][1].endswith("/user_profiles")
    sent = calls[0][2]
    assert sent["params"] == {"user_id": "eq.sb-1"}
    assert sent["json"] == {"privy_wallet_id": "pw-1", "wallet_address": "0xBBB"}
    assert "user_id" not in sent["json"]


def test_user_wallet_write_refuses_to_create_a_partial_profile(
    monkeypatch,
) -> None:
    """Missing profile must not become a wallet-only row with blank identity."""
    from agents.store import SupabaseAgentStore

    calls: list[str] = []

    class _Resp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

        def raise_for_status(self):
            return None

    monkeypatch.setattr(
        store_module.http_pool,
        "patch",
        lambda _url, **_kw: (calls.append("PATCH"), _Resp([]))[1],
    )
    monkeypatch.setattr(
        store_module.http_pool,
        "post",
        lambda *_args, **_kwargs: pytest.fail("wallet persistence must not insert a profile"),
    )

    store = SupabaseAgentStore("https://example.test", "service-key")
    with pytest.raises(AgentStoreError, match="user profile does not exist"):
        store.upsert_user_wallet(
            "sb-2", {"privy_wallet_id": "pw-2", "signer_address": "0xAAA"}
        )

    assert calls == ["PATCH"]


# --- Manual close: owner-commanded, control-plane only ------------------------


class _ScriptedExitOutcome:
    """One scripted ``exit_live_position`` answer (mirrors ExitOutcome)."""

    def __init__(
        self,
        status,
        *,
        exit_price_yes=None,
        filled_shares=None,
        exit_order_id="",
        reason="",
        entry_open="",
    ):
        self.status = status
        self.exit_price_yes = exit_price_yes
        self.filled_shares = filled_shares
        self.exit_order_id = exit_order_id
        self.reason = reason
        self.entry_open = entry_open

    @property
    def is_closed(self) -> bool:
        from trading.settlement import EXIT_CLOSED

        return self.status == EXIT_CLOSED


def _manual_close_fakes(monkeypatch, outcomes):
    """Fake the venue-unwind and sandbox-sync seams; return a call log."""
    import trading.settlement as trading_settlement

    import agents.lifecycle as lifecycle_module

    calls: list[tuple] = []
    scripted = list(outcomes)

    async def fake_exit(executor, cfg, pos):
        calls.append(("exit", cfg, pos.position_id))
        if not scripted:
            raise AssertionError("venue exit called more times than scripted")
        return scripted.pop(0)

    monkeypatch.setattr(trading_settlement, "exit_live_position", fake_exit)
    return calls


def _open_live_position(config, *, position_id="p1", live_order_status=None, **overrides):
    from trading.live import STATUS_MATCHED

    from contracts.runtime.position import SimulatedPosition

    position = SimulatedPosition(
        user_id=config.user_id,
        agent_id=config.agent_id,
        condition_id="0xcafe",
        title="BTC 100k?",
        side="yes",
        stake_usd=50.0,
        entry_price=0.45,
        token_id="0xtok",
        shares=100.0,
        target_sell_order_id="ts-1",
        live_order_status=(
            live_order_status if live_order_status is not None else STATUS_MATCHED
        ),
        position_id=position_id,
    )
    for key, value in overrides.items():
        setattr(position, key, value)
    return position


def test_manual_close_books_the_real_fill(registry, monkeypatch) -> None:
    from trading.live import STATUS_CLOSED
    from trading.settlement import EXIT_CLOSED

    from agents.settle_agent import close_position_on_demand

    config = registry.create(_config())
    config.trading_mode = "live"
    registry.open_simulated_position(_open_live_position(config))

    calls = _manual_close_fakes(
        monkeypatch,
        [
            _ScriptedExitOutcome(
                EXIT_CLOSED,
                exit_price_yes=0.62,
                filled_shares=100.0,
                exit_order_id="ex-9",
            )
        ],
    )

    result = asyncio.run(
        close_position_on_demand(registry=registry, config=config, position_id="p1")
    )

    assert result["status"] == "closed"
    assert result["exit_price"] == 0.62
    assert result["exit_order_id"] == "ex-9"
    stored = registry.list_simulated_positions(agent_id=config.agent_id)
    closed = [p for p in stored if p.position_id == "p1"]
    assert [p for p in stored if p.status == "open"] == []
    assert closed[0].status == "closed"
    assert closed[0].exit_reason == "manual_close"
    assert closed[0].exit_criteria_met[0]["type"] == "manual_close"
    # entry 0.45, exit 0.62, stake 50: 50/0.45*0.62 - 50, rounded to 4dp.
    assert closed[0].realized_pnl_usd == 18.8889
    assert closed[0].live_order_status == STATUS_CLOSED
    assert closed[0].target_sell_order_id == ""
    # Closing is control-plane work end to end: the row above is the whole
    # result, and the next wake reads it out of the dispatcher's envelope.
    assert [row[0] for row in calls] == ["exit"]


def test_manual_close_deferral_never_books_a_guessed_price(
    registry, monkeypatch
) -> None:
    from trading.live import STATUS_PENDING_SETTLEMENT
    from trading.settlement import EXIT_DEFERRED

    from agents.settle_agent import close_position_on_demand

    config = registry.create(_config())
    config.trading_mode = "live"
    registry.open_simulated_position(_open_live_position(config))

    calls = _manual_close_fakes(
        monkeypatch,
        [_ScriptedExitOutcome(EXIT_DEFERRED, reason="FAK exit returned no fill")],
    )

    result = asyncio.run(
        close_position_on_demand(registry=registry, config=config, position_id="p1")
    )

    assert result["status"] == "deferred"
    assert "no fill" in result["reason"]
    stored = registry.list_simulated_positions(
        agent_id=config.agent_id, status="open"
    )
    assert len(stored) == 1
    assert stored[0].status == "open"
    assert stored[0].exit_price is None
    assert stored[0].live_order_status == STATUS_PENDING_SETTLEMENT


def test_manual_close_refuses_paper_agent_without_touching_venue_or_sandbox(
    registry, monkeypatch
) -> None:
    from agents.settle_agent import close_position_on_demand

    config = registry.create(_config())  # trading_mode defaults to paper
    registry.open_simulated_position(_open_live_position(config, live_order_status=""))

    calls = _manual_close_fakes(monkeypatch, [])

    result = asyncio.run(
        close_position_on_demand(registry=registry, config=config, position_id="p1")
    )

    assert result["status"] == "refused"
    assert calls == []


def test_manual_close_refuses_a_position_whose_entry_is_still_in_flight(
    registry, monkeypatch
) -> None:
    from trading.live import STATUS_PENDING

    from agents.settle_agent import close_position_on_demand

    config = registry.create(_config())
    config.trading_mode = "live"
    registry.open_simulated_position(
        _open_live_position(config, live_order_status=STATUS_PENDING)
    )

    calls = _manual_close_fakes(monkeypatch, [])

    result = asyncio.run(
        close_position_on_demand(registry=registry, config=config, position_id="p1")
    )

    assert result["status"] == "refused"
    assert "entry order still in flight" in result["reason"]
    assert calls == []


def test_manual_close_refuses_a_position_whose_exit_is_still_in_flight(
    registry, monkeypatch
) -> None:
    from trading.live import STATUS_CLOSING

    from agents.settle_agent import close_position_on_demand

    config = registry.create(_config())
    config.trading_mode = "live"
    registry.open_simulated_position(
        _open_live_position(config, live_order_status=STATUS_CLOSING)
    )

    calls = _manual_close_fakes(monkeypatch, [])

    result = asyncio.run(
        close_position_on_demand(registry=registry, config=config, position_id="p1")
    )

    assert result["status"] == "refused"
    assert "exit already in flight" in result["reason"]
    assert calls == []
    stored = registry.list_simulated_positions(
        agent_id=config.agent_id, status="open"
    )
    assert stored[0].live_order_status == STATUS_CLOSING


def test_manual_close_bypasses_trading_paused_on_the_execution_config_only(
    registry, monkeypatch
) -> None:
    from trading.settlement import EXIT_CLOSED

    from agents.settle_agent import close_position_on_demand

    config = registry.create(_config())
    config.trading_mode = "live"
    config.trading_paused = True
    registry.open_simulated_position(_open_live_position(config))

    calls = _manual_close_fakes(
        monkeypatch, [_ScriptedExitOutcome(EXIT_CLOSED, exit_price_yes=0.62)]
    )

    result = asyncio.run(
        close_position_on_demand(registry=registry, config=config, position_id="p1")
    )

    assert result["status"] == "closed"
    exec_cfg = calls[0][1]
    assert exec_cfg is not config
    assert exec_cfg.trading_paused is False
    assert config.trading_paused is True


def test_manual_close_reports_a_missing_position_without_touching_the_venue(
    registry, monkeypatch
) -> None:
    from agents.settle_agent import close_position_on_demand

    config = registry.create(_config())
    config.trading_mode = "live"

    calls = _manual_close_fakes(monkeypatch, [])

    result = asyncio.run(
        close_position_on_demand(
            registry=registry, config=config, position_id="does-not-exist"
        )
    )

    assert result["status"] == "not_found"
    assert calls == []


def test_saving_an_agent_rewrites_the_llm_columns_instead_of_leaving_the_create_time_pair(
    monkeypatch,
) -> None:
    """The row named the provider the agent was created with, forever.

    ``llm_provider``/``model`` used to be written only by the provision-time
    PATCH in ``SupabaseRouteStore``. When that PATCH failed — a provider the
    CHECK constraint did not list — the caller logged a warning and the columns
    kept the create-time pair while ``config`` jsonb held the real one. Saving
    the agent again could not repair it, because ``upsert`` never sent them.
    """
    from agents.store import SupabaseAgentStore

    payloads: list[dict] = []

    def _capture(_url, **kwargs):
        payloads.extend(kwargs.get("json") or [])
        return SimpleNamespace(status_code=201, raise_for_status=lambda: None)

    store = SupabaseAgentStore("https://registry.invalid", "service-key")
    monkeypatch.setattr(store_module, "http_pool", SimpleNamespace(post=_capture))

    config = _config()
    config.llm_provider = "openai"
    config.model = "gpt-5-mini"
    store.upsert(config)

    config.llm_provider = "deepseek"
    config.model = "DeepSeek-V4-Pro"
    store.upsert(config)

    # 'anthropic' is a catalog alias, never a stored value — the column takes
    # the canonical group so the write cannot fail the CHECK constraint.
    config.llm_provider = "anthropic"
    config.model = "gpt-5-mini"
    store.upsert(config)

    # The v2 dual write sends the pair twice — once on the registry mirror row,
    # once on agent_configs. The invariant is about the registry mirror: it must
    # be rewritten on every save, not left at the create-time pair.
    assert [
        (p["llm_provider"], p["model"])
        for p in payloads
        if "llm_provider" in p and "trading_paused" in p
    ] == [
        ("openai", "gpt-5-mini"),
        ("deepseek", "DeepSeek-V4-Pro"),
        ("openai", "gpt-5-mini"),
    ]


def test_load_hydrates_config_from_the_agent_configs_join(monkeypatch) -> None:
    """agent_configs.config is the source of truth; the registry row only
    carries the promoted mirrors. load() must hydrate from the embedded join
    and fall back to a legacy on-row config without dropping agents."""
    from agents.store import SupabaseAgentStore

    class _Resp:
        status_code = 200

        def json(self):
            return [
                {
                    "agent_id": "agent-join",
                    "agent_configs": [
                        {
                            "config": {
                                "agent_id": "agent-join",
                                "user_id": "sb-1",
                                "name": "Join",
                                "user_prompt": "joined config",
                            }
                        }
                    ],
                },
                {
                    "agent_id": "agent-flat",
                    "config": {
                        "agent_id": "agent-flat",
                        "user_id": "sb-1",
                        "name": "Flat",
                    },
                },
                {
                    # PostgREST one-to-one embeds arrive as an object, not a list.
                    "agent_id": "agent-oto",
                    "agent_configs": {
                        "config": {
                            "agent_id": "agent-oto",
                            "user_id": "sb-1",
                            "name": "OneToOne",
                            "user_prompt": "object embed",
                        }
                    },
                },
            ]

        def raise_for_status(self):
            return None

    captured: dict[str, Any] = {}

    def _get(_url, *, headers=None, params=None, timeout=None):  # noqa: ARG001
        captured["select"] = (params or {}).get("select")
        return _Resp()

    monkeypatch.setattr(store_module.http_pool, "get", _get)

    store = SupabaseAgentStore("https://example.test", "service-key")
    loaded = {a.agent_id: a for a in store.load("sb-1")}

    assert "agent_configs!agent_configs_agent_id_fkey" in str(captured.get("select") or "")
    assert "agent-join" in loaded
    assert loaded["agent-join"].user_prompt == "joined config"
    assert "agent-flat" in loaded
    assert "agent-oto" in loaded
    assert loaded["agent-oto"].user_prompt == "object embed"


def test_load_falls_back_when_postgrest_reports_ambiguous_embed(monkeypatch) -> None:
    """PGRST201 arrives as HTTP 300 with a dict body — not >= 400.

    Treating 300 as success iterated the error keys and returned zero agents,
    so /api/agents/{id}/events 404'd for every owner who had a durable row.
    """
    from agents.store import SupabaseAgentStore

    calls: list[dict[str, Any]] = []

    class _Ambiguous:
        status_code = 300

        def json(self):
            return {
                "code": "PGRST201",
                "message": "Could not embed because more than one relationship was found",
            }

    class _Registry:
        status_code = 200

        def json(self):
            return [{"agent_id": "8fc480d3-240a-41c0-9fdd-e3989c5e96e9"}]

    class _Configs:
        status_code = 200

        def json(self):
            return [
                {
                    "agent_id": "8fc480d3-240a-41c0-9fdd-e3989c5e96e9",
                    "config": {
                        "agent_id": "8fc480d3-240a-41c0-9fdd-e3989c5e96e9",
                        "user_id": "sb-1",
                        "name": "jhkh",
                        "user_prompt": "recovered",
                    },
                }
            ]

    def _get(url, *, headers=None, params=None, timeout=None):  # noqa: ARG001
        calls.append({"url": url, "params": dict(params or {})})
        path = str(url)
        if path.endswith("/agent_registry") and "agent_configs" in str(
            (params or {}).get("select") or ""
        ):
            return _Ambiguous()
        if path.endswith("/agent_registry"):
            return _Registry()
        if path.endswith("/agent_configs"):
            return _Configs()
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(store_module.http_pool, "get", _get)

    store = SupabaseAgentStore("https://example.test", "service-key")
    loaded = store.load("sb-1")

    assert len(loaded) == 1
    assert loaded[0].agent_id == "8fc480d3-240a-41c0-9fdd-e3989c5e96e9"
    assert loaded[0].name == "jhkh"
    assert loaded[0].user_prompt == "recovered"
    assert any("/agent_configs" in c["url"] for c in calls)


def test_graphs_accepts_the_id_list_its_own_schema_advertises() -> None:
    """`multiselect` implies a list of values; strings used to be dropped."""
    from agents.config import normalize_graph_bindings

    out = normalize_graph_bindings(["graph-aaa", "graph-bbb"])
    assert [g.graph_id for g in out] == ["graph-aaa", "graph-bbb"]
    assert [g.priority for g in out] == [1, 2]

    # The dict form and a mixed list keep working.
    mixed = normalize_graph_bindings(
        [{"graph_id": "graph-ccc", "priority": 1}, "graph-ddd"]
    )
    assert [g.graph_id for g in mixed] == ["graph-ccc", "graph-ddd"]
    assert normalize_graph_bindings(["", "  "]) == []


