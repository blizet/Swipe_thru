"""Decision arithmetic and fields required to size or review an order."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agents.scoring import policy_from_user_input
from contracts.agent.scoring_policy import ScoringPolicy, calibration_sigma
from orchestrator.loop import prompts
from orchestrator.loop.decision import clamp_stake
from orchestrator.loop.state import MarketEntry, PositionExit


def test_the_iceland_trade_lands_in_the_hold_band() -> None:
    """A revised held-side estimate within the band must not be treated as a close."""
    entry_conf = 0.94
    sigma = calibration_sigma(entry_conf)
    mark_held_side = 1.0 - 0.6033

    edge_at_entry = 0.48 - mark_held_side
    edge_revised = 0.44 - mark_held_side

    assert edge_at_entry > sigma
    assert edge_revised > -sigma
    assert edge_revised > sigma


def test_a_genuine_inversion_still_closes() -> None:
    sigma = calibration_sigma(0.94)
    mark_held_side = 1.0 - 0.6033
    assert 0.30 - mark_held_side < -sigma


def test_an_exit_carries_its_revised_probability() -> None:
    item = PositionExit.parse(
        {
            "position_id": "sim-1",
            "reason": "thesis_invalidated",
            "rationale": "polling came in",
            "estimated_probability": 0.44,
            "confidence": 0.6,
        }
    )
    assert item is not None
    assert item.estimated_probability == 0.44
    assert item.to_dict()["estimated_probability"] == 0.44


def test_an_exit_without_a_revised_probability_still_parses() -> None:
    item = PositionExit.parse({"position_id": "sim-1", "reason": "priced_in"})
    assert item is not None
    assert item.estimated_probability is None


def test_an_entry_carries_its_stated_limit_price() -> None:
    entry = MarketEntry.parse(
        {
            "condition_id": "0xabc",
            "side": "YES",
            "estimated_probability": 0.37,
            "confidence": 0.9,
            "max_entry_price": 0.258,
        }
    )
    assert entry is not None
    assert entry.max_entry_price == 0.258
    assert entry.to_dict()["max_entry_price"] == 0.258


def test_the_entry_schema_requires_the_numbers_sizing_depends_on() -> None:
    schema = prompts._decision_schema(force_commit=False, wake_role="unified")
    required = schema["properties"]["entries"]["items"]["required"]
    assert "estimated_probability" in required
    assert "confidence" in required
    confidence = schema["properties"]["entries"]["items"]["properties"]["confidence"]
    assert confidence.get("description")


def test_the_exit_schema_asks_for_the_revised_probability() -> None:
    schema = prompts._decision_schema(force_commit=False, wake_role="unified")
    item = schema["properties"]["exits"]["items"]
    assert "estimated_probability" in item["properties"]
    assert "estimated_probability" in item["required"]


class _Policy:
    kelly_fraction = 0.25
    max_stake_fraction = 0.25


class _Config:
    scoring_policy = _Policy()


@pytest.mark.parametrize(
    "estimated, market",
    [(None, 0.4), (0.6, None), (None, None)],
)
def test_an_entry_with_no_usable_probability_sizes_to_zero(estimated, market) -> None:
    entry = MarketEntry(
        condition_id="0xabc",
        side="YES",
        estimated_probability=estimated,
        market_probability=market,
        confidence=0.9,
    )
    clamp_stake(entry, _Config(), equity_usd=10_000.0, available_usd=10_000.0)

    assert entry.stake_usd == 0.0
    assert entry.stake_clamp_reason == "kelly"


def test_a_proposed_stake_is_also_clamped_away_when_unsized() -> None:
    entry = MarketEntry(
        condition_id="0xabc",
        side="YES",
        estimated_probability=None,
        market_probability=None,
        confidence=0.9,
        stake_usd=2_500.0,
    )
    clamp_stake(entry, _Config(), equity_usd=10_000.0, available_usd=10_000.0)
    assert entry.stake_usd == 0.0
    assert entry.stake_clamped_from == 2_500.0


def test_an_exit_records_its_estimate_and_the_mark_in_the_same_convention() -> None:
    item = PositionExit(
        position_id="sim-1",
        condition_id="0xabc",
        reason="thesis_invalidated",
        side="no",
        estimated_probability=0.44,
        exit_price=0.6033,
    )
    held_side_mark = 1.0 - item.exit_price
    assert item.estimated_probability - held_side_mark == pytest.approx(0.0433, abs=1e-4)


def test_a_normally_sized_entry_is_unaffected() -> None:
    entry = MarketEntry(
        condition_id="0xabc",
        side="YES",
        estimated_probability=0.60,
        market_probability=0.40,
        confidence=0.9,
    )
    clamp_stake(entry, _Config(), equity_usd=10_000.0, available_usd=10_000.0)
    assert entry.stake_usd > 0.0


# ---------------------------------------------------------------------------
# clamp_stake must be idempotent, and a configured zero must mean zero.
#
# ``size_entries`` runs twice on the sandbox path: once in ``decide``, again
# under the commit lock against a refreshed bankroll. Clamping from
# ``stake_usd`` made the second call read the first call's OUTPUT as the
# model's proposal, so the resize could only ratchet down.
# ---------------------------------------------------------------------------


class _SizingPolicy:
    def __init__(self, kelly_fraction=0.25, max_stake_fraction=0.25):
        self.kelly_fraction = kelly_fraction
        self.max_stake_fraction = max_stake_fraction


class _SizingConfig:
    def __init__(self, policy):
        self.scoring_policy = policy


def _sizeable_entry(stake: float) -> MarketEntry:
    entry = MarketEntry.parse(
        {
            "condition_id": "0x1",
            "side": "YES",
            "estimated_probability": 0.60,
            "market_probability": 0.30,
            "confidence": 0.9,
            "stake_usd": stake,
        }
    )
    assert entry is not None
    return entry


def test_clamp_stake_re_reads_the_models_proposal_not_its_own_output() -> None:
    """A second sizing pass against a bigger bankroll must be able to size UP.

    The wrong behaviour: pass one clamps $500 to $5 on a stale bankroll, pass
    two sees $5 as the proposal, $5 <= ceiling, and leaves it there forever.
    """
    config = _SizingConfig(_SizingPolicy())
    entry = _sizeable_entry(500.0)

    clamp_stake(entry, config, equity_usd=1000.0, available_usd=5.0)
    assert entry.stake_usd == 5.0
    assert entry.stake_clamp_reason == "capital"
    assert entry.proposed_stake_usd == 500.0

    clamp_stake(entry, config, equity_usd=1000.0, available_usd=1000.0)
    assert entry.stake_usd > 5.0
    assert entry.stake_clamped_from == 500.0


def test_clamp_stake_is_stable_when_nothing_changed() -> None:
    config = _SizingConfig(_SizingPolicy())
    entry = _sizeable_entry(20.0)
    clamp_stake(entry, config, equity_usd=1000.0, available_usd=1000.0)
    first = entry.stake_usd
    clamp_stake(entry, config, equity_usd=1000.0, available_usd=1000.0)
    assert entry.stake_usd == first


def test_a_configured_zero_max_stake_fraction_means_zero() -> None:
    """``or MAX_FRACTION`` turned "do not trade" into the default cap."""
    entry = _sizeable_entry(500.0)
    clamp_stake(
        entry,
        _SizingConfig(_SizingPolicy(max_stake_fraction=0.0)),
        equity_usd=10_000.0,
        available_usd=10_000.0,
    )
    assert entry.stake_usd == 0.0


def test_a_configured_zero_kelly_fraction_means_zero() -> None:
    entry = _sizeable_entry(500.0)
    clamp_stake(
        entry,
        _SizingConfig(_SizingPolicy(kelly_fraction=0.0)),
        equity_usd=10_000.0,
        available_usd=10_000.0,
    )
    assert entry.stake_usd == 0.0


def test_an_absent_policy_still_gets_the_default_ceiling() -> None:
    """Absent is not zero: a policy-less agent keeps the module defaults."""
    entry = _sizeable_entry(500.0)
    clamp_stake(entry, _SizingConfig(None), equity_usd=10_000.0, available_usd=10_000.0)
    assert entry.stake_usd > 0.0


def test_a_reasoning_ledger_row_carries_a_stable_id() -> None:
    """Evidence is addressable as ev-N; reasoning had only its question text.

    Without a handle a 600-char conclusion could never be expanded back to the
    argument that produced it, so the ledger's compaction was one-way.
    """
    from orchestrator.loop.state import WorkingState

    raw = {
        "reasoning_ledger": [
            {"question": "Will the Fed cut?", "conclusion": "No.", "evidence_ids": ["ev-1"]},
            {"question": "Is the BLS out?", "conclusion": "Yes.", "evidence_ids": ["ev-2"]},
        ]
    }
    ledger = WorkingState.parse(raw).reasoning_ledger
    assert [row["id"] for row in ledger] == ["rs-1", "rs-2"]

    # Stable across a round trip, so a later pass can still cite rs-1.
    again = WorkingState.parse(WorkingState.parse(raw).to_dict())
    assert [row["id"] for row in again.reasoning_ledger] == ["rs-1", "rs-2"]

    # And the id is rendered, or the model cannot name it.
    assert "[rs-1]" in WorkingState.parse(raw).render()


def test_revising_a_conclusion_keeps_its_id() -> None:
    """The id must follow the question, not the position of the newest write."""
    from orchestrator.loop.state import WorkingState

    first = WorkingState.parse(
        {
            "reasoning_ledger": [
                {"question": "Will the Fed cut?", "conclusion": "No.", "evidence_ids": []},
            ]
        }
    )
    revised = WorkingState.parse(
        {
            "reasoning_ledger": [
                {
                    "id": first.reasoning_ledger[0]["id"],
                    "question": "Will the Fed cut?",
                    "conclusion": "Now yes.",
                    "evidence_ids": ["ev-9"],
                },
            ]
        }
    )
    assert revised.reasoning_ledger[0]["id"] == "rs-1"
    assert revised.reasoning_ledger[0]["conclusion"] == "Now yes."


def test_a_result_that_fits_the_evidence_cap_is_stored_byte_for_byte() -> None:
    """At exactly the cap nothing is dropped and no marker is appended.

    The boundary matters: an off-by-one here would append a truncation notice
    to results that fit, and the model reads that notice as missing evidence.
    """
    from orchestrator.loop.state import EVIDENCE_ITEM_CHAR_CAP, capped_result_text

    text, dropped = capped_result_text("x" * EVIDENCE_ITEM_CHAR_CAP)

    assert dropped == 0
    assert len(text) == 200_000
    assert text == "x" * 200_000


def test_a_result_over_the_evidence_cap_keeps_the_cap_and_records_the_overflow() -> None:
    """Past the cap the kept prefix is exactly the cap and the drop is counted.

    A stored result is held for the whole wake and copied into the run payload
    via ``tool_trail``, so an uncapped one is unbounded in memory and in the
    ledger at once.
    """
    from orchestrator.loop.state import EVIDENCE_ITEM_CHAR_CAP, capped_result_text

    text, dropped = capped_result_text("y" * (EVIDENCE_ITEM_CHAR_CAP + 5_000))

    assert dropped == 5_000
    assert text[:200_000] == "y" * 200_000
    assert "5,000 characters dropped" in text


def test_the_evidence_cap_sits_above_the_window_budget() -> None:
    """The cap must never bite before the window does, or it stops being a
    memory bound and becomes silent evidence loss."""
    from orchestrator.loop.context import WINDOW_CHAR_BUDGET
    from orchestrator.loop.state import EVIDENCE_ITEM_CHAR_CAP

    assert EVIDENCE_ITEM_CHAR_CAP == 200_000
    assert WINDOW_CHAR_BUDGET == 190_000
    assert EVIDENCE_ITEM_CHAR_CAP > WINDOW_CHAR_BUDGET


def test_the_budget_stops_the_wake_while_the_commit_call_is_still_affordable() -> None:
    """``exhausted`` goes true with the reserve intact, not at the hard ceiling.

    A budget that only fires once every call is gone leaves nothing to pay for
    the forced-commit Decision and its repair retry, so the wake ends without
    an outcome. The reserve is what makes "I ran out" a decision instead of a
    lost run.
    """
    from orchestrator.loop.state import WakeBudget

    budget = WakeBudget(max_llm_calls=10, reserved_llm_calls=2, started_monotonic_s=0.0)
    budget.deadline_s = 10**9

    budget.spent_llm_calls = 7
    assert budget.exhausted() == ""
    assert budget.llm_calls_left() == 1

    budget.spent_llm_calls = 8
    assert budget.exhausted() == "llm_call_budget"
    assert budget.llm_calls_left() == 0
    assert budget.hard_llm_calls_left() == 2


def test_each_budget_ceiling_names_itself() -> None:
    """The cause is a string because force_commit already conflates its drivers
    and tells the model the wrong one."""
    from orchestrator.loop.state import WakeBudget

    tools = WakeBudget(max_tool_calls=5, started_monotonic_s=0.0, deadline_s=10**9)
    tools.spent_tool_calls = 5
    assert tools.exhausted() == "tool_call_budget"

    clock = WakeBudget(deadline_s=1, started_monotonic_s=-10.0)
    assert clock.exhausted() == "wake_deadline"


def test_a_repeated_stage_visit_accumulates_instead_of_overwriting() -> None:
    """Two entries into one stage in one pass must sum, and keep first/last.

    Keeping only the final visit under-reports the wake, and a lane is billed
    per second held — the accounting has to survive a loop.
    """
    from orchestrator.loop.state import PassRecord

    record = PassRecord(round_no=2)
    record.record_visit("reasoning", started_at="t1", completed_at="t2", duration_ms=10.0)
    record.record_visit("reasoning", started_at="t3", completed_at="t4", duration_ms=5.5)

    assert record.stage_durations_ms["reasoning"] == 15.5
    assert record.stage_started_at["reasoning"] == "t1"
    assert record.stage_completed_at["reasoning"] == "t4"
    assert [v["visit"] for v in record.reasoning_visits] == [1, 2]


def test_more_than_three_entries_is_truncated_not_trusted() -> None:
    """``decision_response_format`` emits a NON-strict json_schema, so maxItems
    is a hint to the provider. The parser is the layer that holds."""
    from orchestrator.loop.decision import _parse
    from orchestrator.loop.prompts import MAX_ENTRIES_PER_WAKE

    raw = {
        "act": "enter",
        "entries": [
            {"condition_id": f"0x{i}", "side": "YES", "stake_usd": 10.0}
            for i in range(1, 6)
        ],
    }

    decision = _parse(raw, force_commit=False)

    assert MAX_ENTRIES_PER_WAKE == 3
    assert len(decision.entries) == 3
    assert [e.condition_id for e in decision.entries] == ["0x1", "0x2", "0x3"], (
        "the model's own ordering is kept — it was told to put its best first"
    )
    assert len(decision.entries_dropped) == 2


def test_a_stale_price_drops_the_entry_rather_than_repricing_the_thesis() -> None:
    """The price the agent reasoned against is not the price it would pay, and
    on the paper path that number is persisted verbatim as entry_price."""
    from orchestrator.loop.state import Decision, MarketEntry, WakeState
    from orchestrator.loop.vetoes import VETO_STALE_PRICE, apply_factual_vetoes

    def _wake(now_yes: float) -> WakeState:
        state = WakeState(config=SimpleNamespace(agent_id="a", scoring_policy=None))
        state.markets.rows = {
            "0x1": {
                "conditionId": "0x1",
                "outcomePrices": [now_yes, 1 - now_yes],
                "yes_ask": now_yes,
                "min_order_size": 5,
                "fee_rate": 0,
                "fee_exponent": 1,
            }
        }
        state.trails.id_registry["condition_id"].add("0x1")
        state.markets.first_seen_price["0x1"] = 0.30
        state.book.bankroll = SimpleNamespace(equity_usd=1000.0, available_usd=1000.0)
        state.decision = Decision(
            act="enter",
            entries=[
                MarketEntry(
                    condition_id="0x1",
                    side="YES",
                    estimated_probability=0.55,
                    market_probability=now_yes,
                    confidence=0.7,
                    stake_usd=100.0,
                    proposed_stake_usd=100.0,
                    exit_conditions=[
                        {"type": "take_profit", "threshold": 0.5},
                        {"type": "stop_loss", "threshold": 0.2},
                    ],
                )
            ],
        )
        return state

    # 300 bps is the default threshold: 0.3299 is inside it, 0.3301 is not.
    inside = _wake(0.3299)
    apply_factual_vetoes(inside)
    assert inside.decision.entries[0].veto_reason != VETO_STALE_PRICE

    outside = _wake(0.3301)
    apply_factual_vetoes(outside)
    assert outside.decision.entries[0].veto_reason == VETO_STALE_PRICE


def test_edge_is_measured_against_the_ask_not_the_mid() -> None:
    """An entry is priced at its side's ask, and a side with no ask is refused.

    The wrong behaviour, from a live book: bid 0.05 / ask 0.53 has a
    mid of 0.29. Measured at the mid, fair 0.40 showed +0.11 of YES edge and
    Kelly staked $311.62; the order fills at 0.53, where the edge is -0.13. The
    one-sided book (no YES bid, so nothing offered on NO) was priced at
    1 - 0.29 and booked at that mid, a price nobody would fill.
    """
    from contracts.markets import primary_price
    from orchestrator.agent.bankroll import Bankroll
    from orchestrator.loop.decision import _fill_metrics, size_entries
    from orchestrator.loop.state import Decision, WakeState
    from orchestrator.loop.vetoes import apply_factual_vetoes

    levels = [
        {"type": "take_profit", "threshold": 0.98},
        {"type": "stop_loss", "threshold": 0.02},
    ]
    terms = {"min_order_size": 5, "fee_rate": 0, "fee_exponent": 1}
    wide = {"conditionId": "0x1", "outcomePrices": [0.29, 0.71], "yes_ask": 0.53, "no_ask": 0.95, **terms}
    one_sided = {"conditionId": "0x2", "outcomePrices": [0.29, 0.71], "yes_ask": 0.53, **terms}
    assert primary_price(wide) == 0.29

    state = WakeState(config=SimpleNamespace(agent_id="a", scoring_policy=None))
    state.markets.rows = {"0x1": wide, "0x2": one_sided}
    state.trails.id_registry["condition_id"].update({"0x1", "0x2"})
    state.book.bankroll = SimpleNamespace(equity_usd=10_000.0, available_usd=10_000.0)
    entries = [
        MarketEntry(condition_id=cid, side=side, estimated_probability=p, confidence=0.9,
                    exit_conditions=levels)
        for cid, side, p in (("0x1", "YES", 0.40), ("0x1", "NO", 0.80), ("0x2", "NO", 0.80))
    ]
    state.decision = Decision(act="enter", entries=entries)
    for entry in entries:
        _fill_metrics(entry, state)
    size_entries(entries, _Config(), bankroll=Bankroll(starting_capital_usd=10_000.0))
    apply_factual_vetoes(state)

    yes_wide, no_wide, no_one_sided = entries
    assert yes_wide.edge == pytest.approx(-0.13, abs=1e-9)
    assert no_wide.edge == pytest.approx(-0.15, abs=1e-9)
    assert [(e.market_probability, e.stake_usd, e.veto_reason) for e in entries] == [
        (0.53, 0.0, "no_sizeable_edge"),
        (0.95, 0.0, "no_sizeable_edge"),
        (None, 0.0, "no_offer"),
    ]


_TRADER_POLICY = {
    "mode": "gap_over_price",
    "min_score": 0.07,
    "min_confidence": 0.6,
    "min_conviction": 0.04,
    "kelly_fraction": 0.4,
    "max_stake_fraction": 0.12,
    "starting_capital_usd": 2_500,
}


def test_a_request_missing_a_trader_value_is_refused_not_defaulted() -> None:
    """Create/edit never substitutes a backend default for a knob the trader sets."""
    for key in _TRADER_POLICY:
        partial = {k: v for k, v in _TRADER_POLICY.items() if k != key}
        policy, error = policy_from_user_input(partial)
        assert policy is None and error == f"scoring_policy is missing {key}."
    policy, error = policy_from_user_input({**_TRADER_POLICY, "kelly_fraction": "abc"})
    assert policy is None and error == "kelly_fraction must be a number."
    assert policy_from_user_input(None) == (None, "scoring_policy is required.")


def test_a_complete_request_keeps_every_trader_value_exactly() -> None:
    policy, error = policy_from_user_input(_TRADER_POLICY)
    assert error is None and policy is not None
    assert (
        policy.mode,
        policy.min_score,
        policy.min_confidence,
        policy.min_conviction,
        policy.kelly_fraction,
        policy.max_stake_fraction,
        policy.starting_capital_usd,
    ) == ("gap_over_price", 0.07, 0.6, 0.04, 0.4, 0.12, 2500.0)
