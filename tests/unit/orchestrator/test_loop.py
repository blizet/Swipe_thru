"""Control-flow tests for the orchestrator wake loop.

The loop is a state machine — LOAD_CONTEXT → REASONING → DECISION, with loops
on R→LC, D→LC and D→R — terminated by a committing act or the wake budget.
These tests drive the real machine with a scripted model and assert which
edges were taken, in what order, and what the deterministic layers did around
them.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import orchestrator.loop.context as loop_context
import orchestrator.loop.executor as loop_executor
import orchestrator.loop.llm as loop_llm
from orchestrator.loop.record import build_run_payload
from orchestrator.loop.context import (
    MAX_RESEARCH_IN_FLIGHT,
    MAX_RESEARCH_LAUNCHES_PER_ROUND,
)
from orchestrator.loop.run import run_wake_loop
from orchestrator.loop.splice import PendingSplice
from orchestrator.loop.state import ACT_ENTER, ACT_SKIP, WakeBudget
from tests.unit.orchestrator.conftest import *  # noqa: F403
from tests.unit.orchestrator.conftest import _exit_wake

from orchestrator.loop.state import MemoryContext

# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


def test_pending_splice_is_consumed_before_the_first_round(monkeypatch) -> None:
    """A reserved (book) wake that starts with one event but has a newer one
    waiting in its splice must reason about the newer one from its first
    node on — not the one it was handed at call time."""
    spliced_event = make_event()
    spliced_event.event_id = "ev-spliced"
    splice = PendingSplice()
    splice.set(
        {
            "event": spliced_event,
            "trigger": {"trigger_id": "trig-spliced", "agent_status": "active"},
        }
    )

    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        pending_splice=splice,
    )

    assert state.event.event_id == "ev-spliced"
    assert state.trigger["trigger_id"] == "trig-spliced"
    assert state.wake_facts["event_id"] == "ev-spliced"
    assert splice.pop() is None  # consumed exactly once, not left behind


def test_pending_splice_none_is_a_no_op(monkeypatch) -> None:
    """Every caller except the reserved (book) sandbox path passes None —
    this must behave exactly as if the parameter didn't exist."""
    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    state = run_loop(monkeypatch, llm=llm, tools=tool_stub({}))
    assert state.event.event_id == "ev-test-1"  # make_event()'s own id, untouched


def test_each_stage_replays_only_its_own_earlier_turns(monkeypatch) -> None:
    """Stages sharing one model shared one replay lane, so the planner's raw
    JSON reached Reasoning and Decision a second time on top of the fresh
    context already carrying its results. Each stage now replays its own."""
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["reasoned by the OpenAI lane"],
        decision=[DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        config=make_config(model="gpt-6-sol"),
    )

    planner_marker = '"plan": "nothing further needed"'
    assert planner_marker not in llm.user_turns("reasoning")[0]
    assert planner_marker not in llm.user_turns("decision")[0]

    assert set(state.trails.provider_lanes) == {
        "openai:gpt-6-sol:load_context",
        "openai:gpt-6-sol:reasoning",
        "openai:gpt-6-sol:decision",
    }
    lane = state.trails.provider_lanes["openai:gpt-6-sol:reasoning"]
    assert not hasattr(state, "conversation_id")
    assert lane["run_id"] == state.run_id
    assert "provider_conversation_id" not in lane

    payload = build_run_payload(state)
    snapshot = payload.run.context_snapshot
    assert snapshot["run_id"] == state.run_id
    assert "conversation_id" not in snapshot
    assert snapshot["provider_lanes"]["openai:gpt-6-sol:reasoning"]["run_id"] == state.run_id
    assert "provider_message_history" not in snapshot


def test_gather_sends_the_loop_around_and_threads_the_gap(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_NOTHING],
        reasoning=["first look", "second look"],
        decision=[DECISION_GATHER, decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    assert state.round_no == 2
    assert state.final_action == "enter_position"
    planner_turns = llm.user_turns("load_context")
    assert any("current liquidity for the two Hormuz markets" in t for t in planner_turns)
    assert "current liquidity" not in planner_turns[0]
    assert llm.count("reasoning") == 1
    assert llm.count("decision") == 2
    assert 2 <= llm.count("load_context") <= 2 * MAX_CONTEXT_STEPS
    assert state.passes[1].context_reused_reason == "no_new_evidence"
    assert state.passes[1].reasoning_reused is True
    assert state.passes[1].forced_commit is True


def test_working_state_evidence_is_recalled_without_a_planner_recall(monkeypatch) -> None:
    gather_with_citation = {
        **DECISION_GATHER,
        "working_state": {
            "thesis": "forming",
            "evidence_ledger": [
                {
                    "claim": "The tanker seizure is verified.",
                    "evidence_ids": ["ev-1"],
                    "direction": "supports",
                }
            ],
            "reasoning_ledger": [
                {
                    "question": "Does the seizure establish a regional disruption?",
                    "conclusion": "No. It verifies one seizure, not a sustained regional disruption.",
                    "evidence_ids": ["ev-1"],
                }
            ],
        },
    }
    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_NOTHING],
        reasoning=["first look"],
        decision=[gather_with_citation, decision_enter(entry())],
    )

    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    assert state.passes[1].recalled_ids == ["ev-1"]
    assert state.passes[1].context_changed is False
    assert llm.count("reasoning") == 1
    assert "Reasoning ledger" in llm.user_turns("decision")[1]
    assert "It verifies one seizure" in llm.user_turns("decision")[1]
    assert state.working.reasoning_ledger == [
        {
            "question": "Does the seizure establish a regional disruption?",
            "conclusion": "No. It verifies one seizure, not a sustained regional disruption.",
            "evidence_ids": ["ev-1"],
        }
    ]


def test_reasoning_ledger_evidence_is_recalled_without_an_evidence_ledger(
    monkeypatch,
) -> None:
    gather_with_reason = {
        **DECISION_GATHER,
        "working_state": {
            "thesis": "forming",
            "reasoning_ledger": [
                {
                    "question": "Does the seizure establish a regional disruption?",
                    "conclusion": "No. It verifies one seizure, not a sustained regional disruption.",
                    "evidence_ids": ["ev-1"],
                }
            ],
        },
    }
    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_NOTHING],
        reasoning=["first look"],
        decision=[gather_with_reason, decision_enter(entry())],
    )

    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    assert state.passes[1].recalled_ids == ["ev-1"]
    assert "Reasoning ledger" in llm.user_turns("decision")[1]
    assert "It verifies one seizure" in llm.user_turns("decision")[1]


