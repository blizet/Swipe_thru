"""Calibration tracking: how well an agent's stated probabilities matched reality.

Reads ``SimulatedPosition.entry_estimated_probability`` (side-relative, set once
at open — see ``trading.simulation.build_position_from_decision``) against the
position's actual resolved outcome, and reports Brier scores bucketed by
predicted probability. Entirely a read path over positions that already exist;
nothing here feeds back into sizing, vetoes, or any decision the agent makes.
"""
from __future__ import annotations

from typing import Any

from contracts.runtime.position import SimulatedPosition

# Below this distance from 0 or 1, a "market_closed" exit_price is read as a
# clean settlement print. Above it, the market was closed but still quoting
# somewhere in between — a forced exit, not a graded outcome. Mirrors the
# tolerance evaluate_exit itself uses to snap a live quote to an extreme.
_CLEAN_RESOLUTION_TOLERANCE = 0.001

# Every exit_reason that means "the market resolved", across both modes.
# ``market_closed`` is what simulation.evaluate_exit stamps, and it is now what
# every resolution close carries, paper and live. ``resolution`` is what the old
# out-of-wake sweep stamped on live closes; rows booked that way are still in
# the database and still have to be graded. Grading only the first silently
# dropped every such live prediction — the exact outcomes calibration exists
# to score — while looking like it was working.
RESOLUTION_EXIT_REASONS: frozenset[str] = frozenset({"market_closed", "resolution"})


def resolved_outcome(position: SimulatedPosition) -> float | None:
    """The position's actual binary outcome (0.0 or 1.0), side-adjusted.

    Only a genuine resolution is a graded prediction. Two things are
    deliberately excluded, both returning ``None`` rather than a misleading
    interim value:

    - Any judgement close (``thesis_invalidated``, ``priced_in``, ...) — the
      agent chose to exit; the market's eventual outcome was never observed
      and would misrepresent what was actually predicted.
    - A resolution exit whose price was not a clean 0/1 print — a market that
      shut down while still quoting mid-range was force-closed at whatever
      price it happened to show, not settled.

    ``exit_price`` is always YES-denominated (see ``evaluate_exit``); a NO
    holder's outcome is the complement.
    """
    if position.status != "closed":
        return None
    if str(position.exit_reason or "") not in RESOLUTION_EXIT_REASONS:
        return None
    exit_price = position.exit_price
    if exit_price is None:
        return None
    if exit_price >= 1.0 - _CLEAN_RESOLUTION_TOLERANCE:
        yes_won = 1.0
    elif exit_price <= _CLEAN_RESOLUTION_TOLERANCE:
        yes_won = 0.0
    else:
        return None
    side = str(position.side or "yes").strip().lower()
    return yes_won if side != "no" else 1.0 - yes_won


def brier_score(position: SimulatedPosition) -> float | None:
    """``(estimated_probability - actual_outcome) ** 2``, or None if ungraded."""
    outcome = resolved_outcome(position)
    if outcome is None or position.entry_estimated_probability is None:
        return None
    return round((float(position.entry_estimated_probability) - outcome) ** 2, 6)


def _bucket_key(p_hat: float, bucket_size: float) -> str:
    n_buckets = max(1, round(1.0 / bucket_size))
    idx = min(int(p_hat / bucket_size), n_buckets - 1)
    lo = round(idx * bucket_size, 4)
    hi = round(lo + bucket_size, 4)
    return f"{lo:.2f}-{hi:.2f}"


def calibration_report(
    positions: list[SimulatedPosition], *, bucket_size: float = 0.1
) -> dict[str, Any]:
    """Bucket resolved positions by predicted probability decile.

    Positions with no graded outcome (open, judgement-closed, or missing an
    entry estimate — see ``resolved_outcome``) are excluded entirely rather
    than counted as zero. Returns per-bucket count/mean-predicted/mean-actual/
    Brier, an overall Brier score, and a per-tag breakdown.
    """
    graded: list[tuple[SimulatedPosition, float, float]] = []
    for position in positions:
        outcome = resolved_outcome(position)
        if outcome is None or position.entry_estimated_probability is None:
            continue
        graded.append((position, float(position.entry_estimated_probability), outcome))

    buckets: dict[str, dict[str, float]] = {}
    for _, p_hat, outcome in graded:
        key = _bucket_key(p_hat, bucket_size)
        bucket = buckets.setdefault(
            key, {"count": 0, "sum_predicted": 0.0, "sum_actual": 0.0, "sum_brier": 0.0}
        )
        bucket["count"] += 1
        bucket["sum_predicted"] += p_hat
        bucket["sum_actual"] += outcome
        bucket["sum_brier"] += (p_hat - outcome) ** 2

    bucket_report = {
        key: {
            "count": int(bucket["count"]),
            "mean_predicted": round(bucket["sum_predicted"] / bucket["count"], 4),
            "mean_actual": round(bucket["sum_actual"] / bucket["count"], 4),
            "brier": round(bucket["sum_brier"] / bucket["count"], 6),
        }
        for key, bucket in sorted(buckets.items())
    }

    overall_brier = (
        round(sum((p_hat - outcome) ** 2 for _, p_hat, outcome in graded) / len(graded), 6)
        if graded
        else None
    )

    by_tag: dict[str, dict[str, float]] = {}
    for position, p_hat, outcome in graded:
        for tag in position.tags or []:
            row = by_tag.setdefault(tag, {"count": 0, "sum_brier": 0.0})
            row["count"] += 1
            row["sum_brier"] += (p_hat - outcome) ** 2
    tag_report = {
        tag: {"count": int(row["count"]), "brier": round(row["sum_brier"] / row["count"], 6)}
        for tag, row in sorted(by_tag.items())
    }

    return {
        "graded_positions": len(graded),
        "overall_brier": overall_brier,
        "buckets": bucket_report,
        "by_tag": tag_report,
    }
