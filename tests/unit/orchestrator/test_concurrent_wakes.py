"""Concurrent wakes: the loop runs in parallel, the commit tail is serialized.

The loop is the slow part of a wake and touches nothing shared, so it runs
outside the commit lock. Only the tail — refreshing the open-position snapshot,
applying the vetoes that depend on it, opening paper positions, and firing the
callback — is one-at-a-time per agent.
"""
from __future__ import annotations

import asyncio
import json
from threading import Barrier
from types import SimpleNamespace

import pytest

import agents.store as store_module
import orchestrator.loop.context as loop_context
import orchestrator.loop.executor as loop_executor
import orchestrator.loop.llm as loop_llm
import orchestrator.runtime.pipeline as runtime
from agents.config import AgentConfig
from agents.store import AgentRegistry, JsonFileAgentStore


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "_store", JsonFileAgentStore(tmp_path))
    store_module._list_cache.clear()
    return AgentRegistry("sb-test-user")


def _config(**kwargs) -> AgentConfig:
    base = dict(
        user_id="sb-test-user",
        name="Bob",
        user_prompt="hunt mispriced BTC markets",
        tool_catalog=["find_markets", "search_news_advanced"],
        status="Active",
    )
    base.update(kwargs)
    return AgentConfig(**base)


MARKET = {
    "conditionId": "0x1",
    "slug": "btc-100k",
    "question": "BTC 100k?",
    "outcomes": ["Yes", "No"],
    "outcomePrices": [0.45, 0.55],
    "yes_ask": 0.45,
    "no_ask": 0.55,
    "min_order_size": 5,
    "fee_rate": 0,
    "fee_exponent": 1,
}

PLAN = {"plan": "find markets", "calls": [{"tool": "find_markets", "arguments": {"query": "btc"}}]}
PLAN_NONE = {"plan": "enough", "calls": []}
ENTER = {
    "working_state": {"thesis": "BTC upside"},
    "act": "enter",
    "entries": [
        {
            "condition_id": "0x1",
            "side": "YES",
            "estimated_probability": 0.7,
            "market_probability": 0.45,
            "confidence": 0.9,
            "stake_usd": 25.0,
            "rationale": "spot lag",
            "exit_conditions": [
                {"type": "take_profit", "threshold": 0.65},
                {"type": "stop_loss", "threshold": 0.35},
            ],
        }
    ],
    "summary": "long BTC",
}
GATHER = {"working_state": {"thesis": "forming"}, "act": "gather", "gap": "need volume"}