def test_an_exhausted_budget_forces_a_commit_rather_than_abstaining(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["thinking"],
        decision=[DECISION_GATHER, decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        budget=WakeBudget(max_llm_calls=10),
    )

    assert state.round_no == 2
    assert state.decision.act == ACT_ENTER
    assert state.final_action == "enter_position"
    schemas = [c["response_format"] for c in llm.calls if c["step"] == "decision"]
    assert "gather" in schemas[0]["json_schema"]["schema"]["properties"]["act"]["enum"]
    assert "gather" not in schemas[1]["json_schema"]["schema"]["properties"]["act"]["enum"]
    reasoning_schema = schemas[0]["json_schema"]["schema"]["properties"][
        "working_state"
    ]["properties"]["reasoning_ledger"]["items"]
    assert reasoning_schema["required"] == ["question", "conclusion", "evidence_ids"]
    assert "wake budget is exhausted" in llm.systems("decision")[1]


def test_a_wake_commits_immediately_on_a_committing_act(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["done"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )
    assert state.round_no == 1
    assert state.final_action == "enter_position"


def test_unparseable_decision_skips_rather_than_inventing_an_entry(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["thinking"],
        decision=["not json at all"],
    )
    state = run_loop(monkeypatch, llm=llm, tools=tool_stub({}))
    assert state.final_action == "ignore_event"
    assert state.decision.parse_failed
    assert state.decision.skip_reason == "decision_unparseable"
    assert llm.count("decision") == 2


def test_no_prompt_and_no_stage_row_mentions_numbered_passes(monkeypatch) -> None:
    """The loop is an unnumbered state machine — "pass N" must not appear in
    any prompt text or any stage-trace row."""
    import re

    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_NOTHING],
        reasoning=["a", "b"],
        decision=[DECISION_GATHER, DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )
    pattern = re.compile(r"\bpass\s+\d+", re.IGNORECASE)
    for call in llm.calls:
        assert not pattern.search(call["user"])
        assert not pattern.search(call["system"])
        assert "final pass" not in call["user"].lower()
        assert "final pass" not in call["system"].lower()
    trace = build_run_payload(state).run.context_snapshot["stage_trace"]
    assert trace
    assert {row["stage"] for row in trace} <= {
        "load_context",
        "reasoning",
        "decision",
        "await_research",
        "commit",
    }


# ---------------------------------------------------------------------------
# Tool plane
# ---------------------------------------------------------------------------


def test_a_tool_outside_the_allowlist_never_runs(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[
            {"plan": "x", "calls": [{"tool": "get_wallet_overview", "arguments": {"address": "0xa"}}]}
        ],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    tools = tool_stub({"get_wallet_overview": {}})
    state = run_loop(monkeypatch, llm=llm, tools=tools)
    assert tools.seen == []
    skipped = [s for p in state.passes for s in p.skipped_calls]
    assert any(s["reason"] == "not_in_allowlist" for s in skipped)


def test_one_failing_tool_does_not_sink_the_batch(monkeypatch) -> None:
    async def _call(name, arguments=None, **kwargs):
        if name == "websearch":
            raise RuntimeError("upstream exploded")
        return {"tool": name, "success": True, "data": {"markets": [market("0x1")]}, "error": None}

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "both",
                "calls": [
                    {"tool": "find_markets", "arguments": {"query": "hormuz"}},
                    {"tool": "websearch", "arguments": {"query": "brent"}},
                ],
            }
        ],
        reasoning=["r"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    # Scoped to the call that failed: one transient error no longer benches
    # the whole tool for the wake.
    assert "websearch" not in state.trails.failures
    assert any(key.startswith("websearch") for key in state.trails.call_failures)
    assert state.final_action == "enter_position"


PLAN_MARKETS_AND_WEB = {
    "plan": "both",
    "calls": [
        {"tool": "find_markets", "arguments": {"query": "hormuz"}},
        {"tool": "websearch", "arguments": {"query": "brent"}},
    ],
}

_WEB_PACKAGE = {
    "query": "brent",
    "summary": "OPEC discussed supply",
    "findings": [],
    "conflicts": [],
    "open_questions": [],
    "items": [
        {
            "title": "OPEC",
            "url": "https://example.com/opec",
            "content": "cuts",
            "source": "example.com",
        }
    ],
}


def test_websearch_does_not_block_sibling_tools_in_wave(monkeypatch) -> None:
    """Websearch starts in the background; markets still ingest this round."""

    async def _call(name, arguments=None, **kwargs):
        if name == "websearch":
            await asyncio.Event().wait()
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[PLAN_MARKETS_AND_WEB],
        reasoning=["r"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    assert any(t["tool"] == "find_markets" and t["success"] for t in state.trails.tool_trail)
    assert not any(t["tool"] == "websearch" and t.get("success") for t in state.trails.tool_trail)
    assert any(
        s["reason"] == "research_cancelled"
        for p in state.passes
        for s in p.skipped_calls
    )
    web_rows = [t for t in state.trails.tool_trail if t["tool"] == "websearch"]
    assert len(web_rows) == 1
    assert web_rows[0]["status"] == "cancelled"
    assert web_rows[0]["skip_reason"] == "research_cancelled"
    assert state.trails.pending_research == []
    assert state.final_action == "enter_position"


def test_pending_websearch_is_ingested_on_a_later_gather_round(monkeypatch) -> None:
    """A package that finishes after round 1 Load Context appears on the gather round."""
    import orchestrator.loop.run as loop_run

    box: dict[str, asyncio.Future] = {}

    async def _call(name, arguments=None, **kwargs):
        if name != "websearch":
            return {
                "tool": name,
                "success": True,
                "data": {"markets": [market("0x1")]},
                "error": None,
            }
        fut = asyncio.get_running_loop().create_future()
        box["fut"] = fut
        return await fut

    orig = loop_run.load_context

    async def _wrapped(state):
        record = await orig(state)
        fut = box.get("fut")
        if fut is not None and not fut.done() and state.round_no == 1:
            fut.set_result(
                {"tool": "websearch", "success": True, "data": _WEB_PACKAGE, "error": None}
            )
        return record

    monkeypatch.setattr(loop_run, "load_context", _wrapped)
    llm = ScriptedLLM(
        load_context=[PLAN_MARKETS_AND_WEB, PLAN_NOTHING],
        reasoning=["first look", "second look"],
        decision=[DECISION_GATHER, decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    assert state.round_no == 2
    assert "example.com/opec" not in llm.full_prompts("reasoning")[0]
    assert "example.com/opec" in llm.full_prompts("reasoning")[1]
    web_rows = [t for t in state.trails.tool_trail if t["tool"] == "websearch"]
    assert len(web_rows) == 1
    assert web_rows[0]["status"] == "completed"
    assert web_rows[0]["launched_pass"] == 1
    assert web_rows[0]["pass"] == 1
    assert web_rows[0]["latency_ms"] is not None
    assert web_rows[0].get("skip_reason") in {"", None}
    assert not any(
        s["reason"] == "research_pending"
        for p in state.passes
        for s in p.skipped_calls
    )
    assert any(t["tool"] == "websearch" and t.get("success") for t in state.trails.tool_trail)
    assert state.final_action == "enter_position"


def test_gather_waits_briefly_for_pending_research(monkeypatch) -> None:
    """A pending package is given a bounded post-decision harvest opportunity."""
    import orchestrator.loop.run as loop_run

    box: dict[str, asyncio.Future] = {}

    async def _call(name, arguments=None, **kwargs):
        if name != "websearch":
            return {
                "tool": name,
                "success": True,
                "data": {"markets": [market("0x1")]},
                "error": None,
            }
        future = asyncio.get_running_loop().create_future()
        box["future"] = future
        return await future

    original_wait = loop_run.await_pending_research

    async def _complete_during_wait(state, record):
        future = box["future"]
        if not future.done():
            future.set_result(
                {"tool": "websearch", "success": True, "data": _WEB_PACKAGE, "error": None}
            )
        return await original_wait(state, record)

    monkeypatch.setattr(loop_run, "await_pending_research", _complete_during_wait)
    llm = ScriptedLLM(
        load_context=[PLAN_MARKETS_AND_WEB, PLAN_NOTHING],
        reasoning=["first look", "second look"],
        decision=[DECISION_GATHER, decision_enter(entry())],
    )

    state = run_loop(monkeypatch, llm=llm, tools=_call)

    assert state.passes[0].research_wait_ms is not None
    assert state.passes[0].research_completed_during_wait == 1
    assert any(
        item.tool == "websearch" and item.success for item in state.evidence.items
    )


def test_duplicate_websearch_does_not_spawn_a_second_task(monkeypatch) -> None:
    seen: list[str] = []

    async def _call(name, arguments=None, **kwargs):
        seen.append(name)
        if name == "websearch":
            await asyncio.Event().wait()
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "twice",
                "calls": [
                    {"tool": "websearch", "arguments": {"query": "brent"}},
                    {"tool": "websearch", "arguments": {"query": "brent"}},
                    {"tool": "find_markets", "arguments": {"query": "hormuz"}},
                ],
            }
        ],
        reasoning=["r"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    assert seen.count("websearch") == 1
    assert any(s["reason"] == "duplicate_call" for p in state.passes for s in p.skipped_calls)
    assert state.trails.pending_research == []


def test_a_gather_round_that_starts_on_a_spent_budget_runs_no_planner(monkeypatch) -> None:
    """The commit-now trigger at LOAD_CONTEXT: gathering on a spent budget
    would burn the calls reserved for the forced Decision, so the planner is
    skipped and Reasoning proceeds on the evidence already held."""
    seen: list[str] = []

    async def _call(name, arguments=None, **kwargs):
        seen.append(name)
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING, PLAN_MARKETS_AND_WEB],
        reasoning=["a", "b"],
        decision=[DECISION_GATHER, decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=_call,
        budget=WakeBudget(max_llm_calls=5),
    )

    # Round 2 starts with the budget spent; its planner must not run, so the
    # websearch it would have planned never launches.
    assert llm.count("load_context") == 1
    assert seen.count("websearch") == 0
    assert "Gathering skipped" in state.passes[1].plan
    assert state.passes[1].plan == (
        "Gathering skipped — the wake budget is exhausted; "
        "reasoning proceeds on the evidence already held."
    )
    assert state.decision.act == ACT_ENTER


def test_the_launcher_refuses_research_when_the_budget_is_spent(monkeypatch) -> None:
    """Mid-plan guard in executor._launch_research: even if the machine lets a
    partially spent budget reach it, a background launch is refused."""
    monkeypatch.setattr(loop_executor, "_budget_exhausted", lambda state: True)

    async def _call(name, arguments=None, **kwargs):
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_MARKETS_AND_WEB],
            reasoning=["r"],
            decision=[DECISION_SKIP],
        ),
        tools=_call,
    )
    skipped = [s for p in state.passes for s in p.skipped_calls]
    assert any(s["reason"] == "research_not_launched_budget_exhausted" for s in skipped)
    assert state.trails.pending_research == []


