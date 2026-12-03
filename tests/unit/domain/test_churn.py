"""Churn analytics: hold time, and closes that returned the capital where it started.

The failure these measure: eight closed positions across four production
agents, median hold 4.4 minutes, six exiting at a price bit-identical to entry
for exactly $0.00 — and every existing metric blind to it, because a flat close
is neither a win nor a loss and judgement closes are not graded by calibration.
"""
from __future__ import annotations

import pytest

from agents.analytics.calibration import RESOLUTION_EXIT_REASONS, resolved_outcome
from agents.analytics.churn import (
    churn_report,
    entry_band,
    hold_seconds,
    is_flat_round_trip,
    is_judgement_close,
    price_move,
)
from contracts.runtime.position import SimulatedPosition

MIN = 60_000


def _closed(
    *,
    entry_price: float = 0.6033,
    exit_price: float | None = 0.6033,
    side: str = "no",
    held_ms: int = 10 * MIN,
    exit_reason: str = "thesis_invalidated",
    stake: float = 96.5,
    pnl: float = 0.0,
    confidence: float | None = 0.94,
) -> SimulatedPosition:
    return SimulatedPosition(
        user_id="u",
        agent_id="a",
        condition_id="0xabc",
        title="Iceland EU referendum",
        side=side,
        status="closed",
        entry_price=entry_price,
        exit_price=exit_price,
        stake_usd=stake,
        entry_at=1_000_000,
        exit_at=1_000_000 + held_ms,
        exit_reason=exit_reason,
        realized_pnl_usd=pnl,
        entry_confidence=confidence,
    )


# --------------------------------------------------------------------------
# primitives
# --------------------------------------------------------------------------


def test_hold_seconds_measures_the_life_of_the_position() -> None:
    assert hold_seconds(_closed(held_ms=10 * MIN)) == 600.0
    assert hold_seconds(_closed(held_ms=66_000)) == 66.0


def test_hold_seconds_is_none_for_an_open_position() -> None:
    position = _closed()
    position.status = "open"
    position.exit_at = None
    assert hold_seconds(position) is None


def test_price_move_is_measured_on_the_held_side() -> None:
    """Stored prices are YES-denominated whatever side was taken."""
    # NO position: YES went 0.53 -> 0.52, so the NO holder gained a cent.
    assert price_move(_closed(side="no", entry_price=0.53, exit_price=0.52)) == pytest.approx(0.01)
    assert price_move(_closed(side="yes", entry_price=0.53, exit_price=0.52)) == pytest.approx(-0.01)


def test_a_resolution_is_not_a_judgement_close() -> None:
    for reason in RESOLUTION_EXIT_REASONS:
        assert not is_judgement_close(_closed(exit_reason=reason))
    assert is_judgement_close(_closed(exit_reason="priced_in"))


# --------------------------------------------------------------------------
# the churn signature
# --------------------------------------------------------------------------


def test_a_close_at_the_entry_price_is_a_flat_round_trip() -> None:
    """The exact production case: exit_price bit-identical to entry_price."""
    assert is_flat_round_trip(_closed(entry_price=0.6033, exit_price=0.6033))


def test_a_close_after_a_real_move_is_not_flat() -> None:
    """0.94 confidence gives a ±1.9c band; a 5c move is well outside it."""
    assert not is_flat_round_trip(
        _closed(entry_price=0.6033, exit_price=0.5533, confidence=0.94)
    )


def test_flatness_is_judged_against_the_positions_own_band() -> None:
    """The same move is noise at low confidence and signal at high confidence.

    3c, chosen to straddle: calibration_sigma floors at 1.5c however confident
    the agent claims to be, so a 1c move is inside the band at *any* stated
    confidence and would not discriminate.
    """
    tight = _closed(entry_price=0.60, exit_price=0.57, confidence=0.99)  # band ±1.6c
    loose = _closed(entry_price=0.60, exit_price=0.57, confidence=0.10)  # band ±7.4c
    assert entry_band(tight)[0] < entry_band(loose)[0]
    assert not is_flat_round_trip(tight)
    assert is_flat_round_trip(loose)


