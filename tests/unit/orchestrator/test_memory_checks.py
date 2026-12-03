"""What the operator's memory limits on a trade: citation, horizon, size, break.

Each check goes through ``loop.checks``: ``on`` refuses, ``shadow`` keeps the
entry and records the would-be veto, ``off`` does nothing. Every other grounding
check is off in each test, so a failure names exactly the rule that moved.
"""
from __future__ import annotations

import copy

import pytest

from tests.unit.orchestrator.conftest import *  # noqa: F403
from tests.unit.orchestrator.test_loop_capital import _causal_graph
import orchestrator.loop.memory as operator_memory
from orchestrator.loop import checks
from orchestrator.loop.record import _decision_records
from orchestrator.loop.vetoes import VETO_BEYOND_MEMORY_HORIZON, VETO_MEMORY_CITATION_MISSING
from orchestrator.trading.intent_builder import build_execution_intent

FAR = "2099-12-31"
TARGET = "trade deals"


def _only(monkeypatch, check: str, mode: str) -> None:
    for name in checks.ALL_CHECKS:
        monkeypatch.setenv(checks.env_name(name), mode if name == check else "off")


def _wake(monkeypatch, row: dict, graph: dict, *, end_date: str | None = None):
    """A scoped wake whose one market is about the target entity."""
    # The snapshot is cached per Zep user for the process: a second wake in the
    # same test, on a different graph, must not read the first one's.
    operator_memory.reset_memory_cache()
    ids = node_ids(graph)
    llm = ScriptedLLM(
        load_context=[
            seeded(
                {"plan": "find", "calls": [
                    {"tool": "find_markets", "arguments": {"query": "tariff deals"}, "scope_node": ids["tariff headlines"]}
                ]},
                "tariff headlines",
                graph=graph,
            ),
            PLAN_NOTHING,
        ],
        reasoning=["r"],
        decision=[decision_enter(row)],
    )
    return run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [
            market("0x1", question="Will a trade deal be signed?", end_date=end_date)
        ]}}),
        config=memory_config(),
        zep=FakeZep(graphs={MEMORY_ZEP_USER: graph}),
        wake_role="research",
    )


def _row(graph: dict, rationale: str, **extra) -> dict:
    return {
        **entry("0x1", stake=500.0),
        "rationale": rationale,
        "memory_path": {"scope_node": node_ids(graph)[TARGET], "fact_ids": ["f-bbbb0002"]},
        **extra,
    }


def _shadow(state, check: str) -> list[dict]:
    return [r for r in state.audit.shadow_vetoes.values() if r["check"] == check]


# ---------------------------------------------------------------------------
# Citation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", checks.MODES)
def test_an_entry_must_cite_something_its_path_rests_on(monkeypatch, mode) -> None:
    _only(monkeypatch, checks.MEMORY_CITATION, mode)
    graph = _causal_graph()
    state = _wake(monkeypatch, _row(graph, "I just think deals will stall."), graph)
    [only] = state.decision.entries
    if mode == "on":
        assert only.veto_reason == VETO_MEMORY_CITATION_MISSING
    else:
        assert only.veto_reason == ""
        assert [r["would_veto"] for r in _shadow(state, checks.MEMORY_CITATION)] == (
            [VETO_MEMORY_CITATION_MISSING] if mode == "shadow" else []
        )


@pytest.mark.parametrize(
    "rationale",
    [
        "Headline reversals delay deals, per [f-bbbb0002].",  # a fact on the path
        "As taught in [m-aaaa0002], deals pass through stages.",  # the teaching behind it
    ],
)
def test_citing_the_path_or_its_teaching_satisfies_the_check(monkeypatch, rationale) -> None:
    _only(monkeypatch, checks.MEMORY_CITATION, "on")
    graph = _causal_graph()
    state = _wake(monkeypatch, _row(graph, rationale), graph)
    assert state.decision.entries[0].veto_reason == ""


def test_citing_a_fact_that_is_not_about_this_entity_does_not(monkeypatch) -> None:
    _only(monkeypatch, checks.MEMORY_CITATION, "on")
    graph = _causal_graph()
    state = _wake(monkeypatch, _row(graph, "Relying on [f-bbbb0005] about bitcoin."), graph)
    assert state.decision.entries[0].veto_reason == VETO_MEMORY_CITATION_MISSING


# ---------------------------------------------------------------------------
# Horizon
# ---------------------------------------------------------------------------