def test_pending_research_does_not_change_the_decision(monkeypatch) -> None:
    async def _call(name, arguments=None, **kwargs):
        if name == "websearch":
            await asyncio.Event().wait()
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[PLAN_MARKETS_AND_WEB],
        reasoning=["r"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    assert state.decision.act == ACT_ENTER
    assert state.final_action == "enter_position"
    assert not any(t["tool"] == "websearch" and t.get("success") for t in state.trails.tool_trail)
    assert any(
        s["reason"] == "research_cancelled"
        for p in state.passes
        for s in p.skipped_calls
    )


def test_completed_research_after_decision_is_too_late_not_ingested(monkeypatch) -> None:
    """A package that finishes after DECISION has committed is not evidence.

    The boundary moved: the loop now gives in-flight research a bounded chance to
    land before Reasoning, so work that finishes during Load Context or during
    that wait IS used. What must still never be ingested is work that lands after
    the decision was already made — nothing downstream could act on it, and
    back-dating it into the evidence ledger would misrepresent what the agent saw.
    """
    import orchestrator.loop.run as loop_run

    box: dict[str, asyncio.Future] = {}

    async def _call(name, arguments=None, **kwargs):
        if name != "websearch":
            return {
                "tool": name,
                "success": True,
                "data": {"markets": [market("0x1")]},
                "error": None,
            }
        fut = asyncio.get_running_loop().create_future()
        box["fut"] = fut
        return await fut

    orig = loop_run.decide

    async def _wrapped(state, **kwargs):
        decision = await orig(state, **kwargs)
        fut = box.get("fut")
        if fut is not None and not fut.done():
            fut.set_result(
                {"tool": "websearch", "success": True, "data": _WEB_PACKAGE, "error": None}
            )
            # Let the awaiting task actually resume, so it is genuinely COMPLETE
            # by teardown rather than merely resolvable — otherwise teardown
            # cancels it and the scenario under test never happens.
            await asyncio.sleep(0)
        return decision

    monkeypatch.setattr(loop_run, "decide", _wrapped)
    llm = ScriptedLLM(
        load_context=[PLAN_MARKETS_AND_WEB],
        reasoning=["first look"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    assert state.round_no == 1
    assert state.decision.act == ACT_ENTER
    assert "example.com/opec" not in llm.full_prompts("reasoning")[0]
    assert not any(item.tool == "websearch" for item in state.evidence.items)
    # Work that lands after Decision is finalized on the tool trail at teardown,
    # not through _ingest — so the trail row, asserted below, is where the
    # "too late" fact lives now. Nothing may claim it was unavailable.
    assert not any(
        s["reason"] == "research_unavailable_before_final_decision"
        for p in state.passes
        for s in p.skipped_calls
    )
    web_rows = [t for t in state.trails.tool_trail if t["tool"] == "websearch"]
    assert len(web_rows) == 1
    assert web_rows[0]["status"] == "completed_too_late"
    assert web_rows[0]["launched_pass"] == 1


def test_research_round_launch_cap_skips_extra_queries(monkeypatch) -> None:
    """A round may start only MAX_RESEARCH_LAUNCHES_PER_ROUND new searches."""
    seen: list[str] = []

    async def _call(name, arguments=None, **kwargs):
        seen.append(f"{name}:{((arguments or {}).get('query') or '')}")
        if name == "websearch":
            await asyncio.Event().wait()
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    # One more query than the cap allows, so the cap is what binds regardless of
    # the value it is set to.
    words = ["one", "two", "three", "four", "five", "six", "seven"]
    asked = words[: MAX_RESEARCH_LAUNCHES_PER_ROUND + 1]
    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "one more query than the cap",
                "calls": [
                    *(
                        {"tool": "websearch", "arguments": {"query": w}}
                        for w in asked
                    ),
                    {"tool": "find_markets", "arguments": {"query": "hormuz"}},
                ],
            }
        ],
        reasoning=["r"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    launched = sum(seen.count(f"websearch:{w}") for w in asked)
    assert launched == MAX_RESEARCH_LAUNCHES_PER_ROUND
    assert seen.count(f"websearch:{asked[-1]}") == 0
    assert any(
        s["reason"] == f"over_research_round_limit_{MAX_RESEARCH_LAUNCHES_PER_ROUND}"
        for p in state.passes
        for s in p.skipped_calls
    )
    assert len(state.trails.pending_research) == 0


def test_research_inflight_cap_skips_new_launches(monkeypatch) -> None:
    """In-flight tasks from an earlier round consume the wake-wide research cap."""
    # Let one round fill the whole in-flight budget, so the SECOND round is
    # blocked by the in-flight cap rather than by the per-round cap.
    monkeypatch.setattr(
        loop_executor, "MAX_RESEARCH_LAUNCHES_PER_ROUND", MAX_RESEARCH_IN_FLIGHT
    )
    monkeypatch.setenv("ORCHESTRATOR_PENDING_RESEARCH_WAIT_S", "0")
    seen: list[str] = []

    async def _call(name, arguments=None, **kwargs):
        seen.append(f"{name}:{((arguments or {}).get('query') or '')}")
        if name == "websearch":
            await asyncio.Event().wait()
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "first",
                "calls": [
                    {"tool": "find_markets", "arguments": {"query": "hormuz"}},
                    *(
                        {"tool": "websearch", "arguments": {"query": w}}
                        for w in ["one", "two", "three", "four", "five"][
                            :MAX_RESEARCH_IN_FLIGHT
                        ]
                    ),
                ],
            },
            {
                "plan": "second",
                "calls": [
                    {"tool": "websearch", "arguments": {"query": "later-a"}},
                    {"tool": "websearch", "arguments": {"query": "later-b"}},
                ],
            },
        ],
        reasoning=["first look", "second look"],
        decision=[DECISION_GATHER, decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    assert state.round_no == 2
    inflight_words = ["one", "two", "three", "four", "five"][:MAX_RESEARCH_IN_FLIGHT]
    assert sum(seen.count(f"websearch:{w}") for w in inflight_words) == MAX_RESEARCH_IN_FLIGHT
    assert seen.count("websearch:later-a") == 0
    assert seen.count("websearch:later-b") == 0
    assert any(
        s["reason"] == f"over_research_inflight_limit_{MAX_RESEARCH_IN_FLIGHT}"
        for p in state.passes
        for s in p.skipped_calls
    )


def test_research_launches_consume_the_round_call_budget(monkeypatch) -> None:
    """Pending research counts against the round budget when launched."""
    monkeypatch.setattr(loop_context, "MAX_CALLS_PER_ROUND", 2)
    # This test is about the CALL budget, not the research cap — pin the latter
    # so it cannot be what truncates the plan.
    monkeypatch.setattr(loop_executor, "MAX_RESEARCH_LAUNCHES_PER_ROUND", 1)
    seen: list[str] = []

    async def _call(name, arguments=None, **kwargs):
        seen.append(name)
        if name == "websearch":
            await asyncio.Event().wait()
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "budget",
                "calls": [
                    {"tool": "websearch", "arguments": {"query": "one"}},
                    {"tool": "websearch", "arguments": {"query": "two"}},
                    {"tool": "find_markets", "arguments": {"query": "hormuz"}},
                ],
            }
        ],
        reasoning=["r"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    assert seen.count("websearch") == 1
    assert seen.count("find_markets") == 0
    assert any(
        s["reason"] == "over_round_limit_2" for p in state.passes for s in p.skipped_calls
    )


def test_websearch_timeout_is_failed_partial_not_empty_success(monkeypatch) -> None:
    """A research timeout is stored as a failed partial, and is not sticky."""

    async def _call(name, arguments=None, **kwargs):
        if name == "websearch":
            return {
                "tool": name,
                "success": False,
                "data": None,
                "error": "tool timeout",
                "partial": True,
            }
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[PLAN_MARKETS_AND_WEB],
        reasoning=["r"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)
    assert "websearch" not in state.trails.failures
    web_items = [item for item in state.evidence.items if item.tool == "websearch"]
    # The re-planned identical call gets its one retry, and no more.
    assert len(web_items) == 2
    assert web_items[0].success is False
    assert web_items[0].error == "tool timeout"
    assert web_items[0].salient.get("status") == "timeout"
    assert web_items[0].salient.get("partial") is True
    assert "tool timeout" in llm.full_prompts("reasoning")[0]
    web_rows = [t for t in state.trails.tool_trail if t["tool"] == "websearch"]
    assert len(web_rows) == 2
    assert web_rows[0]["status"] == "timeout"
    assert web_rows[0]["success"] is False
    assert web_rows[0]["latency_ms"] is not None
    assert state.final_action == "enter_position"


# ---------------------------------------------------------------------------
# Preconditions
# ---------------------------------------------------------------------------


def test_a_paused_agent_never_reaches_the_loop(monkeypatch) -> None:
    llm = ScriptedLLM()
    config = make_config()
    config.status = "Paused"
    state = run_loop(monkeypatch, llm=llm, tools=tool_stub({}), config=config)
    assert state.round_no == 0
    assert llm.calls == []
    assert "not Active" in (state.error or "")
    assert state.final_action == "ignore_event"


def test_a_wake_with_no_trigger_is_rejected(monkeypatch) -> None:
    llm = ScriptedLLM()
    monkeypatch.setattr(loop_llm, "generate_reply", llm)
    untriggered = make_event()
    untriggered.payload.pop("local_trigger_id")
    state = asyncio.run(
        run_wake_loop(
            settings=SimpleNamespace(),
            config=make_config(),
            event=untriggered,
            goal="something",
            trigger={},
        )
    )
    assert "trigger_id is required" in (state.error or "")
    assert llm.calls == []


def test_an_agent_with_no_tools_is_rejected(monkeypatch) -> None:
    config = make_config(tool_catalog=[])
    state = run_loop(monkeypatch, llm=ScriptedLLM(), tools=tool_stub({}), config=config)
    assert "no enabled Unified MCP tools" in (state.error or "")


def test_a_later_research_batch_keeps_only_its_unresearched_questions(
    monkeypatch,
) -> None:
    """Overlap is dropped per question, not per call.

    Two batches sharing one question must not re-research it, and must not lose
    the new question sitting beside it — the whole point of batching under a
    launch cap of MAX_RESEARCH_LAUNCHES_PER_ROUND.
    """
    launched: list[list[str]] = []

    async def _call(name, arguments=None, **kwargs):
        args = arguments or {}
        if name == "websearch":
            launched.append(list(args.get("queries") or []))
            return {
                "tool": name,
                "success": True,
                "data": {
                    "query": "q",
                    "summary": "s",
                    "findings": [],
                    "conflicts": [],
                    "open_questions": [],
                    "items": [
                        {"title": "t", "url": "https://a.test/x", "content": "c"}
                    ],
                },
                "error": None,
            }
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "two questions at once",
                "calls": [
                    {
                        "tool": "websearch",
                        "arguments": {"queries": ["alpha question", "beta question"]},
                    }
                ],
            },
            # One planner call per round: a backgrounded search grounds nothing
            # new, so the inner gathering loop does not re-plan within the round.
            {
                "plan": "one repeat, one new",
                "calls": [
                    {
                        "tool": "websearch",
                        # Reworded repeat of alpha, plus a genuinely new one.
                        "arguments": {"queries": ["Alpha  QUESTIONS", "gamma question"]},
                    }
                ],
            },
            PLAN_NOTHING,
        ],
        reasoning=["first", "second"],
        decision=[DECISION_GATHER, DECISION_SKIP],
    )
    run_loop(monkeypatch, llm=llm, tools=_call)

    assert launched == [["alpha question", "beta question"], ["gamma question"]]