def test_the_band_never_tightens_below_the_calibration_floor() -> None:
    """Claiming certainty does not buy a zero-width band."""
    certain, known = entry_band(_closed(confidence=1.0))
    assert known is True
    assert certain >= 0.015


def test_a_resolution_at_the_entry_price_is_not_a_round_trip() -> None:
    """A market settling where you bought is an outcome, not churn."""
    assert not is_flat_round_trip(_closed(exit_reason="market_closed"))
    assert not is_flat_round_trip(_closed(exit_reason="resolution"))


def test_a_legacy_row_is_classified_but_flagged() -> None:
    position = _closed(confidence=None)
    sigma, known = entry_band(position)
    assert known is False
    assert sigma > 0
    report = churn_report([position])
    assert report["unknown_band_closes"] == 1


# --------------------------------------------------------------------------
# the report
# --------------------------------------------------------------------------


def test_the_report_reproduces_the_production_agent() -> None:
    """sfhahflahfl: three judgement closes, all flat, $735.50 for $0.00."""
    positions = [
        _closed(entry_price=0.2584, exit_price=0.2584, side="yes", held_ms=66_000,
                exit_reason="priced_in", stake=39.0, confidence=0.90),
        _closed(entry_price=0.3723, exit_price=0.3723, side="no", held_ms=int(3.3 * MIN),
                exit_reason="liquidity_gone", stake=600.0, confidence=0.65),
        _closed(entry_price=0.6033, exit_price=0.6033, side="no", held_ms=10 * MIN,
                exit_reason="thesis_invalidated", stake=96.5, confidence=0.94),
    ]
    report = churn_report(positions)

    assert report["closed_positions"] == 3
    assert report["judgement_closes"] == 3
    assert report["resolution_closes"] == 0
    assert report["flat_round_trips"] == 3
    assert report["median_hold_seconds"] == 198.0
    assert report["min_hold_seconds"] == 66.0
    assert report["closes_under_5_min"] == 2
    assert report["closes_under_1_hour"] == 3
    assert report["flat_round_trip_capital_usd"] == 735.50
    assert report["flat_round_trip_pnl_usd"] == 0.0
    assert report["unknown_band_closes"] == 0
    assert report["by_exit_reason"] == {
        "liquidity_gone": 1,
        "priced_in": 1,
        "thesis_invalidated": 1,
    }


def test_the_report_excludes_open_positions_from_hold_statistics() -> None:
    open_position = _closed()
    open_position.status = "open"
    open_position.exit_at = None
    report = churn_report([open_position, _closed(held_ms=10 * MIN)])
    assert report["open_positions"] == 1
    assert report["closed_positions"] == 1
    assert report["median_hold_seconds"] == 600.0


def test_an_empty_book_reports_no_hold_time_rather_than_zero() -> None:
    report = churn_report([])
    assert report["median_hold_seconds"] is None
    assert report["flat_round_trips"] == 0


# --------------------------------------------------------------------------
# the calibration blind spot this closes
# --------------------------------------------------------------------------


def test_a_live_resolution_is_graded_like_a_paper_one() -> None:
    """settle_agent stamps "resolution"; settlement stamps "market_closed".

    Grading only the latter silently dropped every live agent's resolved
    prediction — the exact outcome calibration exists to score.
    """
    paper = _closed(exit_reason="market_closed", side="yes", exit_price=1.0)
    live = _closed(exit_reason="resolution", side="yes", exit_price=1.0)
    assert resolved_outcome(paper) == 1.0
    assert resolved_outcome(live) == 1.0


def test_a_judgement_close_is_still_ungraded() -> None:
    assert resolved_outcome(_closed(exit_reason="priced_in", exit_price=1.0)) is None