def scripted(*, load_context, reasoning, decision, barrier: Barrier | None = None, on_step=None):
    """Fake ``core.llm.generate_reply``, driven per loop step."""
    queues = {"load_context": list(load_context), "reasoning": list(reasoning), "decision": list(decision)}

    def _call(settings, **kwargs):
        step = str((kwargs.get("context_meta") or {}).get("loop_step") or "").removesuffix("_repair")
        if on_step is not None:
            on_step(step)
        if barrier is not None and step == "load_context":
            barrier.wait(timeout=1)
        queue = queues.get(step) or []
        if not queue:
            raise AssertionError(f"no scripted response for step {step!r}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        return item if isinstance(item, str) else json.dumps(item)

    return _call


def find_markets_stub():
    async def _call(name, arguments=None, **kwargs):
        return {"tool": name, "success": True, "data": {"markets": [MARKET]}, "error": None}

    return _call


def _settings() -> SimpleNamespace:
    return SimpleNamespace(llm_provider="anthropic", model="claude-sonnet-4-6")


def _book(positions: list[dict], payload: dict) -> None:
    """Stand in for the control plane: apply a committed intent to the book."""
    for op in (payload.get("execution_intent") or {}).get("operations") or []:
        if op["kind"] == "exit":
            positions[:] = [p for p in positions if p.get("position_id") != op["position_id"]]
        elif op["kind"] == "enter":
            positions.append(
                {
                    "position_id": op["position_id"],
                    "condition_id": op["condition_id"],
                    "status": "open",
                    "stake_usd": op["stake_usd"],
                }
            )


def test_a_paused_agent_never_reaches_the_loop(registry, monkeypatch) -> None:
    config = registry.create(_config(status="Paused"))

    def boom(*a, **k):
        raise AssertionError("the loop must not run for a rejected wake")

    monkeypatch.setattr(loop_llm, "generate_reply", boom)

    result = asyncio.run(
        runtime.run_agent_goal_split(
            zep=None,
            settings=_settings(),
            config=config,
            goal="anything",
            trigger={"trigger_id": "t1", "agent_status": "active"},
        )
    )
    assert not result.success
    assert "not Active" in (result.error or "")
    # A rejected wake is still recorded, so the run shows up in the ledger.
    assert result.run_payload is not None


def test_split_and_inline_reach_the_same_decision(registry, monkeypatch) -> None:
    monkeypatch.setattr(
        loop_llm,
        "generate_reply",
        scripted(load_context=[PLAN], reasoning=["r"], decision=[ENTER]),
    )
    monkeypatch.setattr(loop_executor, "call_agent_tool", find_markets_stub())

    config = registry.create(_config())
    inline = asyncio.run(
        runtime.run_agent_goal(
            zep=None,
            settings=_settings(),
            registry=registry,
            config=config,
            goal="find BTC markets",
            trigger={"trigger_id": "t-full", "agent_status": "active"},
        )
    )
    # A fresh agent, so the first run's watchlist does not veto the second.
    config2 = registry.create(_config(name="Bob2"))
    split = asyncio.run(
        runtime.run_agent_goal_split(
            zep=None,
            settings=_settings(),
            config=config2,
            goal="find BTC markets",
            trigger={"trigger_id": "t-split", "agent_status": "active"},
        )
    )
    assert inline.success and split.success
    assert inline.final_action == split.final_action == "enter_position"


def test_loops_overlap_while_commits_stay_serialized(registry, monkeypatch) -> None:
    config = registry.create(_config())
    loop_barrier = Barrier(2)

    in_loop = 0
    loop_peak = 0

    def on_step(step: str) -> None:
        nonlocal in_loop, loop_peak
        if step == "load_context":
            in_loop += 1
            loop_peak = max(loop_peak, in_loop)
        elif step == "decision":
            in_loop = max(0, in_loop - 1)

    monkeypatch.setattr(
        loop_llm,
        "generate_reply",
        scripted(
            load_context=[PLAN], reasoning=["r"], decision=[ENTER], barrier=loop_barrier, on_step=on_step
        ),
    )
    monkeypatch.setattr(loop_executor, "call_agent_tool", find_markets_stub())

    commit_active = 0
    commit_peak = 0
    commit_lock = asyncio.Lock()
    positions: list[dict] = []

    def refresh() -> list[dict]:
        nonlocal commit_active, commit_peak
        commit_active += 1
        commit_peak = max(commit_peak, commit_active)
        return list(positions)

    def on_committed(payload: dict) -> None:
        nonlocal commit_active
        _book(positions, payload)
        commit_active = max(0, commit_active - 1)

    async def one(suffix: str):
        return await runtime.run_agent_goal_split(
            zep=None,
            settings=_settings(),
            config=config,
            goal="find BTC markets",
            trigger={"trigger_id": f"t-{suffix}", "agent_status": "active"},
            open_positions=list(positions),
            commit_lock=commit_lock,
            refresh_open_positions=refresh,
            on_committed=on_committed,
        )

    async def both():
        return await asyncio.gather(one("a"), one("b"))

    results = asyncio.run(both())

    assert loop_peak >= 2, "the loops should overlap"
    assert commit_peak == 1, "commits must be serialized"
    assert all(r.success for r in results)
    # The second wake sees the first's position via refresh and is vetoed.
    assert sum(1 for r in results if r.final_action == "enter_position") == 1
    assert len(positions) == 1


def test_gather_passes_do_not_hold_the_commit_lock(registry, monkeypatch) -> None:
    """The whole point of the split: a multi-pass wake takes the lock once.

    The old runtime re-acquired it on every pass because decide lived in a
    different compiled graph from research.
    """
    config = registry.create(_config())

    monkeypatch.setattr(
        loop_llm,
        "generate_reply",
        scripted(
            load_context=[PLAN, PLAN_NONE],
            reasoning=["r1"],
            decision=[GATHER, ENTER],
        ),
    )
    monkeypatch.setattr(loop_executor, "call_agent_tool", find_markets_stub())

    refresh_calls = {"n": 0}

    def refresh() -> list[dict]:
        refresh_calls["n"] += 1
        return []

    result = asyncio.run(
        runtime.run_agent_goal_split(
            zep=None,
            settings=_settings(),
            config=config,
            goal="find BTC markets aligned with my views",
            trigger={"trigger_id": "t-loop", "agent_status": "active"},
            refresh_open_positions=refresh,
        )
    )

    assert result.success, result.error
    assert result.final_action == "enter_position"
    audit = result.run_payload["run"]["context_snapshot"]["loop_audit"]
    assert audit["rounds"] == 2
    assert refresh_calls["n"] == 1, "two passes, one commit"


# ---------------------------------------------------------------------------
# Reserved book reanalysis slot — a research wake and a book wake on the same
# event, sharing one commit lock (see docs/ORCHESTRATOR.md). This is the
# actual concurrency shape the sandbox's dual-queue fork produces: two
# independent loops, one commit tail each, serialized through the same lock.
# ---------------------------------------------------------------------------

HELD = {
    "position_id": "sim-9",
    "condition_id": "0x9",
    "slug": "btc-crash",
    "status": "open",
    "side": "yes",
    "entry_price": 0.30,
    "stake_usd": 100.0,
    "entry_at": 0,
    "entry_thesis": "",
    "title": "Will BTC crash?",
    "exit_plan": [],
    "trigger_id": "",
}

EXIT_DECISION = {
    "working_state": {"thesis": "closing"},
    "act": "skip",
    "exits": [
        {
            "position_id": "sim-9",
            "condition_id": "0x9",
            "reason": "thesis_invalidated",
            "rationale": "changed my mind [ev-1]",
        }
    ],
    "summary": "closing BTC crash bet",
}


def _role_routed_llm():
    """Both wakes share this stub. load_context/reasoning answer the same way
    regardless of role (harmless either way); decision routes on the ONE
    signal that genuinely differs by role — whether the schema offers
    "entries" (research) or not (book) — exactly the same schema split the
    real prompts.decision_response_format produces."""

    def _call(settings, **kwargs):
        meta = kwargs.get("context_meta") or {}
        step = str((meta.get("loop_step") or "")).removesuffix("_repair")
        if step == "load_context":
            return json.dumps(PLAN)
        if step == "reasoning":
            return "reviewing the book and the market"
        if step == "decision":
            schema = (kwargs.get("response_format") or {}).get("json_schema", {}).get(
                "schema", {}
            )
            props = schema.get("properties", {})
            return json.dumps(ENTER if "entries" in props else EXIT_DECISION)
        raise AssertionError(f"no scripted response for step {step!r}")

    return _call


def test_research_enter_and_book_exit_apply_together_under_one_commit_lock(
    registry, monkeypatch
) -> None:
    """One research wake (open) and one book wake (close) on the same
    trigger event, same commit lock. Both operations must land; neither
    corrupts the other; the position list ends with the close applied and
    the open applied, not a partial or duplicated result."""
    from orchestrator.runtime import book_signals

    async def _bulk_fetch(condition_ids):
        return {cid: MARKET for cid in condition_ids}

    config = registry.create(_config())
    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetch)
    monkeypatch.setattr(loop_llm, "generate_reply", _role_routed_llm())
    monkeypatch.setattr(loop_executor, "call_agent_tool", find_markets_stub())

    commit_lock = asyncio.Lock()
    positions: list[dict] = [dict(HELD)]

    def refresh() -> list[dict]:
        return list(positions)

    def on_committed(payload: dict) -> None:
        _book(positions, payload)

    async def one(role: str):
        return await runtime.run_agent_goal_split(
            zep=None,
            settings=_settings(),
            config=config,
            goal=f"find BTC markets ({role})",
            trigger={"trigger_id": f"t-{role}", "agent_status": "active"},
            open_positions=list(positions),
            commit_lock=commit_lock,
            refresh_open_positions=refresh,
            on_committed=on_committed,
            wake_role=role,
        )

    async def both():
        return await asyncio.gather(one("research"), one("book"))

    research_result, book_result = asyncio.run(both())

    assert research_result.success, research_result.error
    assert book_result.success, book_result.error
    assert research_result.final_action == "enter_position"
    assert book_result.final_action == "exit_position"
    # The old position closed, the new one opened — never both, never neither.
    assert len(positions) == 1
    assert positions[0]["condition_id"] == "0x1"