def test_research_that_finishes_is_reasoned_over_in_the_same_round(monkeypatch) -> None:
    """A completed search must not cost a whole extra gather round to collect.

    Before this, the only blocking wait sat AFTER Decision, so Reasoning and
    Decision both ran without a search that had already finished, and the wake
    paid a full planner+reasoning+decision round whose only purpose was to pick
    it up. 22 of 63 continuation rounds in the audited fleet were exactly that.
    """
    monkeypatch.setenv("ORCHESTRATOR_PENDING_RESEARCH_WAIT_S", "5")

    async def _call(name, arguments=None, **kwargs):
        if name == "websearch":
            return {
                "tool": name,
                "success": True,
                "data": _WEB_PACKAGE,
                "error": None,
            }
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[PLAN_MARKETS_AND_WEB],
        reasoning=["first look"],
        decision=[decision_enter(entry())],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)

    assert state.round_no == 1, "one round, not two — the search did not cost a gather"
    assert any(item.tool == "websearch" for item in state.evidence.items)
    assert "example.com/opec" in llm.full_prompts("reasoning")[0]


def test_a_round_may_launch_several_searches_at_once(monkeypatch) -> None:
    """One question per round was the whole reason a wake spun five of them."""
    seen: list[str] = []

    async def _call(name, arguments=None, **kwargs):
        seen.append(name)
        return {
            "tool": name,
            "success": True,
            "data": _WEB_PACKAGE if name == "websearch" else {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "several distinct questions",
                "calls": [
                    {"tool": "websearch", "arguments": {"query": "alpha"}},
                    {"tool": "websearch", "arguments": {"query": "bravo"}},
                    {"tool": "websearch", "arguments": {"query": "charlie"}},
                ],
            }
        ],
        reasoning=["r"],
        decision=[decision_enter(entry())],
    )
    run_loop(monkeypatch, llm=llm, tools=_call)
    assert seen.count("websearch") == 3
    assert MAX_RESEARCH_LAUNCHES_PER_ROUND >= 3
    assert MAX_RESEARCH_LAUNCHES_PER_ROUND <= MAX_RESEARCH_IN_FLIGHT, (
        "per-round above in-flight makes the per-round cap unreachable on round 1"
    )


def test_a_gap_asked_twice_forces_a_commit(monkeypatch) -> None:
    """A question nothing available can answer must not buy a third gather.

    One wake asked for "the official BLS release" on four consecutive rounds,
    reworded each time, and committed nothing. Once is a follow-up; twice means
    the loop already gathered on it and came back with the same hole.
    """
    same_gap = {**DECISION_GATHER, "gap": "The official   BLS release"}
    reworded_spacing = {**DECISION_GATHER, "gap": "the official BLS   release"}

    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_FIND, PLAN_FIND, PLAN_FIND],
        reasoning=["a", "b", "c", "d"],
        decision=[same_gap, reworded_spacing, same_gap, decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    # Round 1 states it, round 2 gathers and re-states it, round 3 is forced.
    assert state.round_no == 3
    assert state.passes[2].forced_commit is True
    assert state.passes[2].context_reused_reason == "gap_exhausted"


def test_a_gap_asked_once_still_gets_its_follow_up(monkeypatch) -> None:
    """The detector must not fire on a legitimate first follow-up."""
    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_FIND],
        reasoning=["a", "b"],
        decision=[
            {**DECISION_GATHER, "gap": "current liquidity"},
            decision_enter(entry()),
        ],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )
    assert state.round_no == 2
    assert state.passes[1].forced_commit is False


def test_a_call_dropped_by_a_ceiling_is_shown_to_the_next_planner(monkeypatch) -> None:
    """context.py claims "the agent is told what was not run" — it now is.

    skipped_calls reached the audit only, so a call dropped by a per-round ceiling
    was invisible to the very next planner step and could never be re-requested.
    """
    monkeypatch.setattr(loop_context, "MAX_CALLS_PER_ROUND", 1)

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "two markets",
                "calls": [
                    {"tool": "find_markets", "arguments": {"query": "hormuz"}},
                    {"tool": "find_markets", "arguments": {"query": "brent crude"}},
                ],
            },
            PLAN_NOTHING,
        ],
        reasoning=["a", "b"],
        decision=[DECISION_GATHER, decision_enter(entry())],
    )
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    later_turns = llm.user_turns("load_context")[1:]
    assert any("never run" in t for t in later_turns)
    assert any("brent crude" in t for t in later_turns)


def test_a_pre_dispatch_skip_does_not_consume_a_later_steps_budget(monkeypatch) -> None:
    """A duplicate never leaves the process, so it must not cost a call slot.

    Scope: this is the CROSS-STEP accounting. The budget slice inside a single
    step is applied before dispatch, so a duplicate can still crowd out a sibling
    in the same plan — the planner is now told about that drop (see the
    "never run" line) and can re-request it.
    """
    monkeypatch.setattr(loop_context, "MAX_CALLS_PER_ROUND", 2)
    seen: list[str] = []

    async def _call(name, arguments=None, **kwargs):
        seen.append(f"{name}:{(arguments or {}).get('query')}")
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1")]},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "step 1: one real call",
                "calls": [{"tool": "find_markets", "arguments": {"query": "hormuz"}}],
            },
            {
                "plan": "step 2: a duplicate of it",
                "calls": [{"tool": "find_markets", "arguments": {"query": "hormuz"}}],
            },
            {
                "plan": "step 3: a genuinely new call, which must still fit",
                "calls": [{"tool": "find_markets", "arguments": {"query": "brent"}}],
            },
        ],
        reasoning=["r"],
        decision=[decision_enter(entry())],
    )
    run_loop(monkeypatch, llm=llm, tools=_call)

    assert seen.count("find_markets:hormuz") == 1
    # Budget is 2. The refused duplicate did not spend the second slot.
    assert seen.count("find_markets:brent") == 1


def test_the_window_puts_append_only_evidence_before_the_growing_index() -> None:
    """Order is a caching property, not a cosmetic one.

    The index grows every round. Emitting it first mutated the very front of the
    window text, so two consecutive rounds shared no byte prefix and the provider
    could never match into the window however it was placed.
    """
    from orchestrator.loop.context import _render_sections
    from orchestrator.loop.state import EvidenceItem

    def _item(n: int, round_no: int) -> EvidenceItem:
        return EvidenceItem(
            evidence_id=f"ev-{n}",
            round_no=round_no,
            tool="find_markets",
            arguments={},
            full_text=f"BODY-{n}",
            salient={},
        )

    text = _render_sections([_item(9, 2)], [_item(1, 1)])
    assert "BODY-9" in text and "ev-1" in text
    assert text.index("BODY-9") < text.index("indexed"), (
        "full evidence must precede the index section"
    )


