"""A held position whose operator belief is gone: review it, never add to it.

On a book wake each held position's memory path is re-checked against the
memory as it is now. When the path broke (the operator removed or changed the
belief the position was opened on) the agent must answer hold or exit for it,
and no adjustment may add to it — clear its exit levels or raise its conviction.
There is no automatic sell: both answers are legitimate; what is not allowed is
silence, or quietly adding risk.
"""
from __future__ import annotations

import pytest

from tests.unit.orchestrator.conftest import *  # noqa: F403
from tests.unit.orchestrator.conftest import _bulk_fetcher
from tests.unit.orchestrator.test_loop_capital import _causal_graph
from orchestrator.loop import checks
from orchestrator.loop.vetoes import HELD_EXIT_WITHOUT_EXIT_ROW, HELD_REVIEW_MISSING, VETO_ADJUST_ON_BROKEN_PATH

HORMUZ_UUID = "cccc0004-0000-4000-8000-000000000000"
_CHAIN = [f"bbbb000{n}-0000-4000-8000-000000000000" for n in (2, 3, 4)]  # tariffs -> deals -> lanes -> strait
HELD_ID = "sim-held-1"


def _held(*, broken: bool) -> dict:
    row = held_position(position_id=HELD_ID, condition_id="0x9")
    row["current_conviction"] = 0.5
    fact_uuids = ["ffffffff-0000-4000-8000-000000000000"] if broken else _CHAIN
    row["entry_conditions"] = [
        {
            "type": "memory_path",
            "scope_node": node_ids()["strait of hormuz"],
            "node_uuid": HORMUZ_UUID,
            "fact_uuids": fact_uuids,
        }
    ]
    row["memory_path"] = dict(row["entry_conditions"][0])
    row["memory_path"].pop("type")
    return row


def _book_wake(monkeypatch, decision: dict, *, broken: bool = True, mode: str = "on"):
    from orchestrator.runtime import book_signals

    monkeypatch.setenv(checks.env_name(checks.BROKEN_PATH_REVIEW), mode)
    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36))
    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[decision])
    return run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        config=memory_config(),
        zep=FakeZep(graphs={MEMORY_ZEP_USER: _causal_graph()}),
        open_positions=[_held(broken=broken)],
        wake_role="book",
    )


def _skip(**extra) -> dict:
    return {**DECISION_SKIP, **extra}


def _adjustment(**fields) -> dict:
    return {"position_id": HELD_ID, "rationale": "revising", **fields}


def test_a_broken_path_is_detected_and_asked_for_in_the_prompt(monkeypatch) -> None:
    state = _book_wake(monkeypatch, _skip())
    assert state.memory.held_scope[HELD_ID]["status"] == "path_broken"
    assert "held_reviews" in state.memory.held_scope_block


def test_an_intact_path_is_not_asked_about(monkeypatch) -> None:
    state = _book_wake(monkeypatch, _skip(), broken=False)
    assert state.memory.held_scope[HELD_ID]["status"] == "in_scope"
    assert state.memory.held_scope_block == ""
    assert not [r for r in state.audit.shadow_vetoes.values() if r["would_veto"] == HELD_REVIEW_MISSING]


def test_silence_on_a_broken_path_is_recorded_for_the_next_wake(monkeypatch) -> None:
    state = _book_wake(monkeypatch, _skip())
    missing = [r for r in state.audit.shadow_vetoes.values() if r["would_veto"] == HELD_REVIEW_MISSING]
    assert [r["market"] for r in missing] == [HELD_ID]


@pytest.mark.parametrize(
    "answer",
    [
        {"held_reviews": [{"position_id": HELD_ID, "decision": "hold", "reason": "thesis still holds on new evidence"}]},
        {"held_reviews": [{"position_id": HELD_ID, "decision": "exit", "reason": "belief removed"}]},
        {"exits": [exit_item(position_id=HELD_ID, condition_id="0x9")]},
    ],
    ids=["hold", "review-exit", "exit-row"],
)
def test_any_explicit_answer_clears_the_review(monkeypatch, answer) -> None:
    state = _book_wake(monkeypatch, _skip(**answer))
    assert not [r for r in state.audit.shadow_vetoes.values() if r["would_veto"] == HELD_REVIEW_MISSING]