def _with_horizon(horizon: str) -> dict:
    graph = _causal_graph()
    for edge in graph["edges"]:
        if edge["uuid_"].startswith("bbbb0002"):
            edge["attributes"] = {"horizon": horizon, "invalidation": "if a framework is signed"}
    return graph


@pytest.mark.parametrize("mode", checks.MODES)
def test_a_market_that_settles_after_the_horizon_is_outside_the_belief(monkeypatch, mode) -> None:
    _only(monkeypatch, checks.MEMORY_HORIZON, mode)
    graph = _with_horizon("by 2099-06-30")
    state = _wake(monkeypatch, _row(graph, "deals stall [f-bbbb0002]"), graph, end_date=FAR)
    [only] = state.decision.entries
    if mode == "on":
        assert only.veto_reason == VETO_BEYOND_MEMORY_HORIZON
    else:
        assert only.veto_reason == ""
        assert len(_shadow(state, checks.MEMORY_HORIZON)) == (1 if mode == "shadow" else 0)


def test_a_market_inside_the_horizon_or_with_no_stated_horizon_is_kept(monkeypatch) -> None:
    _only(monkeypatch, checks.MEMORY_HORIZON, "on")
    inside = _with_horizon("until 2099-12-31")
    state = _wake(monkeypatch, _row(inside, "deals stall [f-bbbb0002]"), inside, end_date="2099-06-30")
    assert state.decision.entries[0].veto_reason == ""
    open_ended = _with_horizon("structural")  # no date to compare
    state = _wake(monkeypatch, _row(open_ended, "deals stall [f-bbbb0002]"), open_ended, end_date=FAR)
    assert state.decision.entries[0].veto_reason == ""


# ---------------------------------------------------------------------------
# The operator's size cap
# ---------------------------------------------------------------------------


def _capped(cap: float) -> dict:
    """The seed carries the operator's own rule: size at most ``cap`` of bankroll."""
    graph = copy.deepcopy(_causal_graph())
    for edge in graph["edges"]:
        if edge["uuid_"].startswith("bbbb0001"):  # User -> tariff headlines
            edge["name"] = "STANCE"
            edge["fact"] = "User sizes tariff trades small"
            edge["attributes"] = {"size_cap_fraction": cap}
    return graph


def _stake(monkeypatch, mode: str, graph: dict):
    _only(monkeypatch, checks.OPERATOR_RULE_CAP, mode)
    state = _wake(monkeypatch, _row(graph, "deals stall [f-bbbb0002]"), graph)
    [only] = state.decision.entries
    return only, state


def test_an_operator_cap_lowers_the_stake_only_when_on(monkeypatch) -> None:
    uncapped, _ = _stake(monkeypatch, "on", _causal_graph())
    for mode in ("off", "shadow"):
        entry_, _ = _stake(monkeypatch, mode, _capped(0.001))
        assert entry_.stake_usd == uncapped.stake_usd
    capped, _ = _stake(monkeypatch, "on", _capped(0.001))
    assert capped.stake_usd < uncapped.stake_usd
    assert capped.stake_clamp_reason == "operator_cap"
    assert capped.memory_size_cap == 0.001


def test_a_cap_can_only_lower_never_raise_a_stake(monkeypatch) -> None:
    uncapped, _ = _stake(monkeypatch, "on", _causal_graph())
    loose, _ = _stake(monkeypatch, "on", _capped(1.0))
    assert loose.stake_usd == uncapped.stake_usd


def test_shadow_records_what_the_cap_would_have_cut(monkeypatch) -> None:
    _entry, state = _stake(monkeypatch, "shadow", _capped(0.001))
    [row] = _shadow(state, checks.OPERATOR_RULE_CAP)
    assert row["would_veto"] == "operator_size_cap"


def test_a_malformed_cap_is_ignored(monkeypatch) -> None:
    graph = _capped(0.001)
    for edge in graph["edges"]:
        if edge.get("attributes", {}).get("size_cap_fraction"):
            edge["attributes"]["size_cap_fraction"] = "a lot"
    uncapped, _ = _stake(monkeypatch, "on", _causal_graph())
    broken, _ = _stake(monkeypatch, "on", graph)
    assert broken.memory_size_cap is None and broken.stake_usd == uncapped.stake_usd


# ---------------------------------------------------------------------------
# The belief's break condition travels with the position
# ---------------------------------------------------------------------------