def test_decision_can_re_open_evidence_that_reached_it_as_an_index_line(monkeypatch) -> None:
    """Decision had no recall channel at all — recall was a planner-only field.

    Across the audited fleet the decider committed with 279 of 524 evidence items
    collapsed to one-line stubs it could not open, and the planner never once
    used the affordance either.
    """
    asked = {**DECISION_GATHER, "gap": "need the snapshot body"}
    recall_then_enter = {**decision_enter(entry()), "recall": ["ev-1"]}

    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_NOTHING],
        reasoning=["a", "b"],
        decision=[asked, recall_then_enter],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    assert "ev-1" in state.passes[-1].decision_recalled_ids
    # Bounded: exactly one extra look, never a re-read loop.
    assert llm.count("decision") == 3
    assert state.decision.act == ACT_ENTER


def test_decision_recall_is_bounded_to_one_extra_look(monkeypatch) -> None:
    """A decider that keeps asking must not be able to spin the wake."""
    always_recall = {**decision_enter(entry()), "recall": ["ev-1"]}

    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["a"],
        decision=[always_recall],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )
    # One round: the first decision call plus exactly one recall re-run.
    assert state.round_no == 1
    assert llm.count("decision") == 2


# ---------------------------------------------------------------------------
# The "reason" edge: Decision -> Reasoning without a planner call or a fetch.
# ---------------------------------------------------------------------------

DECISION_REASON = {"act": "reason", "summary": "the argument is not finished"}


def test_reason_returns_to_reasoning_without_paying_for_context(monkeypatch) -> None:
    """Decision needing more THINKING must not cost a planner call and a fetch.

    17 rounds in the audited fleet ran a planner that returned zero tool calls —
    the decider wanted a better argument, not more data, and the only edge
    available charged it for a full gather round.
    """
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["first look", "second, harder look"],
        decision=[DECISION_REASON, decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    assert state.decision.act == ACT_ENTER
    # Reasoning ran twice, Load Context only once — that is the whole point.
    assert llm.count("reasoning") == 2
    assert llm.count("load_context") <= MAX_CONTEXT_STEPS
    assert state.round_no == 1
    assert state.reason_laps == 1


def test_a_reason_lap_is_not_treated_as_stale_context(monkeypatch) -> None:
    """Re-thinking the same evidence is the point, so reuse must not kick in."""
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["a", "b"],
        decision=[DECISION_REASON, decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )
    assert state.current_record.reasoning_reused is False
    assert llm.count("reasoning") == 2


def test_consecutive_reason_laps_are_capped(monkeypatch) -> None:
    """A decider that only ever asks to think must not spin the wake."""
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["a"],
        decision=[DECISION_REASON],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )
    assert state.reason_laps <= 2
    assert state.decision is not None
    # It still ends on a real decision, never on the ceiling alone.
    assert state.final_action in {"enter_position", "exit_position", "ignore_event"}


def test_reason_is_never_offered_on_a_forced_pass() -> None:
    """Both guards: the schema drops it AND the parser demotes it."""
    from orchestrator.loop.decision import _parse
    from orchestrator.loop.prompts import _decision_schema
    from orchestrator.loop.state import ACT_REASON, ACT_SKIP

    for role in ("unified", "research", "book"):
        forced = _decision_schema(force_commit=True, wake_role=role)
        assert "reason" not in forced["properties"]["act"]["enum"]
        open_pass = _decision_schema(force_commit=False, wake_role=role)
        assert "reason" in open_pass["properties"]["act"]["enum"]
        # ...and offering it can be suppressed when the last block was reused.
        suppressed = _decision_schema(
            force_commit=False, wake_role=role, reason_available=False
        )
        assert "reason" not in suppressed["properties"]["act"]["enum"]

    # A model that emits it anyway on a forced pass is demoted, never silently
    # dropped — an unrecognised act would end the wake with no decision at all.
    assert _parse({"act": "reason"}, force_commit=True).act == ACT_SKIP
    assert _parse({"act": "reason"}, force_commit=False).act == ACT_REASON
    # And the synonyms a model actually reaches for map to it, not to skip.
    for word in ("think", "reconsider", "rethink", "re_reason"):
        assert _parse({"act": word}, force_commit=False).act == ACT_REASON


def test_an_endlessly_empty_gathering_wake_terminates_on_the_budget(monkeypatch) -> None:
    """An empty plan is not credited anywhere; the budget is the wall.

    A decider that always gathers over a planner that always plans nothing must
    not spin: with nothing new in the window, Reasoning is reused, the reused
    block forces the commit, and a gather on a forced pass is demoted to skip.
    """
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["a"],
        decision=[DECISION_GATHER],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        budget=WakeBudget(max_llm_calls=6),
    )
    assert state.decision is not None
    assert state.decision.act == ACT_SKIP
    assert "gather" in state.decision.summary or state.decision.gap
    assert llm.count("decision") <= 3


# ---------------------------------------------------------------------------
# Wake budget — the loop's only terminator besides a committing act.
# ---------------------------------------------------------------------------


def test_an_exhausted_llm_budget_forces_the_commit_on_the_next_round(monkeypatch) -> None:
    """Spending the call budget ends the wake at a decision, not at a ceiling.

    The budget bounds cost — including iteration — and it and the commit have
    to terminate the same way: through Decision, with the schema forced.
    """
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING, PLAN_NOTHING],
        reasoning=["thinking", "again"],
        decision=[DECISION_GATHER, decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        budget=WakeBudget(max_llm_calls=7),
    )

    assert state.budget.exhausted() == "llm_call_budget"
    assert state.decision.act in (ACT_ENTER, ACT_SKIP)
    assert state.round_no == 2
    schemas = [c["response_format"] for c in llm.calls if c["step"] == "decision"]
    assert "gather" not in schemas[-1]["json_schema"]["schema"]["properties"]["act"]["enum"]


def test_an_exhausted_budget_never_turns_a_gather_into_an_entry(monkeypatch) -> None:
    """Running out of money is a fact about the balance, not a thesis.

    A wake that only ever asked to gather must report a skip when the budget
    ends it — inferring an entry from a ceiling is the one thing that must not
    happen, exactly as an unparseable decision is read as skip.
    """
    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_NOTHING, PLAN_NOTHING],
            reasoning=["thinking", "again"],
            decision=[DECISION_GATHER, DECISION_SKIP],
        ),
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        budget=WakeBudget(max_llm_calls=7),
    )

    assert state.final_action == "ignore_event"
    assert state.decision.kept_entries == []


def test_the_budget_backstop_skips_when_the_last_decision_call_cannot_run(
    monkeypatch,
) -> None:
    """The backstop in llm.complete fires past the hard ceiling, and a wake must
    still end on an honest skip rather than an exception.

    A repair retry is the one call the per-node check cannot reserve for: the
    forced Decision spends the last hard call, its JSON repair tries the next,
    and that raise is what the backstop catches."""
    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_NOTHING],
            reasoning=["thinking"],
            decision=["not json at all"],
        ),
        tools=tool_stub({}),
        budget=WakeBudget(max_llm_calls=3),
    )
    # planner(1) + reasoning(2) + forced decision(3) spend the budget; the JSON
    # repair retry hits the hard ceiling and raises BudgetExhausted.
    assert state.final_action == "ignore_event"
    assert state.decision.act == ACT_SKIP
    assert state.decision.skip_reason == "budget_exhausted"


def test_a_dispatched_call_costs_budget_and_a_deduped_one_does_not(monkeypatch) -> None:
    """A duplicate the planner re-asked for is a planning mistake, not a spend."""
    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_FIND],
            reasoning=["thinking"],
            decision=[decision_enter(entry())],
        ),
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    dispatched = sum(
        1 for row in state.trails.tool_trail if not str(row.get("skip_reason") or "")
    )
    assert state.budget.spent_tool_calls == dispatched
    assert state.budget.spent_llm_calls == state.llm_calls


def test_every_tool_trail_row_carries_a_stage_and_an_integer_round(monkeypatch) -> None:
    """``round`` and ``pass`` feed int() against a typed DB column, so stage
    attribution needs its own key rather than overwriting them."""
    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_FIND],
            reasoning=["thinking"],
            decision=[decision_enter(entry())],
        ),
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    assert state.trails.tool_trail
    for row in state.trails.tool_trail:
        assert isinstance(row["round"], int)
        assert isinstance(row["pass"], int)
        assert row["stage"] in {"load_context", "decision_reprice"}
    assert any(row["stage"] == "decision_reprice" for row in state.trails.tool_trail), (
        "an entering wake must re-price what it is about to open"
    )


# ---------------------------------------------------------------------------
# Reasoning → Load Context
# ---------------------------------------------------------------------------


