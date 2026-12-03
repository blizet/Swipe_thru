"""Paper execution cost, and the two live paths it must never touch.

Paper was frictionless: a position bought and sold back at the same price
booked exactly $0.00. Six of eight production closes did precisely that, so the
most expensive thing the agent did was free to it and invisible in every metric.

The risk on the other side is double-charging. ``close_position`` has four call
sites and two are live, where the exit price is a real fill that already
contains real slippage and fees.
"""
from __future__ import annotations

import pytest

from contracts.agent.scoring_policy import (
    DEFAULT_ROUND_TRIP_COST_BPS,
    ScoringPolicy,
)
from agents.settlement import entry_leg_cost_bps
from contracts.runtime.position import SimulatedPosition
from trading.simulation import close_position

from orchestrator.loop.state import MemoryContext

from orchestrator.loop.state import BookContext

from orchestrator.loop.state import MarketRegistry


# The venue's own order terms, as the Polymarket quote enrichment stamps them on a row.
TERMS = {"min_order_size": 5, "fee_rate": 0, "fee_exponent": 1}


def _position(*, stake: float = 96.5, entry: float = 0.6033, side: str = "no"):
    return SimulatedPosition(
        user_id="u",
        agent_id="a",
        condition_id="0x1",
        side=side,
        status="open",
        entry_price=entry,
        stake_usd=stake,
    )


# --------------------------------------------------------------------------
# the charge
# --------------------------------------------------------------------------


def test_a_flat_round_trip_is_a_loss_not_a_wash() -> None:
    """The Iceland close: sold back at bit-identical entry price."""
    position = _position()
    close_position(
        position,
        exit_price=0.6033,
        exit_reason="thesis_invalidated",
        exit_criteria_met=[],
        cost_bps=100,
    )
    assert position.realized_pnl_usd == pytest.approx(-0.965)
    assert position.realized_pnl_pct == pytest.approx(-1.0)


def test_zero_cost_reproduces_the_old_frictionless_behaviour() -> None:
    position = _position()
    close_position(
        position, exit_price=0.6033, exit_reason="priced_in", exit_criteria_met=[], cost_bps=0
    )
    assert position.realized_pnl_usd == 0.0


def test_the_charge_defaults_off_so_a_caller_must_opt_in() -> None:
    """Two of four call sites are live; the default is what keeps them safe."""
    position = _position()
    close_position(
        position, exit_price=0.6033, exit_reason="live_exit", exit_criteria_met=[]
    )
    assert position.realized_pnl_usd == 0.0


def test_the_charge_is_proportional_to_notional_not_to_price() -> None:
    """A flat probability-point cost would tax long shots off the board.

    0.0075 of price is 19% of a 3.9c contract and 1% of a 75c one. A basis-point
    charge on the stake costs both the same fraction of what was risked.
    """
    longshot = _position(stake=100.0, entry=0.039, side="yes")
    favourite = _position(stake=100.0, entry=0.75, side="yes")
    close_position(
        longshot, exit_price=0.039, exit_reason="priced_in", exit_criteria_met=[], cost_bps=100
    )
    close_position(
        favourite, exit_price=0.75, exit_reason="priced_in", exit_criteria_met=[], cost_bps=100
    )
    assert longshot.realized_pnl_usd == favourite.realized_pnl_usd == pytest.approx(-1.0)


def test_a_real_gain_survives_the_charge() -> None:
    """The cost must not swamp a position that actually moved."""
    position = _position(stake=522.0, entry=0.5309, side="no")
    close_position(
        position,
        exit_price=0.5200,
        exit_reason="thesis_invalidated",
        exit_criteria_met=[],
        cost_bps=100,
    )
    # +12.14 gross on the move, less 5.22 of cost.
    assert position.realized_pnl_usd == pytest.approx(6.91, abs=0.01)
    assert position.realized_pnl_usd > 0


