"""ScoringPolicy — the per-agent sizing knobs, and the defaults behind them.

Shared: the control plane validates and stores a policy (``agents.scoring``
checks a create or edit request), and the sandbox reads the same fields to size
entries (``orchestrator.agent.scoring`` holds the Kelly arithmetic). One
definition, so a default can never mean one thing to the writer and another to
the reader.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

# The seven knobs in ``USER_SET_FIELDS`` are the trader's own values: a create
# or edit request must carry every one of them (``agents.scoring.policy_from_user_input``)
# and no backend default ever stands in for one. The defaults below are only a
# load-time fallback, for an agent stored before a field existed, so it still
# opens. What an agent can spend is derived from its positions (agent.bankroll).
PAPER_BANKROLL_USD = 10_000.0
# Starting capital is whatever the trader enters, with no upper cap: any
# finite amount above zero is valid. A small pot times a small
# ``max_stake_fraction`` may still yield a ceiling under the venue's minimum
# order for a market, and every entry then vetoes as below_venue_minimum.
KELLY_FRACTION = 0.25
# Hard cap on bankroll fraction per position, applied after fractional Kelly.
# This is the *default* for a new agent — it is asked for at agent-creation time
# and every agent carries its own ``ScoringPolicy.max_stake_fraction``. It is
# load-bearing: full Kelly routinely wants 40-70% of the bankroll on a
# favourite (a small edge at a price near 1 divides by a tiny b), so this cap,
# not Kelly, is what actually bounds single-trade risk.
MAX_FRACTION = 0.25
DEFAULT_MIN_EDGE = 0.05
DEFAULT_MIN_CONFIDENCE = 0.55
DEFAULT_MIN_CONVICTION = 0.03

# The three knobs below have no frontend input, so these defaults are their
# only source, on create as well as load.
#
# Mark cadence (see the worker's runtime.book_signals). A plain module constant there
# until now — same cadence for every agent regardless of how actively it
# trades. Surfaced here as an override point, current value kept as the
# default: nothing requires an agent to actually override it yet. There is no
# fan-out cap anymore — detect_exits batches the whole book through
# one bulk MCP call regardless of size (see market_fetcher).
DEFAULT_MARK_FRESHNESS_MS = 15 * 60 * 1000

# Concentration cap (see loop.vetoes' cluster-exposure check): the fraction of
# equity one trigger's positions may hold in total. 1.0 reproduces today's
# behavior for every existing agent — the check only bites once a trader
# tightens it below "everything".
DEFAULT_MAX_CLUSTER_EXPOSURE_FRACTION = 1.0

# The most capital that may be committed across ALL of an agent's open positions,
# as a fraction of equity. Distinct from max_stake_fraction (one entry) and from
# the cluster cap above (one trigger's own entries): it bounds the whole book, so
# a run of individually modest entries cannot leave the agent fully invested.
DEFAULT_MAX_TOTAL_EXPOSURE_FRACTION = 0.5

# What one round trip costs a paper position, in basis points of notional,
# charged on close (see runtime.simulation.close_position).
#
# Paper used to be frictionless: a position bought and sold at the same price
# booked exactly $0.00. Six of eight closes on production agents did precisely
# that, so the single most expensive thing the agent was doing — opening and
# closing a position on nothing — was free to it and invisible in every metric.
#
# Basis points rather than probability points on purpose. A flat half-spread of
# 0.0075 is 19% of a 3.9c contract and 1% of a 75c one, so a points-based charge
# would tax long shots off the board and barely touch favourites. This is a
# fraction of what was staked, which is what a spread actually costs.
#
# 100 bps = 1% of stake, charged once on a judgement close as the full round
# trip (see agents.settlement.round_trip_cost_bps). A paper resolution charges
# half — entry leg only, because the position was bought then settled, never
# sold (agents.settlement.entry_leg_cost_bps). Live fills already contain
# real fees; do not stack this model on top.
#
# 100 bps is a deliberately conservative stand-in for a real Polymarket round
# trip, not a measurement. It is NOT derived from
# pricing.DEFAULT_MAX_SLIPPAGE_BPS (250), which is a tolerance ceiling for
# refusing a live fill, not an expected cost. Set 0 to restore the old
# frictionless behaviour.
DEFAULT_ROUND_TRIP_COST_BPS = 100

# How far off the agent's own probability may plausibly be, in probability
# points, mapped from its stated confidence. Kelly is fed ``p - sigma`` rather
# than ``p`` — see the worker's ``orchestrator.agent.scoring.kelly_stake`` for
# why that is the correct shape of correction
# and not a fudge factor. Consequence worth knowing: a position is only taken
# when the edge exceeds sigma, so these two numbers set the *effective* minimum
# edge (1.5 points at full confidence, 8 at none). Raising them makes the agent
# trade less and demand better prices; lowering them does the reverse.
CALIBRATION_SIGMA_MAX = 0.08
CALIBRATION_SIGMA_FLOOR = 0.015

# Preset scoring formulas a trader can pick at agent-creation time (no free text).
SCORE_MODES = ("probability_gap", "gap_over_price")
DEFAULT_SCORE_MODE = "probability_gap"


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(value)))


def calibration_sigma(confidence: float) -> float:
    """How wrong the agent's own probability could plausibly be, in points.

    ``confidence`` is the agent's stated tightness on its estimate; this maps it
    onto an absolute uncertainty band. The floor is deliberate: an agent that
    claims certainty is still not perfectly calibrated, and without a floor
    "confidence": 1.0 would buy full-point-estimate Kelly, which is a loophole
    the model can walk through for free.
    """
    c = _clamp(float(confidence))
    return CALIBRATION_SIGMA_FLOOR + (CALIBRATION_SIGMA_MAX - CALIBRATION_SIGMA_FLOOR) * (1.0 - c)


@dataclass
class ScoringPolicy:
    """Per-agent sizing knobs, set once at agent-creation time.

    ``starting_capital_usd``, ``kelly_fraction`` and ``max_stake_fraction`` are
    live: together they set the ceiling the agent's proposed stake is clamped
    to. Starting capital lives here rather than on ``AgentConfig`` because the
    sandbox worker rebuilds ``AgentConfig`` field by field but passes the
    scoring policy through whole — a top-level field would be silently dropped
    for every sandboxed agent.

    ``mode``, ``min_score``, ``min_confidence`` and ``min_conviction`` are
    retained because they are persisted on existing agents and surfaced in the
    deploy UI, but they no longer gate anything. The agent owns the decision;
    only the factual vetoes in ``loop.vetoes`` can override it.
    """

    mode: str = DEFAULT_SCORE_MODE
    min_score: float = DEFAULT_MIN_EDGE
    min_confidence: float = DEFAULT_MIN_CONFIDENCE
    min_conviction: float = DEFAULT_MIN_CONVICTION
    kelly_fraction: float = KELLY_FRACTION
    max_stake_fraction: float = MAX_FRACTION
    starting_capital_usd: float = PAPER_BANKROLL_USD
    mark_freshness_ms: int = DEFAULT_MARK_FRESHNESS_MS
    max_cluster_exposure_fraction: float = DEFAULT_MAX_CLUSTER_EXPOSURE_FRACTION
    max_total_exposure_fraction: float = DEFAULT_MAX_TOTAL_EXPOSURE_FRACTION
    round_trip_cost_bps: int = DEFAULT_ROUND_TRIP_COST_BPS

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "min_score": float(self.min_score),
            "min_confidence": float(self.min_confidence),
            "min_conviction": float(self.min_conviction),
            "kelly_fraction": float(self.kelly_fraction),
            "max_stake_fraction": float(self.max_stake_fraction),
            "starting_capital_usd": float(self.starting_capital_usd),
            "mark_freshness_ms": int(self.mark_freshness_ms),
            "max_cluster_exposure_fraction": float(self.max_cluster_exposure_fraction),
            "max_total_exposure_fraction": float(self.max_total_exposure_fraction),
            "round_trip_cost_bps": int(self.round_trip_cost_bps),
        }

    def validate(self) -> str | None:
        """Return an error message when policy knobs are out of range."""
        if self.mode not in SCORE_MODES:
            return f"Invalid scoring mode '{self.mode}'."
        for name, value in (
            ("min_score", self.min_score),
            ("min_confidence", self.min_confidence),
            ("min_conviction", self.min_conviction),
        ):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return f"{name} must be a number between 0 and 1."
            if number < 0 or number > 1:
                return f"{name} must be between 0 and 1."
        for name, value in (
            ("kelly_fraction", self.kelly_fraction),
            ("max_stake_fraction", self.max_stake_fraction),
            ("max_cluster_exposure_fraction", self.max_cluster_exposure_fraction),
            ("max_total_exposure_fraction", self.max_total_exposure_fraction),
        ):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return f"{name} must be a number in (0, 1]."
            if number <= 0 or number > 1:
                return f"{name} must be in (0, 1]."
        try:
            whole = int(self.mark_freshness_ms)
        except (TypeError, ValueError):
            return "mark_freshness_ms must be a whole number greater than 0."
        if whole <= 0:
            return "mark_freshness_ms must be greater than 0."
        try:
            cost = int(self.round_trip_cost_bps)
        except (TypeError, ValueError):
            return "round_trip_cost_bps must be a whole number of basis points."
        if cost < 0:
            return "round_trip_cost_bps must be 0 or more."
        try:
            capital = float(self.starting_capital_usd)
        except (TypeError, ValueError):
            return "starting_capital_usd must be a dollar amount."
        # isfinite first: NaN compares false against everything, so a bare
        # ``<= 0`` check lets it through, and infinity has no upper bound to hit.
        if not math.isfinite(capital) or capital <= 0:
            return "starting_capital_usd must be a dollar amount greater than 0."
        return None

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ScoringPolicy":
        """Lenient load path for stored agents; requests use ``policy_from_user_input``."""
        raw = raw if isinstance(raw, dict) else {}
        raw_mode = raw.get("mode")
        mode = DEFAULT_SCORE_MODE if raw_mode in (None, "") else str(raw_mode).strip().lower()

        def _f(key: str, default: float) -> float:
            value = raw.get(key)
            if value in (None, ""):
                return default
            try:
                return float(value)
            except (TypeError, ValueError):
                return default

        def _i(key: str, default: int) -> int:
            value = raw.get(key)
            if value in (None, ""):
                return default
            try:
                return int(value)
            except (TypeError, ValueError):
                return default

        return cls(
            mode=mode,
            min_score=_f("min_score", DEFAULT_MIN_EDGE),
            min_confidence=_f("min_confidence", DEFAULT_MIN_CONFIDENCE),
            min_conviction=_f("min_conviction", DEFAULT_MIN_CONVICTION),
            kelly_fraction=_f("kelly_fraction", KELLY_FRACTION),
            max_stake_fraction=_f("max_stake_fraction", MAX_FRACTION),
            starting_capital_usd=_f("starting_capital_usd", PAPER_BANKROLL_USD),
            mark_freshness_ms=_i("mark_freshness_ms", DEFAULT_MARK_FRESHNESS_MS),
            max_cluster_exposure_fraction=_f(
                "max_cluster_exposure_fraction", DEFAULT_MAX_CLUSTER_EXPOSURE_FRACTION
            ),
            max_total_exposure_fraction=_f(
                "max_total_exposure_fraction", DEFAULT_MAX_TOTAL_EXPOSURE_FRACTION
            ),
            round_trip_cost_bps=_i("round_trip_cost_bps", DEFAULT_ROUND_TRIP_COST_BPS),
        )


def _finite(value: Any, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out and out not in (float("inf"), float("-inf")) else default


def capital_limit_usd(starting_capital_usd: float, realized_pnl_usd: float) -> float:
    """What an agent may have at work: its starting capital, less net losses.

    Banked profit never raises it. A loss lowers it, later profit can win that
    loss back, and it stops at the starting capital. Floored at zero.
    """
    limit = starting_capital_usd + min(0.0, realized_pnl_usd)
    return round(max(0.0, limit), 2)


def starting_capital_for(config: Any) -> float:
    """The configured pot, from the agent's scoring policy."""
    policy = getattr(config, "scoring_policy", None)
    return _finite(getattr(policy, "starting_capital_usd", None), PAPER_BANKROLL_USD) or (
        PAPER_BANKROLL_USD
    )
