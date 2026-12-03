"""Through the real worker: the run record and the booked operations agree.

Every entry the run record keeps is exactly one operation the control plane
was asked to book; every entry it does not keep names its veto. Driven through
``/wake`` with only the model, the tools and the control plane faked.
"""
from __future__ import annotations

import json

from tests.integration.orchestrator_agent.harness import drive_wake, envelope
from tests.unit.orchestrator.conftest import (
    PLAN_FIND,
    ScriptedLLM,
    decision_enter,
    entry,
    market,
    tool_stub,
)

MARKETS = {"find_markets": {"markets": [market("0x1"), market("0x2", price=0.4), market("0x3", price=0.2)]}}


def _wake(monkeypatch, *rows):
    llm = ScriptedLLM(load_context=[PLAN_FIND], reasoning=["r"], decision=[decision_enter(*rows)])
    return drive_wake(monkeypatch, envelope(), llm=llm, tools=tool_stub(json.loads(json.dumps(MARKETS))))


def test_kept_entries_and_booked_operations_match_one_to_one(monkeypatch) -> None:
    out = _wake(
        monkeypatch,
        entry("0xGHOST", stake=300.0),  # unknown market
        {**entry("0x2", stake=50.0, p=0.6, m=0.4), "max_entry_price": 0.35},  # ask 0.40 > limit
        entry("0x1", stake=60.0),
        entry("0x3", side="NO", p=0.9, m=0.8, stake=40.0),
    )
    entries = out.loop_audit["final"]["entries"]
    kept = sorted(e["condition_id"] for e in entries if not e.get("veto_reason"))
    vetoed = {e["condition_id"]: e["veto_reason"] for e in entries if e.get("veto_reason")}
    booked = sorted(op["condition_id"] for op in out.operations if op.get("kind") == "enter")

    assert booked == kept, "every kept entry is booked, and nothing else is"
    assert vetoed == {"0xGHOST": "unknown_market", "0x2": "above_max_entry_price"}
    assert all(reason for reason in vetoed.values())