def test_a_review_with_no_reason_or_a_bad_decision_is_not_an_answer(monkeypatch) -> None:
    state = _book_wake(
        monkeypatch,
        _skip(held_reviews=[{"position_id": HELD_ID, "decision": "maybe", "reason": "x"}, {"decision": "hold"}]),
    )
    assert state.decision.held_reviews == []
    assert [r for r in state.audit.shadow_vetoes.values() if r["would_veto"] == HELD_REVIEW_MISSING]


@pytest.mark.parametrize("revision", [{"exit_conditions": []}, {"confidence": 0.9}], ids=["clears-levels", "raises-conviction"])
def test_adding_risk_to_a_broken_position_is_vetoed_when_on(monkeypatch, revision) -> None:
    state = _book_wake(monkeypatch, _skip(adjustments=[_adjustment(**revision)]))
    assert [a.veto_reason for a in state.decision.adjustments] == [VETO_ADJUST_ON_BROKEN_PATH]


def test_the_same_revision_is_only_recorded_in_shadow(monkeypatch) -> None:
    state = _book_wake(monkeypatch, _skip(adjustments=[_adjustment(exit_conditions=[])]), mode="shadow")
    assert [a.veto_reason for a in state.decision.adjustments] == [""]
    assert any(r["would_veto"] == VETO_ADJUST_ON_BROKEN_PATH for r in state.audit.shadow_vetoes.values())


def test_lowering_conviction_on_a_broken_position_is_allowed(monkeypatch) -> None:
    state = _book_wake(monkeypatch, _skip(adjustments=[_adjustment(confidence=0.2)]))
    assert [a.veto_reason for a in state.decision.adjustments] == [""]


def test_an_intact_position_may_be_revised_freely(monkeypatch) -> None:
    state = _book_wake(monkeypatch, _skip(adjustments=[_adjustment(exit_conditions=[])]), broken=False)
    assert [a.veto_reason for a in state.decision.adjustments] == [""]


# ---------------------------------------------------------------------------
# What the audit rows say, and about what
# ---------------------------------------------------------------------------


def _rows(state, reason: str) -> list[dict]:
    return [r for r in state.audit.shadow_vetoes.values() if r["would_veto"] == reason]


def test_a_shadow_row_about_an_adjustment_names_the_position_not_an_empty_market(monkeypatch) -> None:
    """An adjustment has no market_ref; its row used to be keyed by '' and every
    broken-path adjustment in a wake overwrote the last."""
    state = _book_wake(monkeypatch, _skip(adjustments=[_adjustment(exit_conditions=[])]), mode="shadow")
    [row] = _rows(state, VETO_ADJUST_ON_BROKEN_PATH)
    assert row["market"] == HELD_ID and row["check"] == checks.BROKEN_PATH_REVIEW


def test_a_missing_review_and_a_would_be_veto_on_one_position_are_both_kept(monkeypatch) -> None:
    """Two different things said about one position share a check and a ref;
    neither may overwrite the other."""
    state = _book_wake(monkeypatch, _skip(adjustments=[_adjustment(exit_conditions=[])]), mode="shadow")
    assert len(_rows(state, HELD_REVIEW_MISSING)) == 1
    assert len(_rows(state, VETO_ADJUST_ON_BROKEN_PATH)) == 1


def test_the_review_audit_writes_nothing_when_the_check_is_off(monkeypatch) -> None:
    state = _book_wake(monkeypatch, _skip(), mode="off")
    assert state.audit.shadow_vetoes == {}


def test_a_review_that_says_exit_without_an_exits_row_closes_nothing_and_says_so(monkeypatch) -> None:
    """The prompt says an exit is also an exits row. A review alone moves no
    money, so it is not an answer; there is no automatic sell to fill the gap."""
    state = _book_wake(
        monkeypatch,
        _skip(held_reviews=[{"position_id": HELD_ID, "decision": "exit", "reason": "belief removed"}]),
    )
    assert state.decision.exits == []
    assert len(_rows(state, HELD_EXIT_WITHOUT_EXIT_ROW)) == 1
    assert _rows(state, HELD_REVIEW_MISSING) == []


def test_a_review_exit_with_its_exits_row_is_a_complete_answer(monkeypatch) -> None:
    state = _book_wake(
        monkeypatch,
        _skip(
            held_reviews=[{"position_id": HELD_ID, "decision": "exit", "reason": "belief removed"}],
            exits=[exit_item(position_id=HELD_ID, condition_id="0x9")],
        ),
    )
    assert _rows(state, HELD_EXIT_WITHOUT_EXIT_ROW) == [] and _rows(state, HELD_REVIEW_MISSING) == []