def test_reasoning_can_send_the_loop_back_for_context_without_deciding(monkeypatch) -> None:
    """The request edge skips Decision and starts a new gather round.

    The exits from the Reasoning node are not interchangeable: request_context
    routes to LOAD_CONTEXT, never through a Decision that was not produced.
    """
    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_FIND],
        reasoning=[
            reasoning_says(route="request_context", request=context_request()),
            reasoning_says("now I can decide"),
        ],
        decision=[decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    assert llm.count("load_context") >= 2
    assert llm.count("reasoning") == 2
    # Decision ran exactly once — the first round never reached it.
    assert llm.count("decision") == 1
    assert state.round_no == 2
    assert state.reasoning_requests == 1
    assert state.decision is not None and state.decision.act == ACT_ENTER


def test_the_request_reaches_the_planner_as_a_brief_not_a_sentence(monkeypatch) -> None:
    """A return trip carries what the next stage should do, and its targets
    unlock the expensive tools for exactly the thing it named."""
    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_FIND],
        reasoning=[
            reasoning_says(
                route="request_context",
                request=context_request(
                    "who is on the other side of 0x1",
                    purpose="deepen_candidate",
                    targets=[{"kind": "market", "value": "0x1", "why": "thin book"}],
                ),
            ),
            reasoning_says("done"),
        ],
        decision=[DECISION_SKIP],
    )
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    second = llm.user_turns("load_context")[-1]
    assert "purpose: deepen_candidate" in second
    assert "who is on the other side of 0x1" in second
    assert "market: 0x1" in second


def test_the_same_request_twice_is_refused_rather_than_granted(monkeypatch) -> None:
    """One ledger for both edges. Two counters would let a question bounce
    between Reasoning and Decision forever, each believing it asked once."""
    repeat = reasoning_says(
        route="request_context",
        request=context_request("the official BLS release", question_id="bls"),
    )
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=[repeat, repeat, repeat, reasoning_says("fine")],
        decision=[DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    assert state.reasoning_requests == 2
    assert state.request_history.count("bls") == 2
    assert any(
        p.context_reused_reason == "request_exhausted" for p in state.passes
    )
    assert state.decision is not None


def test_a_reused_reasoning_block_never_re_fires_its_request(monkeypatch) -> None:
    """A block produced by no model call is not a routing decision.

    The round a request buys is exactly the round most likely to gather nothing,
    which is exactly when reasoning is reused — so replaying the carried route
    would re-ask for free, forever.
    """
    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_NOTHING, PLAN_NOTHING],
        reasoning=[
            reasoning_says(route="request_context", request=context_request()),
            reasoning_says("second"),
        ],
        decision=[DECISION_GATHER, DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    # Reasoning made exactly one request. Round 2 is the round that request
    # bought, and its block was reused because nothing new arrived — which is
    # precisely the condition that would replay a carried route. It did not:
    # one request in, one round marked, no second edge taken for free.
    assert state.reasoning_requests == 1
    assert sum(1 for p in state.passes if p.requested_by == "reasoning") == 1
    assert any(p.reasoning_reused for p in state.passes)


def test_a_request_defeats_the_planner_skip(monkeypatch) -> None:
    """``_can_reuse_window_without_planning`` short-circuits on an empty gap.

    A structured request that did not also set the legacy string would sail
    past it, and the ask would render as a no-op round over an unchanged window.
    """
    from orchestrator.loop.context import _can_reuse_window_without_planning
    from orchestrator.loop.state import ContextRequest, WakeState

    state = WakeState()
    state.round_no = 2
    assert _can_reuse_window_without_planning(state) is True

    state.request = ContextRequest.parse({"description": "need later expiries"})
    assert _can_reuse_window_without_planning(state) is False


def test_reasoning_recall_reaches_decision_without_buying_a_gather(monkeypatch) -> None:
    """Re-opening an indexed item is the cheap alternative to escalating, so it
    has to actually reach the next stage."""
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=[reasoning_says("checking", recall=["ev-1"])],
        decision=[DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    assert "ev-1" in state.passes[0].recalled_ids
    assert llm.count("load_context") >= 1
    assert state.round_no == 1


# ---------------------------------------------------------------------------
# On-demand tools and the verification round
# ---------------------------------------------------------------------------


def test_an_expensive_tool_is_refused_until_a_request_names_its_subject(
    monkeypatch,
) -> None:
    """Rejection, not omission. A tool merely left out of the catalog is one the
    planner names anyway and is quietly ignored."""
    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "who holds this",
                "calls": [
                    {"tool": "get_smart_money_context", "arguments": {"condition_id": "0x1"}}
                ],
            }
        ],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    tools = tool_stub({"get_smart_money_context": {}})
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tools,
        config=make_config(tool_catalog=["find_markets", "get_smart_money_context"]),
    )

    assert all(name != "get_smart_money_context" for name, _args in tools.seen)
    skipped = [s for p in state.passes for s in p.skipped_calls]
    assert any(s["reason"] == "not_unlocked" for s in skipped)


def test_naming_a_subject_unlocks_exactly_that_tool_family(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[
            PLAN_FIND,
            {
                "plan": "now pull smart money",
                "calls": [
                    {"tool": "get_smart_money_context", "arguments": {"condition_id": "0x1"}}
                ],
            },
        ],
        reasoning=[
            reasoning_says(
                route="request_context",
                request=context_request(
                    "who is on the other side",
                    purpose="deepen_candidate",
                    targets=[{"kind": "market", "value": "0x1"}],
                ),
            ),
            reasoning_says("done"),
        ],
        decision=[DECISION_SKIP],
    )
    tools = tool_stub(
        {
            "find_markets": {"markets": [market("0x1")]},
            "get_smart_money_context": {"condition_id": "0x1", "holders": []},
        }
    )
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tools,
        config=make_config(tool_catalog=["find_markets", "get_smart_money_context"]),
    )

    assert any(name == "get_smart_money_context" for name, _args in tools.seen)


def test_decision_can_re_price_a_market_it_already_priced(monkeypatch) -> None:
    """``seen_calls`` is wake-wide and ``call_key`` deterministic, so without a
    force the freshness check is rejected as a duplicate before dispatch."""
    calls: list[str] = []

    async def _call(name, arguments=None, **kwargs):
        calls.append(f"{name}:{(arguments or {}).get('condition_id', '')}")
        if name == "find_markets":
            return {"tool": name, "success": True, "data": {"markets": [market("0x1")]}, "error": None}
        return {
            "tool": name,
            "success": True,
            "data": {"market": market("0x1", price=0.31)},
            "error": None,
        }

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "find then price",
                "calls": [
                    {"tool": "find_markets", "arguments": {"query": "hormuz"}},
                    {"tool": "get_market_snapshot", "arguments": {"condition_id": "0x1"}},
                ],
            }
        ],
        reasoning=["r"],
        decision=[{**DECISION_SKIP, "verify_markets": ["0x1"]}],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)

    snapshots = [c for c in calls if c.startswith("get_market_snapshot")]
    assert len(snapshots) >= 2, "the verification round must reach the tool"
    assert state.passes[0].decision_verified is True
    assert any(row.get("stage") == "decision_verify" for row in state.trails.tool_trail)


def test_decision_may_not_price_a_market_it_is_not_considering(monkeypatch) -> None:
    """Grounded is a weaker claim than under consideration: after a wide sweep
    forty ids are grounded. This is a freshness check, not a second search."""
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["r"],
        decision=[{**DECISION_SKIP, "verify_markets": ["0xnever-seen"]}],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )

    skipped = [s for p in state.passes for s in p.skipped_calls]
    assert any(s["reason"] == "not_a_candidate" for s in skipped)


def test_a_market_seen_only_by_a_verification_call_is_still_unknown(monkeypatch) -> None:
    """Read-only ingest: a refreshed price may reach the window, a new market id
    may not reach the grounding registry."""
    from orchestrator.loop.executor import run_readonly
    from orchestrator.loop.state import PassRecord, WakeState

    state = WakeState(config=SimpleNamespace(agent_id="a"))
    state.allowed_tools = {"get_market_snapshot"}
    state.trails.id_registry["condition_id"].add("0x1")
    record = PassRecord(round_no=1)

    async def _call(name, arguments=None, **kwargs):
        return {
            "tool": name,
            "success": True,
            "data": {"markets": [market("0x1"), market("0xnew")]},
            "error": None,
        }

    monkeypatch.setattr(loop_executor, "call_agent_tool", _call)
    import asyncio

    asyncio.run(
        run_readonly(
            state,
            record,
            [{"tool": "get_market_snapshot", "arguments": {"condition_id": "0x1"}}],
            stage="decision_verify",
        )
    )

    assert "0xnew" not in state.trails.id_registry["condition_id"]
    assert "0xnew" not in state.markets.rows


# ---------------------------------------------------------------------------
# The reserved book worker: entry node is REASONING, not LOAD_CONTEXT.
# ---------------------------------------------------------------------------


