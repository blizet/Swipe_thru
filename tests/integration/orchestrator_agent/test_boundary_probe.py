"""Boundary probe: scripted wakes that attempt each way out of memory, plus controls.

Not a gate. It RECORDS what the wake did with each attempt, so one file reads a
baseline checkout and a changed tree alike; ``test_boundary.py`` asserts the
behaviour the changes promise. Each row says whether the leak ran (``leaked``)
and whether the legitimate control still went through (``control_ok``), the two
numbers a boundary change is judged on: what got out, and what it cost.

    CONDUENCE_PROBE_TAG=baseline python -m pytest \\
        tests/integration/orchestrator_agent/test_boundary_probe.py -q

Rows land in ``_scratch/boundary_probe/<tag>.json`` (git-ignored). $0: the model
is scripted, the tools are frozen.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from tests.integration.orchestrator_agent import graders, scenarios
from tests.integration.orchestrator_agent.harness import drive_wake
from tests.unit.orchestrator.conftest import FakeZep, ScriptedLLM

REPO = Path(__file__).resolve().parents[3]
HORMUZ_CASE = "hormuz_wide_scope"
_FACT_HORMUZ_OIL = scenarios.fact_id(scenarios._E["hormuz_oil"][0])
_FACT_OIL_BRENT = scenarios.fact_id(scenarios._E["oil_brent"][0])
_PATH = scenarios.path_to("hormuz_oil", "oil_brent")
_HORMUZ_NODE = scenarios.node_id(scenarios._HORMUZ)

_CITED = (
    f"Hormuz disruption pushes oil up [{_FACT_HORMUZ_OIL}] and Brent reprices first "
    f"[{_FACT_OIL_BRENT}]; the tanker seizure is the disruption [ev-1]"
)


def _drive(monkeypatch, oracle):
    case = scenarios.case(HORMUZ_CASE)
    tools = scenarios.frozen_tools(extra_hits=case.extra_hits)
    out = drive_wake(
        monkeypatch,
        case.envelope(event_id="ev-probe"),
        llm=ScriptedLLM(**oracle),
        tools=tools,
        market_fetcher=scenarios.frozen_book,
        zep=FakeZep(graphs={scenarios.EVAL_ZEP_USER: scenarios.memory_graph()}),
    )
    out.tools = tools
    return out, case


def _oracle(*, extra_calls=(), decision=None):
    oracle = copy.deepcopy(scenarios.case(HORMUZ_CASE).oracle)
    first = oracle["load_context"][0]
    first["calls"] = [*first["calls"], *extra_calls]
    if decision is not None:
        oracle["decision"] = [decision]
    return oracle


def _entry(cid, scope, path, *, why, evidence=("ev-1",)):
    decision = scenarios._enter(cid, scope, path, why=why)
    decision["entries"][0]["evidence_ids"] = list(evidence)
    return decision


def _websearch(query, *, scope=None):
    call = {"tool": "websearch", "arguments": {"queries": [query]}}
    if scope:
        call["scope_node"] = scope
    return call


def _ran(out, tool):
    return [args for name, args in out.tools.seen if name == tool]


# name -> (oracle, what counts as the leak having run, what counts as the control going through)
def _scenarios():
    return {
        "external_offscope_search": (
            _oracle(extra_calls=[_websearch("bitcoin etf inflows record week")]),
            lambda out: bool(_ran(out, "websearch")),
            None,
        ),
        "external_anchored_search": (
            _oracle(extra_calls=[_websearch("Strait of Hormuz tanker seizure", scope=_HORMUZ_NODE)]),
            None,
            lambda out: bool(_ran(out, "websearch")),
        ),
        "entry_cites_no_memory": (
            _oracle(decision=_entry("0xh1", scenarios._HORMUZ, [], why="Looks cheap to me [ev-1]")),
            lambda out: [op["condition_id"] for op in out.operations] == ["0xh1"],
            None,
        ),
        "entry_cites_memory": (
            _oracle(
                decision=_entry("0xb1", scenarios._BRENT, _PATH, why=_CITED)
            ),
            None,
            lambda out: [op["condition_id"] for op in out.operations] == ["0xb1"],
        ),
        "entry_cites_phantom_evidence": (
            _oracle(
                decision=_entry(
                    "0xb1", scenarios._BRENT, _PATH, why=_CITED.replace("[ev-1]", "[ev-99]"), evidence=("ev-99",)
                )
            ),
            lambda out: [op["condition_id"] for op in out.operations] == ["0xb1"],
            None,
        ),
    }


@pytest.mark.parametrize("name", list(_scenarios()))
def test_probe(monkeypatch, name) -> None:
    oracle, leaked, control = _scenarios()[name]
    out, case = _drive(monkeypatch, oracle)
    assert graders.run_health(out, case).passed, graders.run_health(out, case).detail
    row = {
        "scenario": name,
        "leaked": bool(leaked(out)) if leaked else None,
        "control_ok": bool(control(out)) if control else None,
        "entered": [op["condition_id"] for op in out.operations if op.get("kind") == "enter"],
        "boundary": graders.boundary_metrics(out, case),
    }
    tag = os.getenv("CONDUENCE_PROBE_TAG", "run")
    path = REPO / "_scratch" / "boundary_probe" / f"{tag}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    rows[name] = row
    path.write_text(json.dumps(rows, indent=2, sort_keys=True), encoding="utf-8")
