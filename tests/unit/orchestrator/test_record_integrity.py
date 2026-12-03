"""The record equals the effect.

What a wake says it did must be what it did: every kept entry becomes exactly
one booked operation, and every entry that does not is vetoed with a named
reason. Three ways this used to break:

- an entry sized and then vetoed kept its draw on the shared pot, so the
  entries after it were under-funded and blamed on "capital";
- a paper entry whose ask was above its own limit was dropped inside the
  intent builder with no reason — the run said it entered, nothing opened;
- a live entry without a price limit was kept, then rejected by the control
  plane together with every other operation in its intent.
"""
from __future__ import annotations

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tests.unit.orchestrator.conftest import *  # noqa: F403
from tests.unit.orchestrator.conftest import _enter_with
from orchestrator.agent.bankroll import Bankroll
from orchestrator.loop.record import _decision_records
from orchestrator.loop.vetoes import (
    VETO_ABOVE_MAX_ENTRY_PRICE,
    VETO_MISSING_MAX_ENTRY_PRICE,
    VETO_UNKNOWN_MARKET,
)
from orchestrator.trading.intent_builder import build_execution_intent

def _tools():
    return tool_stub(
        {"find_markets": {"markets": [market("0x1"), market("0x2", price=0.4), market("0x3", price=0.2)]}}
    )


def _generous_config(**overrides):
    config = make_config(**overrides)
    config.scoring_policy.kelly_fraction = 1.0
    config.scoring_policy.max_stake_fraction = 1.0
    # The pot, not the book-wide ceiling, is what these tests exercise.
    config.scoring_policy.max_total_exposure_fraction = 1.0
    return config


def _intent_ops(state, kind="enter"):
    intent = build_execution_intent(state, decisions=_decision_records(state)) or {}
    return [op for op in intent.get("operations") or [] if op.get("kind") == kind]


def test_a_vetoed_entry_returns_its_draw_to_the_pot(monkeypatch) -> None:
    """Free cash covers one good entry. A ghost market listed first used to
    take it all, and the real entry was refused as 'insufficient capital'."""
    bankroll = Bankroll(starting_capital_usd=1_000.0, committed_usd=700.0)
    good = entry("0x1", stake=250.0)
    solo = _enter_with(monkeypatch, [good], tools=_tools(), config=_generous_config(), bankroll=bankroll)
    both = _enter_with(
        monkeypatch,
        [entry("0xGHOST", stake=300.0), good],
        tools=_tools(),
        config=_generous_config(),
        bankroll=bankroll,
    )
    [ghost, real] = both.decision.entries
    assert ghost.veto_reason == VETO_UNKNOWN_MARKET
    assert real.veto_reason == ""
    assert real.stake_usd == solo.decision.entries[0].stake_usd > 0
    assert real.stake_clamp_reason != "capital" or solo.decision.entries[0].stake_clamp_reason == "capital"


def test_an_ask_above_the_entry_limit_is_vetoed_by_name_and_books_nothing(monkeypatch) -> None:
    row = {**entry("0x1", stake=100.0), "max_entry_price": 0.25}  # YES ask is 0.30
    state = _enter_with(monkeypatch, [row], tools=_tools())
    [only] = state.decision.entries
    assert only.veto_reason == VETO_ABOVE_MAX_ENTRY_PRICE
    assert _intent_ops(state) == []
    assert state.final_action != "enter_position"


def test_an_ask_at_or_under_the_limit_is_kept_and_booked(monkeypatch) -> None:
    row = {**entry("0x1", stake=100.0), "max_entry_price": 0.30}
    state = _enter_with(monkeypatch, [row], tools=_tools())
    assert state.decision.entries[0].veto_reason == ""
    assert len(_intent_ops(state)) == 1


def test_a_live_entry_without_a_limit_is_vetoed_before_it_reaches_the_control_plane(monkeypatch) -> None:
    state = _enter_with(
        monkeypatch, [entry("0x1", stake=100.0)], tools=_tools(), config=make_config(trading_mode="live")
    )
    assert state.decision.entries[0].veto_reason == VETO_MISSING_MAX_ENTRY_PRICE


def test_a_paper_entry_without_a_limit_is_still_allowed(monkeypatch) -> None:
    state = _enter_with(monkeypatch, [entry("0x1", stake=100.0)], tools=_tools())
    assert state.decision.entries[0].veto_reason == ""


_row = st.fixed_dictionaries(
    {
        "market": st.sampled_from(["0x1", "0x2", "0x3", "0xGHOST", "0xNOPE"]),
        "stake": st.floats(min_value=1.0, max_value=900.0),
        "p": st.floats(min_value=0.05, max_value=0.95),
        "limit": st.one_of(st.none(), st.floats(min_value=0.05, max_value=0.95)),
    }
)


@settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(rows=st.lists(_row, min_size=1, max_size=5), committed=st.floats(min_value=0.0, max_value=990.0))
def test_kept_stakes_fit_free_cash_and_each_kept_entry_is_booked_exactly_once(monkeypatch, rows, committed) -> None:
    bankroll = Bankroll(starting_capital_usd=1_000.0, committed_usd=committed)
    entries = []
    for row in rows:
        made = entry(row["market"], stake=round(row["stake"], 2), p=round(row["p"], 3))
        if row["limit"] is not None:
            made["max_entry_price"] = round(row["limit"], 3)
        entries.append(made)
    state = _enter_with(monkeypatch, entries, tools=_tools(), config=_generous_config(), bankroll=bankroll)

    kept = state.decision.kept_entries
    assert sum(float(e.stake_usd or 0) for e in kept) <= bankroll.available_usd + 0.01
    for e in state.decision.vetoed_entries:
        assert e.veto_reason, "every refused entry names why"
    if state.decision.act == "enter":
        ops = _intent_ops(state)
        assert sorted(op["condition_id"] for op in ops) == sorted(e.condition_id for e in kept)