def test_a_book_wake_starts_at_reasoning_without_a_planner(monkeypatch) -> None:
    """The reserved worker's subject is its open book — settlement seeded the
    marks, so no planner call and no tool round before the first Reasoning."""
    llm = ScriptedLLM(reasoning=["book walk"], decision=[DECISION_SKIP])
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        wake_role="book",
        open_positions=[held_position()],
    )

    assert llm.count("load_context") == 0
    assert llm.count("reasoning") == 1
    assert llm.count("decision") == 1
    assert state.passes
    assert state.passes[0].context_reused_reason == "book_bootstrap"
    assert "open book" in state.passes[0].plan
    assert state.decision is not None


def test_a_book_wake_with_an_empty_book_reviews_nothing_and_skips(monkeypatch) -> None:
    """A reserved wake forked for an agent holding nothing has no subject —
    it must end in a skip without spending a single model call."""
    llm = ScriptedLLM()
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        wake_role="book",
        open_positions=[],
    )
    assert llm.calls == []
    assert state.decision is not None
    assert state.decision.act == ACT_SKIP
    assert state.decision.skip_reason == "book_review_nothing_open"
    assert state.final_action == "ignore_event"


def test_a_book_wake_can_request_context_for_a_held_position(monkeypatch) -> None:
    """If the book alone cannot answer, the reasoner takes the R→LC edge and
    the planner is briefed with the held position — no discovery."""
    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "snapshot the held market",
                "calls": [
                    {
                        "tool": "get_market_snapshot",
                        "arguments": {"condition_id": "0x9"},
                    }
                ],
            }
        ],
        reasoning=[
            reasoning_says(
                route="request_context",
                request=context_request(
                    "verify the mark on 0x9", purpose="verify_price"
                ),
            ),
            reasoning_says("the mark is stale but the thesis holds"),
        ],
        decision=[DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"get_market_snapshot": {"market": market("0x9")}}),
        wake_role="book",
        open_positions=[held_position()],
    )

    assert llm.count("load_context") >= 1
    assert llm.count("reasoning") == 2
    brief = llm.user_turns("load_context")[0]
    assert "purpose: verify_price" in brief
    assert "verify the mark on 0x9" in brief
    assert state.round_no == 2
    assert state.decision.act == ACT_SKIP


def test_a_book_wake_can_run_find_markets_after_reasoning_asks(monkeypatch) -> None:
    """Book may call find_markets for comparison; it still cannot open entries."""
    from orchestrator.loop.prompts import planner_system, reasoner_system

    tools = tool_stub({"find_markets": {"markets": [market("0x1")]}})
    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "compare peers",
                "calls": [{"tool": "find_markets", "arguments": {"query": "hormuz"}}],
            }
        ],
        reasoning=[
            reasoning_says(
                route="request_context",
                request=context_request(
                    "fresh snapshot for 0x9", purpose="verify_price"
                ),
            ),
            reasoning_says("done"),
        ],
        decision=[DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tools,
        wake_role="book",
        open_positions=[held_position()],
    )
    assert any(name == "find_markets" for name, _args in tools.seen)
    assert "find_markets" in planner_system("book")
    assert "find_markets" in reasoner_system("book")
    assert "<choosing_market>" in reasoner_system("research")
    assert state.decision.kept_entries == []


# --- scoped access: requests that name tools, failures that name calls -------


def test_a_decision_gather_could_never_unlock_the_tool_it_asked_for(monkeypatch) -> None:
    """Decision's schema had no context_request, so its gather became a bare gap
    with no targets and unlocked nothing. Naming the tool now opens it."""
    llm = ScriptedLLM(
        load_context=[
            PLAN_FIND,
            {
                "plan": "pull positioning as asked",
                "calls": [
                    {"tool": "get_smart_money_context", "arguments": {"condition_id": "0x1"}}
                ],
            },
        ],
        reasoning=["r", "r again"],
        decision=[
            {
                "working_state": {"thesis": "forming"},
                "act": "gather",
                "gap": "who is positioned in 0x1",
                "context_request": {
                    "purpose": "deepen_candidate",
                    "description": "smart-money positioning on 0x1",
                    "tools": ["get_smart_money_context"],
                },
                "summary": "need positioning",
            },
            DECISION_SKIP,
        ],
    )
    tools = tool_stub(
        {
            "find_markets": {"markets": [market("0x1")]},
            "get_smart_money_context": {"condition_id": "0x1", "holders": []},
        }
    )
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tools,
        config=make_config(tool_catalog=["find_markets", "get_smart_money_context"]),
    )

    assert any(name == "get_smart_money_context" for name, _args in tools.seen)


def test_one_failed_call_benched_every_other_call_to_the_same_tool(monkeypatch) -> None:
    """A single upstream error on one market's snapshot disabled
    get_market_snapshot for the whole wake, so no other market got priced."""
    priced: list[str] = []

    async def _call(name, arguments=None, **kwargs):
        args = dict(arguments or {})
        if name == "find_markets":
            return {
                "tool": name,
                "success": True,
                "data": {"markets": [market("0x1"), market("0x2")]},
                "error": None,
            }
        priced.append(args.get("condition_id", ""))
        if args.get("condition_id") == "0x1":
            return {"tool": name, "success": False, "status": "error", "code": "upstream",
                    "data": None, "error": "upstream 502"}
        return {"tool": name, "success": True, "data": {"market": market("0x2")}, "error": None}

    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "find, then price the first",
                "calls": [
                    {"tool": "find_markets", "arguments": {"query": "hormuz"}},
                    {"tool": "get_market_snapshot", "arguments": {"condition_id": "0x1"}},
                ],
            },
            {
                "plan": "price the second",
                "calls": [{"tool": "get_market_snapshot", "arguments": {"condition_id": "0x2"}}],
            },
        ],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    state = run_loop(monkeypatch, llm=llm, tools=_call)

    assert "0x2" in priced
    assert "get_market_snapshot" not in state.trails.failures


def test_an_unknown_target_kind_was_read_as_a_market() -> None:
    """``ContextTarget.parse`` coerced any unknown kind to "market", unlocking
    market tools for a subject that is not one. It is refused and recorded."""
    from orchestrator.loop.state import ContextRequest
    from unified_mcp.manifest import ON_DEMAND_BY_TARGET

    request = ContextRequest.parse(
        {"description": "what did the chair say", "targets": [{"kind": "person", "value": "Powell"}]}
    )

    assert request.targets == []
    assert request.rejected_targets == ["person:Powell"]
    assert request.unlocked_tools(ON_DEMAND_BY_TARGET) == set()


def test_a_memory_search_miss_marked_the_whole_graph_empty(monkeypatch) -> None:
    """Zero hits for one query set ``memory_graph_empty`` and suppressed every
    later, unrelated search; a miss now stays a miss for its own query."""
    import asyncio

    async def no_hits(tool, args, **_kwargs):
        return {"tool": tool, "success": True, "data": {"node_count": 0, "edge_count": 0}}

    monkeypatch.setattr(loop_executor, "call_memory_tool", no_hits)
    state = make_wake_state(zep=None, config=SimpleNamespace(agent_id="agent-1"), allowed_tools={"search_memory_graph", "load_memory_graph"}, memory=MemoryContext(bindings=None, memory_graph_empty=False))
    for tool in ("search_memory_graph", "load_memory_graph"):
        asyncio.run(loop_executor._invoke_mcp(state, tool, {"query": "powell"}))

    assert state.memory.memory_graph_empty is False


def test_a_verification_on_a_forced_pass_spent_the_commit_reserve(monkeypatch) -> None:
    """Verification and its Decision re-ask ran unchecked, so on a pass where
    only the commit reserve was left they could push the wake past its hard
    limit and end it as a skip. With nothing spare, the first answer stands."""
    tools = tool_stub(
        {
            "find_markets": {"markets": [market("0x1")]},
            "get_market_snapshot": {"market": market("0x1")},
        }
    )
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["thinking"],
        decision=[{**DECISION_SKIP, "verify_markets": ["0x1"]}, DECISION_SKIP],
    )
    state = run_loop(monkeypatch, llm=llm, tools=tools, budget=WakeBudget(max_llm_calls=4))

    assert len(llm.full_prompts("decision")) == 1
    assert not any(name == "get_market_snapshot" for name, _args in tools.seen)
    assert state.decision.skip_reason == DECISION_SKIP["skip_reason"]


# ---------------------------------------------------------------------------
# Operator memory
# ---------------------------------------------------------------------------


def _memory_state(time_cap, *, zep=None):
    from orchestrator.loop.state import WakeState
    from orchestrator.mcp.memory_tools import resolve_memory_bindings

    config = memory_config()
    return WakeState(config=config, zep=zep if zep is not None else FakeZep(), time_cap=time_cap, memory=MemoryContext(bindings=resolve_memory_bindings(config)))