def test_the_operators_invalidation_and_horizon_are_booked_with_the_position(monkeypatch) -> None:
    _only(monkeypatch, checks.MEMORY_HORIZON, "off")
    graph = _with_horizon("by 2099-06-30")
    state = _wake(monkeypatch, _row(graph, "deals stall [f-bbbb0002]"), graph)
    path = state.decision.entries[0].memory_path
    assert path["invalidation"] == ["if a framework is signed"]
    assert path["horizon"] == ["by 2099-06-30"]
    intent = build_execution_intent(state, decisions=_decision_records(state))
    [op] = [o for o in intent["operations"] if o["kind"] == "enter"]
    assert op["memory_path"]["invalidation"] == ["if a framework is signed"]


def test_the_model_cannot_write_the_limits_itself(monkeypatch) -> None:
    """Only ``scope_node`` and ``fact_ids`` are read from the model; the limits
    come from the operator's memory, never from what the entry claims."""
    _only(monkeypatch, checks.MEMORY_HORIZON, "off")
    graph = _causal_graph()
    row = _row(graph, "deals stall [f-bbbb0002]")
    row["memory_path"]["invalidation"] = ["never"]
    state = _wake(monkeypatch, row, graph)
    assert "invalidation" not in state.decision.entries[0].memory_path


# ---------------------------------------------------------------------------
# A horizon is a window: its end is its latest date
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "horizon",
    [
        "from 2099-01-01 through 2099-06-30",
        "since 2099-01-15, resolves by 2099-12-31",
        "between 2099-02-01 and 2099-09-30",
    ],
)
def test_a_market_inside_a_stated_window_is_not_beyond_its_horizon(monkeypatch, horizon) -> None:
    """Reading the FIRST date took the window's start for its end and refused
    every market inside it."""
    _only(monkeypatch, checks.MEMORY_HORIZON, "on")
    graph = _with_horizon(horizon)
    state = _wake(monkeypatch, _row(graph, "deals stall [f-bbbb0002]"), graph, end_date="2099-06-30")
    assert state.decision.entries[0].veto_reason == ""


def test_a_market_after_the_latest_date_of_the_window_is_still_refused(monkeypatch) -> None:
    _only(monkeypatch, checks.MEMORY_HORIZON, "on")
    graph = _with_horizon("from 2099-01-01 through 2099-03-31")
    state = _wake(monkeypatch, _row(graph, "deals stall [f-bbbb0002]"), graph, end_date="2099-06-30")
    assert state.decision.entries[0].veto_reason == VETO_BEYOND_MEMORY_HORIZON


# ---------------------------------------------------------------------------
# Shadow rows about entries are recomputed, not accumulated
# ---------------------------------------------------------------------------


def test_a_stale_entry_row_does_not_survive_a_full_veto_pass(monkeypatch) -> None:
    """The veto pass runs before and after sizing, under the commit lock. A row
    an earlier pass wrote that the later one would not (a cap judged against a
    stake since re-sized) must not stay in the audit."""
    from orchestrator.loop.vetoes import apply_factual_vetoes

    _only(monkeypatch, checks.MEMORY_HORIZON, "off")
    graph = _causal_graph()
    state = _wake(monkeypatch, _row(graph, "deals stall [f-bbbb0002]"), graph)
    checks.record_shadow(state, checks.OPERATOR_RULE_CAP, "0x1", "operator_size_cap", "a stale pass")
    checks.record_shadow(state, checks.BROKEN_PATH_REVIEW, "sim-1", "held_review_missing", "a position")
    apply_factual_vetoes(state)
    reasons = {r["would_veto"] for r in state.audit.shadow_vetoes.values()}
    assert "operator_size_cap" not in reasons  # entry rows are recomputed
    assert "held_review_missing" in reasons  # position rows are kept


def test_the_cap_row_is_judged_against_the_sized_stake_only(monkeypatch) -> None:
    """Before sizing an entry's stake is the model's own proposal; a cap row
    written then would describe a stake that never exists."""
    from orchestrator.loop.vetoes import apply_factual_vetoes

    _only(monkeypatch, checks.OPERATOR_RULE_CAP, "shadow")
    graph = _capped(0.001)
    state = _wake(monkeypatch, _row(graph, "deals stall [f-bbbb0002]"), graph)
    state.audit.shadow_vetoes.clear()
    apply_factual_vetoes(state, stake_checks=False)
    assert [r for r in state.audit.shadow_vetoes.values() if r["check"] == checks.OPERATOR_RULE_CAP] == []
    apply_factual_vetoes(state)
    assert len([r for r in state.audit.shadow_vetoes.values() if r["check"] == checks.OPERATOR_RULE_CAP]) == 1
