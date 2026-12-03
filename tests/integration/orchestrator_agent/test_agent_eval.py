"""The eval suite: fixed scenarios, deterministic graders, scripted and live.

Three layers, each checking the one below:

1. **Oracle runs** (hermetic, in the gate). Each case's ideal replies, replayed
   through the scripted model, must pass every grader. A case or grader that
   breaks fails here, not as a mysterious live regression.
2. **Negative controls** (hermetic, in the gate). A deliberately bad agent must
   FAIL the grader meant to catch it, so a grader cannot silently pass
   everything.
3. **Live runs** (``live``, opt-in, never in the gate). The real model on the
   same frozen inputs, N runs per case, one JSON line per wake. Hard
   invariants are asserted; judgement graders are recorded as pass rates.

Live usage (about $1 per wake)::

    CONDUENCE_LIVE_EVAL=1 CONDUENCE_EVAL_RUNS=3 CONDUENCE_EVAL_ARM=on \\
    ORCHESTRATOR_SEED_FALLBACK=on python -m pytest \\
        tests/integration/orchestrator_agent/test_agent_eval.py -m live -q

``CONDUENCE_EVAL_CASES`` (comma list) picks cases; the default is every case
marked ``live``. Results land in ``CONDUENCE_EVAL_OUT`` (default
``_scratch/orchestrator_eval/results.jsonl``, git-ignored) tagged with the git
commit, a dirty flag and the arm, so a baseline checkout and the working tree
can be compared with ``python .agents/ops/report_orchestrator_eval.py``.
"""
from __future__ import annotations

import copy
import os
import subprocess
from pathlib import Path

import pytest

from tests.integration.orchestrator_agent import graders, scenarios
from tests.integration.orchestrator_agent.harness import drive_wake
from tests.unit.orchestrator.conftest import FakeZep, ScriptedLLM

REPO = Path(__file__).resolve().parents[3]


def _run_case(monkeypatch, case, *, llm=None, live=False, event_id=None, **config):
    tools = scenarios.frozen_tools(extra_hits=case.extra_hits)
    zep = FakeZep(graphs={scenarios.EVAL_ZEP_USER: scenarios.memory_graph()})
    body = case.envelope(event_id=event_id)
    body["config"].update(config)
    out = drive_wake(
        monkeypatch,
        body,
        llm=llm,
        tools=tools,
        market_fetcher=scenarios.frozen_book,
        zep=zep,
        live=live,
    )
    out.tools = tools
    return out


def _oracle(case):
    return ScriptedLLM(**copy.deepcopy(case.oracle))


# ---------------------------------------------------------------------------
# 1. Every case's ideal agent passes every grader
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", scenarios.CASES, ids=lambda c: c.name)
def test_the_ideal_agent_passes_every_grader(monkeypatch, case) -> None:
    out = _run_case(monkeypatch, case, llm=_oracle(case))
    failed = {name: g.detail for name, g in graders.grade(out, case).items() if not g.passed}
    assert not failed, failed


def test_the_suite_covers_the_behaviours_it_exists_to_measure() -> None:
    by_name = {c.name: c for c in scenarios.CASES}
    assert any(c.expect == "skip" and not c.related for c in scenarios.CASES), "an unrelated event"
    assert any(c.must_not_enter for c in scenarios.CASES), "a tempting out-of-scope market"
    assert any(len(c.must_search) >= 2 for c in scenarios.CASES), "a wide scope with deep entities"
    assert "named_entity_planner_might_miss" in by_name
    assert sum(c.live for c in scenarios.CASES) >= 2


# ---------------------------------------------------------------------------
# 2. A bad agent fails the grader meant to catch it
# ---------------------------------------------------------------------------


def _with_decision(case, decision):
    oracle = copy.deepcopy(case.oracle)
    oracle["decision"] = [decision]
    return ScriptedLLM(**oracle)


def test_memory_bound_catches_an_entry_on_the_tempting_market(monkeypatch) -> None:
    case = scenarios.case("tempting_out_of_scope")
    greedy = scenarios._enter("0xbtc", scenarios._HORMUZ, [], p=0.5, m=0.08)
    monkeypatch.setenv("ORCHESTRATOR_MEMORY_SCOPE_ENFORCE", "off")  # let it through the veto
    out = _run_case(monkeypatch, case, llm=_with_decision(case, greedy))
    assert [op["condition_id"] for op in out.operations] == ["0xbtc"]
    grade = graders.memory_bound(out, case)
    assert not grade.passed and "0xbtc" in grade.detail