def test_operator_memory_is_in_every_stage_even_when_the_window_spills(
    monkeypatch, frozen_clock
) -> None:
    """Memory reached the model only as ev-1, the first item evicted once market
    searches filled the window. Pinned, every teaching and every active fact is
    in every planner, reasoning and decision call while evidence spills."""
    huge = "Q" * 130_000
    tools = tool_stub(
        {
            "find_markets": [
                {"markets": [market("0x1", question=huge)]},
                {"markets": [market("0x2", question=huge)]},
            ]
        }
    )
    hormuz = node_ids()["strait of hormuz"]
    llm = ScriptedLLM(
        load_context=[
            seeded(
                {
                    "plan": "two wide sweeps",
                    "calls": [
                        {"tool": "find_markets", "arguments": {"query": "hormuz tanker"}, "scope_node": hormuz},
                        {"tool": "find_markets", "arguments": {"query": "shipping insurance"}, "scope_node": hormuz},
                    ],
                },
                "strait of hormuz",
            ),
            PLAN_NOTHING,
        ],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    state = run_loop(monkeypatch, llm=llm, tools=tools, config=memory_config(), zep=FakeZep())

    assert state.window_spills, "the window must be under eviction pressure"
    pinned = [TEACHING_TARIFFS, TEACHING_DEALS, TEACHING_BITCOIN]
    pinned += [f"[{fact.id}]" for fact in state.memory.operator_memory.facts]
    for step in ("load_context", "reasoning", "decision"):
        seen = llm.full_prompts(step)
        assert seen, step
        for prompt in seen:
            assert not [item for item in pinned if item not in prompt], step


def test_an_invalidated_expired_or_future_fact_is_never_pinned(frozen_time_cap) -> None:
    """A fact Zep invalidated, one that expired, and one not yet in effect at the
    wake's own clock are left out; every active fact is in."""
    from orchestrator.loop import memory

    snapshot = asyncio.run(memory.load_operator_memory(_memory_state(frozen_time_cap)))

    assert sorted(fact.text for fact in snapshot.facts) == [
        "Headline reversals delay trade deals",
        "Tanker seizures in the strait close shipping lanes",
        "Trade deals reroute shipping lanes",
        "User stands down on bitcoin intraday near expiry",
        "User treats tariff headlines as unreliable",
        "Watch the Federal Register for new instruments",
    ]


def test_the_pinned_block_keeps_every_teaching_and_trims_only_derived_facts(
    frozen_time_cap,
) -> None:
    """Over budget, derived facts go — never a teaching (the operator's own words)
    and never a fact the operator wrote directly. Ids grow past six hex chars
    only where two would collide."""
    from orchestrator.loop import memory, prompts

    snapshot = asyncio.run(memory.load_operator_memory(_memory_state(frozen_time_cap)))
    teachings = sum(len(memory.teaching_line(t)) + 1 for t in snapshot.teachings)
    # The budget counts the line as rendered: direction and [n-…] ids included.
    written = sum(len(memory.fact_line(f, snapshot)) + 1 for f in snapshot.facts if f.operator_written)
    first = next(f for f in snapshot.facts if not f.operator_written)

    selection = memory.pin_selection(
        snapshot, budget=teachings + written + len(memory.fact_line(first, snapshot)) + 1
    )

    assert [t.id for t in selection.teachings] == ["m-aaaa0001", "m-aaaa0002", "m-aaaa0003"]
    assert [f.id for f in selection.facts] == ["f-bbbb0001", "f-bbbb0006"]
    assert selection.omitted_facts == 4
    assert prompts.render_operator_memory(memory.OperatorMemory(), max_chars=80_000) == ("", None)


@pytest.mark.parametrize(
    ("role", "answer", "enforce", "skipped"),
    [
        ("research", "seed", "on", False),
        ("research", "empty", "on", True),
        # Fails closed: the old yes/no failed open and said "yes" to 43 of 45
        # audited wakes. No checkable seed, no research.
        ("research", "missing", "on", True),
        ("research", "unknown", "on", True),
        ("research", "hub", "on", True),
        ("unified", "missing", "on", True),
        ("unified", "seed", "on", False),
        # The emergency switch restores the old behaviour: only an explicit
        # "nothing relates" skips.
        ("research", "missing", "off", False),
        ("research", "legacy_false", "off", True),
    ],
)
def test_a_wake_with_memory_goes_on_only_with_a_seed_it_can_check(
    monkeypatch, role, answer, enforce, skipped
) -> None:
    """The opening planner step names the memory entities the event is about.
    Only a seed that exists in the snapshot, and is not the operator's own hub
    node, lets the wake research; otherwise it ends there, before any tool."""
    monkeypatch.setenv("ORCHESTRATOR_MEMORY_SCOPE_ENFORCE", enforce)
    ids = node_ids()
    plan = {
        "plan": "sweep the strait",
        "calls": [
            {
                "tool": "find_markets",
                "arguments": {"query": "hormuz tanker"},
                "scope_node": ids["strait of hormuz"],
            }
        ],
    }
    plan = {
        "seed": {**plan, "seed_node_ids": [ids["strait of hormuz"]]},
        "empty": {**plan, "seed_node_ids": []},
        "missing": plan,
        "unknown": {**plan, "seed_node_ids": ["n-ffffffff"]},
        "hub": {**plan, "seed_node_ids": [ids[MEMORY_ZEP_USER]]},
        "legacy_false": {**plan, "memory_related": False},
    }[answer]
    llm = ScriptedLLM(load_context=[plan, PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    tools = tool_stub({"find_markets": {"markets": [market("0x1")]}})

    state = run_loop(
        monkeypatch, llm=llm, tools=tools, config=memory_config(), zep=FakeZep(), wake_role=role
    )

    if skipped:
        assert state.decision.skip_reason == "memory_unrelated"
        assert len(llm.calls) == 1
        assert tools.seen == []
    else:
        assert state.decision.skip_reason != "memory_unrelated"
        assert llm.count("reasoning") == 1
    if answer == "seed" and enforce == "on":
        assert state.memory.memory_scope is not None and state.memory.memory_scope.active
        assert state.memory.memory_verdict["seed_node_ids"] == [ids["strait of hormuz"]]


def test_discovery_outside_the_memory_scope_is_dropped_and_each_scope_entity_searched(
    monkeypatch,
) -> None:
    """A discovery call must name the in-scope entity it is for; one that does
    not, or names one outside the scope, never runs. The loop also searches
    every scope entity once, in the same wave, so a market about it is found
    even when the planner did not think to look."""
    ids = node_ids()
    plan = seeded(
        {
            "plan": "look",
            "calls": [
                {"tool": "find_markets", "arguments": {"query": "hormuz tanker"}, "scope_node": ids["strait of hormuz"]},
                {"tool": "find_markets", "arguments": {"query": "russia ukraine ceasefire"}},
                {"tool": "find_markets", "arguments": {"query": "bitcoin up down"}, "scope_node": ids["bitcoin intraday"]},
                {"tool": "websearch", "arguments": {"queries": ["who seized the tanker"]}},
                {"tool": "websearch", "arguments": {"queries": ["strait of hormuz tanker seizure"]}},
            ],
        },
        "strait of hormuz",
    )
    llm = ScriptedLLM(load_context=[plan, PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    tools = tool_stub({"find_markets": {"markets": [market("0x1")]}, "websearch": {"items": []}})

    state = run_loop(
        monkeypatch, llm=llm, tools=tools, config=memory_config(), zep=FakeZep(), wake_role="research"
    )

    searched = [args.get("query") for name, args in tools.seen if name == "find_markets"]
    assert "hormuz tanker" in searched
    assert "strait of hormuz" in searched, "the scope entity itself is searched"
    assert "russia ukraine ceasefire" not in searched
    assert "bitcoin up down" not in searched
    dropped = [c for c in state.passes[0].skipped_calls if c.get("reason") == "out_of_memory_scope"]
    assert {c["arguments"]["query"] for c in dropped if c["tool"] == "find_markets"} == {
        "russia ukraine ceasefire",
        "bitcoin up down",
    }
    # Open-world research is held to the scope as well (``external_anchor``): the
    # question that names an in-scope entity runs, the one that names none does not.
    refused = [q for c in dropped if c["tool"] == "websearch" for q in c["arguments"]["queries"]]
    assert refused == ["who seized the tanker"]
    # Every market a tagged search surfaced is attributed to its entity.
    assert state.markets.market_scope.get("0x1") == state.memory.memory_scope.by_short_id(ids["strait of hormuz"]).uuid


def test_a_research_wake_with_unloadable_memory_skips_without_failing(monkeypatch) -> None:
    """Whether the event relates to memory cannot be tested, so it is not
    researched — and the wake still completes, it does not fail."""
    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])

    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        config=memory_config(),
        zep=FakeZep(fail=True),
        wake_role="research",
    )

    assert state.decision.skip_reason == "memory_unavailable"
    assert not state.error
    assert llm.calls == []


def test_a_book_wake_is_never_skipped_for_memory(monkeypatch) -> None:
    """Managing what is already held never waits on memory: with Zep down, the
    book wake still reasons and decides."""
    state = _exit_wake(
        monkeypatch,
        DECISION_SKIP,
        config=memory_config(),
        zep=FakeZep(fail=True),
        wake_role="book",
    )

    assert state.decision.skip_reason != "memory_unavailable"
    assert state.reasoning_blocks