# --------------------------------------------------------------------------
# resolution pays one leg
# --------------------------------------------------------------------------


def test_resolution_pays_half_a_round_trip() -> None:
    """Bought once, settled — never sold.

    Charging a full round trip would make holding to resolution more expensive
    than closing early, which inverts the incentive the cost model exists for.
    """
    assert entry_leg_cost_bps(ScoringPolicy()) == DEFAULT_ROUND_TRIP_COST_BPS // 2


def test_the_entry_leg_falls_back_rather_than_going_free() -> None:
    """A policy-less agent must not silently trade cheaper than a configured one."""
    assert entry_leg_cost_bps(None) == DEFAULT_ROUND_TRIP_COST_BPS // 2
    assert entry_leg_cost_bps(ScoringPolicy(round_trip_cost_bps=0)) == 0


def test_a_paper_resolution_is_charged_one_leg_and_an_agent_exit_two() -> None:
    """The control plane picks the charge from the exit reason, not the caller."""
    from agents.settlement import exit_cost_bps

    assert exit_cost_bps(ScoringPolicy(), "market_closed") == 50
    assert exit_cost_bps(ScoringPolicy(), "thesis_invalidated") == 100
    assert exit_cost_bps(None, "agent_exit") == 100


def test_a_resolved_winner_still_books_a_gain() -> None:
    position = _position(stake=100.0, entry=0.40, side="yes")
    close_position(
        position,
        exit_price=1.0,
        exit_reason="market_closed",
        exit_criteria_met=[],
        cost_bps=50,
    )
    # 250 shares settling at $1 = $250, less the $100 stake, less $0.50 entry cost.
    assert position.realized_pnl_usd == pytest.approx(149.5)


# --------------------------------------------------------------------------
# the policy knob, four-site
# --------------------------------------------------------------------------


def test_the_policy_round_trips_through_to_dict_and_from_dict() -> None:
    policy = ScoringPolicy(round_trip_cost_bps=250)
    assert policy.to_dict()["round_trip_cost_bps"] == 250
    assert ScoringPolicy.from_dict(policy.to_dict()).round_trip_cost_bps == 250


def test_an_older_stored_policy_gets_the_default() -> None:
    """Existing agents were persisted before this field existed."""
    restored = ScoringPolicy.from_dict({"kelly_fraction": 0.25})
    assert restored.round_trip_cost_bps == DEFAULT_ROUND_TRIP_COST_BPS


def test_the_policy_validates_the_range() -> None:
    """Zero and above is valid with no upper cap; only a negative cost is refused."""
    assert ScoringPolicy(round_trip_cost_bps=0).validate() is None
    assert ScoringPolicy(round_trip_cost_bps=5_000).validate() is None
    assert ScoringPolicy(round_trip_cost_bps=-1).validate() is not None


def test_starting_capital_accepts_any_finite_amount_above_zero() -> None:
    """$1 and $50M are both valid — no floor, no cap; zero, negative, NaN, inf are not."""
    assert ScoringPolicy(starting_capital_usd=1).validate() is None
    assert ScoringPolicy(starting_capital_usd=50_000_000).validate() is None
    assert ScoringPolicy(starting_capital_usd=0).validate() is not None
    assert ScoringPolicy(starting_capital_usd=-1).validate() is not None
    assert ScoringPolicy(starting_capital_usd=float("nan")).validate() is not None
    assert ScoringPolicy(starting_capital_usd=float("inf")).validate() is not None


def test_the_default_is_not_the_live_slippage_tolerance() -> None:
    """DEFAULT_MAX_SLIPPAGE_BPS is a ceiling for refusing a fill, not a cost.

    Using it as the expected charge would over-penalise every paper close by
    2.5x. They are different quantities that happen to share a unit.
    """
    from trading.pricing import DEFAULT_MAX_SLIPPAGE_BPS

    assert DEFAULT_ROUND_TRIP_COST_BPS < DEFAULT_MAX_SLIPPAGE_BPS


