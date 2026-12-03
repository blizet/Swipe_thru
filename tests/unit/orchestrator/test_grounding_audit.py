"""The grounding audit judges a recorded entry by the live gate's own rules.

``loop.grounding.classify_entry`` reads one ``operator_memory.relied_on`` record
(what an entry's memory path rested on, copied in words when the wake ran), and
``loop.record.relied_on`` writes it. Between them, an audit of history and a veto
on a new entry cannot disagree on what "grounded" means, and a run can be judged
long after the memory it relied on has changed.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from tests.unit.orchestrator.conftest import *  # noqa: F403
from tests.unit.orchestrator.test_loop_capital import _causal_graph
from tests.unit.orchestrator.test_memory_checks import _only, _row, _wake
from orchestrator.loop import checks, grounding
from orchestrator.loop.record import build_loop_audit, operator_memory_audit, relied_on

REPO = Path(__file__).resolve().parents[3]


def _record(**overrides) -> dict:
    base = {
        "market": "0x1",
        "side": "NO",
        "yes_means_for_node": "up",
        "market_text": "Will a trade deal be signed?",
        "scope_node": {"id": "n-1", "name": "trade deals", "hop": 1, "placeholder": False},
        "path": [{"id": "f-1", "text": "Headline reversals delay trade deals", "sign": -1}],
        "path_sign": -1,
        "rules": [],
        "evidence": [{"id": "ev-1", "exists": True}],
    }
    base.update(overrides)
    return base


def test_a_grounded_entry_has_no_issues() -> None:
    assert grounding.classify_entry(_record()) == []


@pytest.mark.parametrize(
    ("override", "issue"),
    [
        ({"side": "YES"}, "wrong_side"),
        ({"yes_means_for_node": ""}, "direction_unstated"),
        ({"market_text": "Will the French Prime Minister resign?"}, "market_not_about_entity"),
        ({"scope_node": {"name": "named exchange", "hop": 0, "placeholder": True}}, "placeholder_entity"),
        ({"evidence": [{"id": "ev-1", "exists": True}, {"id": "ev-999", "exists": False}]}, "evidence_missing"),
        ({"path": []}, "path_not_recorded"),
    ],
)
def test_each_way_an_entry_can_be_ungrounded_is_named(override, issue) -> None:
    assert issue in grounding.classify_entry(_record(**override))


def test_an_unsigned_path_cannot_be_on_the_wrong_side() -> None:
    row = _record(path_sign=0, side="YES", yes_means_for_node="")
    assert grounding.classify_entry(row) == []


def test_a_deleted_fact_does_not_stop_a_run_being_judged() -> None:
    """The record carries the words, so the audit never needs today's memory."""
    row = _record()
    assert grounding.classify_entry(row) == []
    row["path"][0]["text"] = ""  # even with the fact's text gone, the entity name remains
    assert "market_not_about_entity" not in grounding.classify_entry(row)


def test_the_summary_counts_unjudged_runs_apart_from_grounded_ones() -> None:
    rows = [
        {"run_id": "a", "issues": []},
        {"run_id": "b", "issues": ["wrong_side", "evidence_missing"]},
        {"run_id": "c", "issues": ["wrong_side"]},
        {"run_id": "d", "issues": None},
    ]
    assert grounding.summarize_audit(rows) == {
        "entries": 4, "judged": 3, "unverifiable": 1, "grounded": 1, "ungrounded": 2,
        "by_issue": {"wrong_side": 2, "evidence_missing": 1},
    }


# ---------------------------------------------------------------------------
# What a real wake records
# ---------------------------------------------------------------------------


def _blocking_graph() -> dict:
    graph = _causal_graph()
    for edge in graph["edges"]:
        if edge["uuid_"].startswith("bbbb0002"):
            edge["attributes"] = {"stance": "blocks", "proximity": -0.9}
    return graph


def test_a_wake_records_what_each_entry_rested_on_in_words(monkeypatch) -> None:
    for name in checks.ALL_CHECKS:
        monkeypatch.setenv(checks.env_name(name), "off")
    graph = _blocking_graph()
    row = {**_row(graph, "deals stall [f-bbbb0002][ev-1]"), "yes_means_for_node": "up", "side": "NO",
           "estimated_probability": 0.85, "market_probability": 0.70}
    state = _wake(monkeypatch, row, graph)
    [record] = relied_on(state)
    assert record["scope_node"]["name"] == "trade deals" and record["scope_node"]["hop"] == 1
    assert [p["text"] for p in record["path"]] == ["Headline reversals delay trade deals"]
    assert record["path"][0]["proximity"] == -0.9 and record["path_sign"] == -1
    assert record["side"] == "NO" and record["yes_means_for_node"] == "up"
    assert record["market_text"].startswith("Will a trade deal be signed?")
    assert record["evidence"] == [{"id": "ev-1", "exists": True}]
    assert grounding.classify_entry(record) == []


def test_the_recorded_words_catch_a_wrong_side_entry_after_the_fact(monkeypatch) -> None:
    for name in checks.ALL_CHECKS:
        monkeypatch.setenv(checks.env_name(name), "off")
    graph = _blocking_graph()
    row = {**_row(graph, "deals will be signed [f-bbbb0002]"), "yes_means_for_node": "up", "side": "YES"}
    [record] = relied_on(_wake(monkeypatch, row, graph))
    assert grounding.classify_entry(record) == ["wrong_side"]


def test_the_run_record_carries_it_so_a_later_audit_needs_nothing_else(monkeypatch) -> None:
    _only(monkeypatch, checks.MARKET_ABOUT_ENTITY, "off")
    graph = _blocking_graph()
    state = _wake(monkeypatch, _row(graph, "deals stall [f-bbbb0002]"), graph)
    assert operator_memory_audit(state)["relied_on"]
    audit = build_loop_audit(state)
    assert "shadow_vetoes" in audit and "dropped_ids" in audit


def test_an_entry_with_no_memory_path_records_nothing_to_judge(monkeypatch) -> None:
    graph = _causal_graph()
    state = _wake(monkeypatch, {**_row(graph, "x"), "memory_path": {}}, graph)
    assert relied_on(state) == []


def test_the_ops_script_loads_and_judges_a_run_row() -> None:
    spec = importlib.util.spec_from_file_location("grounding_audit", REPO / ".agents" / "ops" / "grounding_audit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run = {
        "run_id": "run-1",
        "agent_id": "a",
        "mem": {"relied_on": [_record(side="YES")]},
        "final": {"entries": [{"condition_id": "0x1"}, {"condition_id": "0x2", "veto_reason": "unknown_market"}]},
    }
    old = {"run_id": "run-0", "agent_id": "a", "mem": {}, "final": {"entries": [{"condition_id": "0x9"}]}}
    rows = module.audit_entries([run, old])
    assert [(r["run_id"], r["issues"]) for r in rows] == [("run-1", ["wrong_side"]), ("run-0", None)]
    rates = module.empty_scope_rates(
        [
            {"agent_id": "a", "mem": {"scope_enforced": True}, "final": {"skip_reason": "memory_unrelated"}},
            {"agent_id": "a", "mem": {"scope_enforced": True}, "final": {}},
            {"agent_id": "a", "mem": {}, "final": {"skip_reason": "memory_unrelated"}},
        ]
    )
    assert rates == {"a": {"enforced": 2, "memory_unrelated": 1}}
