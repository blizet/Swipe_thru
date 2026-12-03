"""Churn tracking: how long positions are held, and whether closing them did anything.

Sibling to ``calibration``. Same shape — a pure read path over positions that
already exist, feeding no decision the agent makes — but answering a different
question. Calibration asks whether the agent's probabilities were right;
this asks whether its *closes* were closes at all.

The failure it was built for: eight closed positions across four production
agents, median hold 4.4 minutes, none over 17, and six of them exiting at a
price bit-identical to entry for exactly $0.00. Nothing in the system could see
it. ``/api/agents/{id}/state`` counts wins as ``pnl > 0`` and losses as
``pnl < 0``, so six flat closes were neither and ``win_rate`` was computed over
a denominator of two; ``calibration`` grades only resolutions, so judgement
closes never appear there either. A round trip that returns the capital exactly
where it started is invisible to every existing metric while being the single
most expensive thing the agent does.

The two numbers that matter here are **median hold time** and **the count of
closes at a mark that never moved**. Everything else is context for them.
"""
from __future__ import annotations

import statistics
from typing import Any

from contracts.agent.scoring_policy import calibration_sigma
from agents.analytics.calibration import RESOLUTION_EXIT_REASONS
from contracts.runtime.position import SimulatedPosition

# Fallback band for a position that predates entry_confidence being recorded,
# used only to classify a close as "the mark did not move". Deliberately the
# same value sizing falls back to, and deliberately reported separately (see
# ``unknown_band_closes``) so a run over legacy rows cannot quietly pass off
# guesses as measurements.
_FALLBACK_CONFIDENCE = 0.6


def hold_seconds(position: SimulatedPosition) -> float | None:
    """Wall-clock seconds between opening and closing. ``None`` if still open."""
    entry_at, exit_at = position.entry_at, position.exit_at
    if not entry_at or not exit_at:
        return None
    delta = (int(exit_at) - int(entry_at)) / 1000.0
    return delta if delta >= 0 else None


def _held_side(price: float | None, side: str) -> float | None:
    """A YES-denominated stored price as the held side actually paid it."""
    if price is None:
        return None
    return 1.0 - float(price) if str(side or "yes").strip().lower() == "no" else float(price)


def price_move(position: SimulatedPosition) -> float | None:
    """Signed price change over the life of the position, on the held side."""
    entry = _held_side(position.entry_price, position.side)
    exit_ = _held_side(position.exit_price, position.side)
    if entry is None or exit_ is None:
        return None
    return exit_ - entry


def entry_band(position: SimulatedPosition) -> tuple[float, bool]:
    """The uncertainty band the position was opened under, and whether it is known.

    Returns ``(sigma, known)``. An unknown band still gets a usable number so a
    legacy row can be classified, but the flag is what keeps the report honest
    about which rows were guessed at.
    """
    confidence = position.entry_confidence
    if confidence is None:
        return calibration_sigma(_FALLBACK_CONFIDENCE), False
    return calibration_sigma(float(confidence)), True


def is_judgement_close(position: SimulatedPosition) -> bool:
    """Closed by the agent deciding to, rather than by the market resolving."""
    if position.status != "closed":
        return False
    return str(position.exit_reason or "") not in RESOLUTION_EXIT_REASONS


def is_flat_round_trip(position: SimulatedPosition) -> bool:
    """A judgement close where the mark never left the band it was bought in.

    This is the churn signature. Not "lost money" and not "made money" — the
    price the agent sold at was, within its own stated uncertainty, the price it
    bought at, so the entire position was a no-op that consumed capital, a
    research pass and a decision. Resolutions are excluded: a market settling at
    the price you paid is an outcome, not a round trip.
    """
    if not is_judgement_close(position):
        return False
    move = price_move(position)
    if move is None:
        return False
    sigma, _ = entry_band(position)
    return abs(move) < sigma


def churn_report(positions: list[SimulatedPosition]) -> dict[str, Any]:
    """Hold-time distribution and round-trip cost for one agent's closed book.

    ``median_hold_seconds`` and ``flat_round_trips`` are the headline pair; the
    rest exists to stop them being read out of context. Open positions are
    excluded from every hold-time statistic rather than counted as zero-length.
    """
    closed = [p for p in positions if p.status == "closed"]
    holds = [h for h in (hold_seconds(p) for p in closed) if h is not None]

    flat = [p for p in closed if is_flat_round_trip(p)]
    judgement = [p for p in closed if is_judgement_close(p)]
    unknown_band = [p for p in judgement if not entry_band(p)[1]]

    by_reason: dict[str, int] = {}
    for position in closed:
        key = str(position.exit_reason or "unspecified")
        by_reason[key] = by_reason.get(key, 0) + 1

    def _pnl(position: SimulatedPosition) -> float:
        try:
            return float(position.realized_pnl_usd or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _stake(position: SimulatedPosition) -> float:
        try:
            return float(position.stake_usd or 0.0)
        except (TypeError, ValueError):
            return 0.0

    holds_sorted = sorted(holds)
    return {
        "open_positions": sum(1 for p in positions if p.status == "open"),
        "closed_positions": len(closed),
        "judgement_closes": len(judgement),
        "resolution_closes": len(closed) - len(judgement),
        # The headline pair.
        "median_hold_seconds": round(statistics.median(holds_sorted), 1) if holds_sorted else None,
        "flat_round_trips": len(flat),
        # Context for them.
        "min_hold_seconds": round(holds_sorted[0], 1) if holds_sorted else None,
        "max_hold_seconds": round(holds_sorted[-1], 1) if holds_sorted else None,
        "closes_under_5_min": sum(1 for h in holds_sorted if h < 300),
        "closes_under_1_hour": sum(1 for h in holds_sorted if h < 3600),
        "flat_round_trip_capital_usd": round(sum(_stake(p) for p in flat), 2),
        "flat_round_trip_pnl_usd": round(sum(_pnl(p) for p in flat), 2),
        "capital_round_tripped_usd": round(sum(_stake(p) for p in judgement), 2),
        # Honesty flag: how many judgement closes were classified against a
        # guessed band because the position predates entry_confidence.
        "unknown_band_closes": len(unknown_band),
        "by_exit_reason": dict(sorted(by_reason.items())),
    }
