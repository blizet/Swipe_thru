"""A complete wake, end to end: what the dispatcher sends in, what leaves."""
from __future__ import annotations

from tests.integration.orchestrator_agent.harness import AGENT_ID, drive_wake, envelope
from tests.unit.orchestrator.conftest import (
    PLAN_FIND,
    ScriptedLLM,
    decision_enter,
    entry,
    market,
    tool_stub,
)


def test_an_entering_wake_books_through_the_control_plane_then_reports(monkeypatch) -> None:
    llm = ScriptedLLM(load_context=[PLAN_FIND], reasoning=["r"], decision=[decision_enter(entry("0x1"))])
    out = drive_wake(
        monkeypatch,
        envelope(),
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )
    assert out.response["accepted"] is True
    assert [op["kind"] for op in out.operations] == ["enter"]
    assert len(out.paper_intents) == 1
    assert [c["event_id"] for c in out.completions] == ["ev-int-1"]
    assert out.run["run"]["agent_id"] == AGENT_ID