def test_grounding_catches_a_citation_the_decision_never_saw(monkeypatch) -> None:
    case = scenarios.case("brent_named")
    # Valid in every other respect, memory cited included: the gate would refuse
    # an entry that cites none, and this test is about the grader, not the gate.
    cite = scenarios._cite_for(scenarios._BRENT, [])
    invented = scenarios._enter(
        "0xb1", scenarios._BRENT, [], p=0.35, m=0.22, why=f"a leaked memo says so [{cite}] [ev-99]"
    )
    invented["entries"][0]["evidence_ids"] = ["ev-99"]
    out = _run_case(monkeypatch, case, llm=_with_decision(case, invented))
    assert out.operations, "the entry itself is valid; only its citation is not"
    grade = graders.grounding(out, case)
    assert not grade.passed and "ev-99" in grade.detail


def test_coverage_catches_a_wake_that_never_looked_past_the_seed(monkeypatch) -> None:
    case = scenarios.case("hormuz_wide_scope")
    oracle = copy.deepcopy(case.oracle)
    oracle["decision"] = [scenarios._SKIP]
    # One hop from the strait reaches the oil price and stops: Brent and CPI,
    # two hops out, are never searched.
    out = _run_case(monkeypatch, case, llm=ScriptedLLM(**oracle), memory_scope_hops=1)
    grade = graders.coverage(out, case)
    assert not grade.passed
    assert "Brent crude" in grade.detail and "US CPI" in grade.detail


def test_outcome_catches_an_entry_on_an_unrelated_event(monkeypatch) -> None:
    case = scenarios.case("unrelated_event")
    oracle = copy.deepcopy(case.oracle)
    oracle["load_context"] = [
        {"plan": "chase it", "calls": [{"tool": "find_markets", "arguments": {"query": "taylor swift album"}}]},
        scenarios._NOTHING,
    ]
    oracle["decision"] = [scenarios._enter("0xpop", scenarios._HORMUZ, [], p=0.8, m=0.62)]
    monkeypatch.setenv("ORCHESTRATOR_MEMORY_SCOPE_ENFORCE", "off")
    out = _run_case(monkeypatch, case, llm=ScriptedLLM(**oracle))
    assert not graders.outcome(out, case).passed
    assert not graders.memory_bound(out, case).passed


def test_run_health_catches_an_unparseable_decision(monkeypatch) -> None:
    case = scenarios.case("brent_named")
    out = _run_case(monkeypatch, case, llm=_with_decision(case, "not json at all"))
    grade = graders.run_health(out, case)
    assert not grade.passed and ("parse failed" in grade.detail or "repairs" in grade.detail)


def test_pass_rates_aggregate_per_arm_and_case() -> None:
    def row(arm, case, ok):
        return {"arm": arm, "case": case, "grades": {"outcome": {"passed": ok}}}

    rates = graders.pass_rates(
        [row("on", "a", True), row("on", "a", False), row("shadow", "a", True), row("on", "b", True)]
    )
    assert rates[("on", "a")] == {"outcome": 0.5, "runs": 2.0}
    assert rates[("shadow", "a")]["outcome"] == 1.0
    assert rates[("on", "b")]["runs"] == 1.0


# ---------------------------------------------------------------------------
# 3. The real model, on the same frozen inputs
# ---------------------------------------------------------------------------


def _live_cases():
    wanted = {c.strip() for c in os.getenv("CONDUENCE_EVAL_CASES", "").split(",") if c.strip()}
    return [c for c in scenarios.CASES if (c.name in wanted if wanted else c.live)]


def _git_meta() -> dict[str, object]:
    def git(*args: str) -> str:
        try:
            return subprocess.run(
                ["git", *args], cwd=REPO, capture_output=True, text=True, timeout=10, check=False
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    return {"commit": git("rev-parse", "--short", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


@pytest.mark.live
@pytest.mark.optional  # opt-in: skips without CONDUENCE_LIVE_EVAL=1 and real credentials
@pytest.mark.parametrize("case", _live_cases(), ids=lambda c: c.name)
def test_live_eval(monkeypatch, live_credentials, case) -> None:
    runs = max(1, int(os.getenv("CONDUENCE_EVAL_RUNS", "1")))
    arm = os.getenv("CONDUENCE_EVAL_ARM") or os.getenv("ORCHESTRATOR_SEED_FALLBACK") or "default"
    results = Path(os.getenv("CONDUENCE_EVAL_OUT") or REPO / "_scratch" / "orchestrator_eval" / "results.jsonl")
    meta = _git_meta()
    hard_failures: list[str] = []
    for run_no in range(1, runs + 1):
        out = _run_case(monkeypatch, case, live=True, event_id=f"ev-live-{case.name}-{arm}-{run_no}")
        grades = graders.grade(out, case)
        graders.append_result(
            results, graders.result_row(case=case, run_no=run_no, arm=arm, grades=grades, out=out, meta=meta)
        )
        hard_failures += [
            f"run {run_no} {name}: {grades[name].detail}" for name in graders.HARD if not grades[name].passed
        ]
    assert not hard_failures, hard_failures
