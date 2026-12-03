"""Calibration tracking: resolved_outcome, brier_score, calibration_report."""
from __future__ import annotations

import pytest

from agents.analytics.calibration import (
    brier_score,
    calibration_report,
    resolved_outcome,
)
from contracts.runtime.position import SimulatedPosition


def _closed(
    *,
    side="yes",
    exit_reason="market_closed",
    exit_price=1.0,
    entry_estimated_probability=0.7,
    status="closed",
) -> SimulatedPosition:
    return SimulatedPosition(
        user_id="u1",
        agent_id="agent-1",
        condition_id="0x1",
        side=side,
        status=status,
        exit_reason=exit_reason,
        exit_price=exit_price,
        entry_estimated_probability=entry_estimated_probability,
    )


def test_resolved_outcome_reads_a_clean_yes_resolution() -> None:
    assert resolved_outcome(_closed(side="yes", exit_price=1.0)) == 1.0


def test_resolved_outcome_reads_a_clean_no_resolution() -> None:
    assert resolved_outcome(_closed(side="no", exit_price=0.0)) == 1.0
    assert resolved_outcome(_closed(side="no", exit_price=1.0)) == 0.0


def test_resolved_outcome_excludes_a_judgement_close() -> None:
    pos = _closed(exit_reason="thesis_played_out", exit_price=0.85)
    assert resolved_outcome(pos) is None


def test_resolved_outcome_excludes_live_exit() -> None:
    """Venue unwind is Settled in the UI, not a graded resolution print."""
    assert resolved_outcome(_closed(exit_reason="live_exit", exit_price=0.42)) is None


def test_brier_score_matches_hand_computation() -> None:
    pos = _closed(side="yes", exit_price=1.0, entry_estimated_probability=0.7)
    assert brier_score(pos) == pytest.approx((0.7 - 1.0) ** 2)


def test_calibration_report_excludes_ungraded_positions_entirely() -> None:
    positions = [
        _closed(entry_estimated_probability=0.9, exit_price=1.0),
        _closed(exit_reason="thesis_invalidated"),
        _closed(status="open"),
    ]
    report = calibration_report(positions)
    assert report["graded_positions"] == 1


def test_calibration_report_buckets_by_predicted_probability() -> None:
    positions = [
        _closed(entry_estimated_probability=0.72, exit_price=1.0),
        _closed(entry_estimated_probability=0.75, exit_price=0.0),
        _closed(entry_estimated_probability=0.35, exit_price=1.0),
    ]
    report = calibration_report(positions, bucket_size=0.1)
    assert report["graded_positions"] == 3
    assert set(report["buckets"]) == {"0.70-0.80", "0.30-0.40"}
    high = report["buckets"]["0.70-0.80"]
    assert high["count"] == 2
    assert high["mean_predicted"] == pytest.approx((0.72 + 0.75) / 2)
    assert high["mean_actual"] == pytest.approx((1.0 + 0.0) / 2)