def test_identical_reasoning_passes_have_zero_divergence() -> None:
    from orchestrator.loop.record import _reasoning_divergence
    from orchestrator.loop.state import PassRecord, WakeState

    state = WakeState(
        passes=[
            PassRecord(round_no=1, reasoning="hold the line"),
            PassRecord(round_no=2, reasoning="hold the line"),
        ]
    )
    assert _reasoning_divergence(state) == 0.0


def test_unrelated_reasoning_passes_diverge_to_one() -> None:
    from orchestrator.loop.record import _reasoning_divergence
    from orchestrator.loop.state import PassRecord, WakeState

    state = WakeState(
        passes=[
            PassRecord(round_no=1, reasoning="aaaa"),
            PassRecord(round_no=2, reasoning="bbbb"),
        ]
    )
    assert _reasoning_divergence(state) == 1.0


def test_a_single_pass_wake_has_no_reasoning_divergence() -> None:
    from orchestrator.loop.record import _reasoning_divergence
    from orchestrator.loop.state import PassRecord, WakeState

    state = WakeState(passes=[PassRecord(round_no=1, reasoning="only")])
    assert _reasoning_divergence(state) is None


# ---------------------------------------------------------------------------
# Identifier resolution at commit.
#
# ``decision._fill_metrics`` and ``vetoes`` both try EVERY identifier an entry
# carries. ``record.py`` used to try only the first non-empty one, so a model
# that abbreviated a 66-char condition_id but named the slug correctly produced
# a kept, sized, reported entry that resolved to nothing and opened no position
# at all — a trade in the audit that never existed.
# ---------------------------------------------------------------------------


def test_a_truncated_condition_id_still_resolves_through_the_slug() -> None:
    from orchestrator.loop.record import _resolve_market
    from tests.unit.orchestrator.conftest import make_wake_state
    from orchestrator.loop.state import MarketRegistry

    full = "0x" + "a" * 64
    row = {"conditionId": full, "slug": "hormuz-dec"}
    # _collect_markets aliases every row under BOTH its condition_id and its slug.
    state = make_wake_state(markets=MarketRegistry(rows={full: row, "hormuz-dec": row}))

    # The model abbreviated the id but named the slug correctly.
    assert _resolve_market(state, "0xaaaaaaaaaaaa", "hormuz-dec")["slug"] == "hormuz-dec"
    # And the exact id still works.
    assert _resolve_market(state, full, "")["slug"] == "hormuz-dec"
    # Nothing matches -> empty dict, never a partial row.
    assert _resolve_market(state, "0xdead", "nope") == {}


def test_a_book_adjustment_carries_the_revised_conviction() -> None:
    from types import SimpleNamespace

    from orchestrator.loop.state import Decision, PositionAdjustment, WakeState
    from orchestrator.trading.intent_builder import build_execution_intent

    state = WakeState(config=SimpleNamespace(user_id="u", agent_id="a", trading_mode="paper"), monitor_results=True, run_id="run-1", decision=Decision(
            adjustments=[
                PositionAdjustment(
                    position_id="sim-1",
                    condition_id="0x1",
                    confidence=0.72,
                )
            ]
        ), book=BookContext(positions=[
            {
                "position_id": "sim-1",
                "condition_id": "0x1",
                "status": "open",
                "side": "yes",
                "entry_price": 0.40,
                "stake_usd": 100.0,
                "exit_plan": [],
                "current_conviction": 0.80,
            }
        ]))

    intent = build_execution_intent(state)

    assert [(op["kind"], op["confidence"]) for op in intent["operations"]] == [("adjust", 0.72)]