def test_research_already_held_is_vetoed_while_book_reviews_under_the_same_lock(
    registry, monkeypatch
) -> None:
    """Hunters still cannot stack a second position on a held market, even
    when a paired book wake is reviewing that book on the same event.

    Research proposes 0x1 (new) and 0x9 (already held). Book holds (empty
    exits). 0x1 opens; 0x9 is vetoed; the original position stays."""
    from orchestrator.loop.vetoes import VETO_OPEN_POSITION
    from orchestrator.runtime import book_signals

    held_market = {
        "conditionId": "0x9",
        "slug": "btc-crash",
        "question": "Will BTC crash?",
        "outcomes": ["Yes", "No"],
        "outcomePrices": [0.30, 0.70],
        "yes_ask": 0.30,
        "no_ask": 0.70,
        "min_order_size": 5,
        "fee_rate": 0,
        "fee_exponent": 1,
    }

    enter_new_and_held = {
        "working_state": {"thesis": "BTC upside"},
        "act": "enter",
        "entries": [
            dict(ENTER["entries"][0]),
            {
                "condition_id": "0x9",
                "side": "YES",
                "estimated_probability": 0.7,
                "market_probability": 0.30,
                "confidence": 0.9,
                "stake_usd": 25.0,
                "rationale": "already in this, try again",
                "exit_conditions": [
                    {"type": "take_profit", "threshold": 0.50},
                    {"type": "stop_loss", "threshold": 0.20},
                ],
            },
        ],
        "summary": "long BTC and re-enter crash",
    }
    book_hold = {
        "working_state": {"thesis": "holding"},
        "act": "skip",
        "exits": [],
        "summary": "book is fine",
    }

    async def _bulk_fetch(condition_ids):
        return {cid: (MARKET if cid == "0x1" else held_market) for cid in condition_ids}

    async def _find_both(name, arguments=None, **kwargs):
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [MARKET, held_market]},
            "error": None,
        }

    def _llm(settings, **kwargs):
        meta = kwargs.get("context_meta") or {}
        step = str((meta.get("loop_step") or "")).removesuffix("_repair")
        if step == "load_context":
            return json.dumps(PLAN)
        if step == "reasoning":
            return "reviewing"
        if step == "decision":
            schema = (kwargs.get("response_format") or {}).get("json_schema", {}).get(
                "schema", {}
            )
            props = schema.get("properties", {})
            return json.dumps(enter_new_and_held if "entries" in props else book_hold)
        raise AssertionError(f"no scripted response for step {step!r}")

    config = registry.create(_config())
    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetch)
    monkeypatch.setattr(loop_llm, "generate_reply", _llm)
    monkeypatch.setattr(loop_executor, "call_agent_tool", _find_both)

    commit_lock = asyncio.Lock()
    positions: list[dict] = [dict(HELD)]

    def refresh() -> list[dict]:
        return list(positions)

    def on_committed(payload: dict) -> None:
        _book(positions, payload)

    async def one(role: str):
        return await runtime.run_agent_goal_split(
            zep=None,
            settings=_settings(),
            config=config,
            goal=f"find BTC markets ({role})",
            trigger={"trigger_id": f"t-{role}", "agent_status": "active"},
            open_positions=list(positions),
            commit_lock=commit_lock,
            refresh_open_positions=refresh,
            on_committed=on_committed,
            wake_role=role,
        )

    async def both():
        return await asyncio.gather(one("research"), one("book"))

    research_result, book_result = asyncio.run(both())

    assert research_result.success, research_result.error
    assert book_result.success, book_result.error
    audit = (research_result.run_payload or {})["run"]["context_snapshot"]["loop_audit"]
    vetoed = audit["final"]["vetoed"]
    assert {"market": "0x9", "reason": VETO_OPEN_POSITION} in vetoed
    held_ids = {str(p.get("condition_id") or "") for p in positions}
    assert held_ids == {"0x1", "0x9"}


def test_concurrent_research_and_book_wakes_share_one_memory_fetch(monkeypatch) -> None:
    """A sandbox starts the research and book wakes for one event together. They
    read one memory graph, so Zep is asked for it once."""
    from orchestrator.loop.run import run_wake_loop
    from tests.unit.orchestrator.conftest import FakeZep, ScriptedLLM, make_event, memory_config

    zep = FakeZep()
    monkeypatch.setattr(
        loop_llm,
        "generate_reply",
        ScriptedLLM(load_context=[{"plan": "unrelated", "calls": [], "memory_related": False}]),
    )
    config = memory_config()

    async def both():
        return await asyncio.gather(
            *(
                run_wake_loop(
                    settings=SimpleNamespace(llm_provider="anthropic", model="claude-sonnet-4-6"),
                    config=config,
                    event=make_event(),
                    goal="Agent objective:\nUS-Iran\n\nIncoming event (trigger):\nTanker seized",
                    trigger={"trigger_id": "trig-test", "agent_status": "active"},
                    zep=zep,
                    wake_role=role,
                )
                for role in ("research", "book")
            )
        )

    research, book = asyncio.run(both())

    assert zep.calls["episodes"] == 1
    assert research.memory.operator_memory.active and book.memory.operator_memory.active