def test_a_paper_entry_is_never_booked_at_the_mid_or_past_its_own_limit() -> None:
    """Paper books the side's ask in YES terms, or nothing at all.

    The wrong behaviour: a side with no ask was booked at the mid (here 0.29),
    a fill no order could get, and an ask of 0.53 was booked against a stated
    limit of 0.50, a fill the live limit order would not get. An ask exactly
    at the limit (NO at 0.60) is still booked, at 0.40 in YES terms.
    """
    from types import SimpleNamespace

    from orchestrator.loop.state import Decision, MarketEntry, WakeState
    from orchestrator.trading.intent_builder import build_execution_intent

    levels = [
        {"type": "take_profit", "threshold": 0.98},
        {"type": "stop_loss", "threshold": 0.02},
    ]
    state = WakeState(config=SimpleNamespace(user_id="u", agent_id="a", trading_mode="paper"), monitor_results=True, run_id="run-1", decision=Decision(
            act="enter",
            entries=[
                MarketEntry(condition_id=cid, side=side, max_entry_price=limit,
                            stake_usd=50.0, exit_conditions=levels)
                for cid, side, limit in (("0x1", "YES", 0.50), ("0x2", "NO", 0.80), ("0x3", "NO", 0.60))
            ],
        ), markets=MarketRegistry(rows={
            "0x1": {"conditionId": "0x1", "outcomePrices": [0.29, 0.71], "yes_ask": 0.53, "no_ask": 0.95, **TERMS},
            "0x2": {"conditionId": "0x2", "outcomePrices": [0.29, 0.71], "yes_ask": 0.53, **TERMS},
            "0x3": {"conditionId": "0x3", "outcomePrices": [0.45, 0.55], "yes_ask": 0.46, "no_ask": 0.60, **TERMS},
        }))

    intent = build_execution_intent(state)

    assert [
        (op["condition_id"], op["side"], op["entry_price"])
        for op in intent["operations"]
        if op["kind"] == "enter"
    ] == [("0x3", "NO", 0.4)]


# ---------------------------------------------------------------------------
# Operator memory in the run snapshot.
#
# A run records which memory it was given as a digest of the memory content —
# not of the prompt around it — so two runs can be compared for "was the agent
# taught the same thing" without copying the operator's teachings into each row.
# ---------------------------------------------------------------------------


def test_the_run_snapshot_records_the_operator_memory_digest() -> None:
    from datetime import datetime, timezone

    from orchestrator.loop.memory import _RawGraph, snapshot_from_raw
    from orchestrator.loop.record import operator_memory_audit
    from orchestrator.loop.state import WakeState
    from orchestrator.mcp.memory_tools import GraphTarget

    teaching_uuid = "aaaa0001-0000-4000-8000-000000000000"
    target = GraphTarget(graph_id="g-1", zep_user_id="zu-g1", priority=1, source="binding")

    def digest(teaching: str) -> str:
        raw = _RawGraph(
            episodes=(
                {"uuid": teaching_uuid, "content": teaching, "created_at": "2025-12-01T00:00:00Z"},
            ),
            edges=(
                {
                    "uuid": "bbbb0001-0000-4000-8000-000000000000",
                    "name": "RELATES_TO",
                    "fact": "User treats tariff headlines as unreliable",
                    "source": "u",
                    "target": "t",
                    "episodes": (teaching_uuid,),
                    "created_at": "2025-12-01T00:00:01Z",
                    "valid_at": None,
                    "invalid_at": None,
                    "expired_at": None,
                },
            ),
            nodes=(),
        )
        memory = snapshot_from_raw(
            [(target, (raw, False))], now=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        return operator_memory_audit(WakeState(memory=MemoryContext(operator_memory=memory)))["digest"]

    # loop-v9: the digest covers each fact's edge type and attributes too, since
    # they decide which way an effect runs and so what the agent may trade.
    assert digest("Tariff headlines often reverse; size 1% max.") == "be06246c170745b4"
    # One byte of one teaching is a different memory.
    assert digest("Tariff headlines often reverse; size 2% max.") == "1d670ed7e131e3b7"
