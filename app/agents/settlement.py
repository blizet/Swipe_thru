"""Booking — the only place a position's money changes.

The sandbox worker decides and detects; it never books. Everything that turns
a decision or a market fact into realized P&L lives here, in the control plane:
which cost a close is charged, when a market row says a position is over, and
the level a paused agent's take-profit or stop-loss is booked at.

Callers: the page-reload reconcile for non-Active agents
(``agents.wallet_reconcile``), and the sandbox callbacks that hand this
process a paper wake's ``OrderIntentV1`` (``api.routers.internal_trading``) —
``book_paper_intent`` is where a paper entry, exit or adjustment is booked.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from contracts.runtime.run import new_id
from persistence.domain import PositionEvent
from contracts.markets import (
    cancellation_exit,
    crossed_exit_level,
    is_market_cancelled,
    is_market_resolved,
    market_end_ms,
    primary_price,
    resolution_exit,
)
from contracts.runtime.position import SimulatedPosition, memory_path_condition

logger = logging.getLogger(__name__)

#: Exit reasons that mean the market settled rather than that someone sold.
RESOLUTION_REASONS = frozenset({"market_closed", "resolution", "market_cancelled"})
#: What a paper adjustment may revise; everything else on the row is booked.
_ADJUSTABLE_FIELDS = frozenset({"exit_plan", "current_conviction", "current_thesis"})


#: A market this many days past its ``endDate`` that still has not resolved is
#: worth a human look: settlement waits on the provider, with no clock fallback.
OVERDUE_DAYS = 14.0


def days_past_end(row: dict[str, Any], now_ms: int) -> float | None:
    """Days since the row's ``endDate``, or None when it has not passed or is unreadable."""
    end = market_end_ms(row)
    if end is None or end > now_ms:
        return None
    return (now_ms - end) / 86_400_000.0


def round_trip_cost_bps(policy: Any) -> int:
    """An agent's simulated round-trip cost, in basis points of notional.

    Falls back to the same default a freshly created agent carries rather than
    to zero: a policy-less agent silently trading frictionless while every
    configured one pays is exactly the kind of divergence that makes two agents'
    P&L incomparable for no visible reason.
    """
    from contracts.agent.scoring_policy import DEFAULT_ROUND_TRIP_COST_BPS

    value = getattr(policy, "round_trip_cost_bps", None)
    if value is None:
        return DEFAULT_ROUND_TRIP_COST_BPS
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_ROUND_TRIP_COST_BPS


def entry_leg_cost_bps(policy: Any) -> int:
    """Half the round trip: a resolved position was bought, then settled, never sold."""
    return round_trip_cost_bps(policy) // 2


def resolution(
    position: SimulatedPosition, row: dict[str, Any]
) -> tuple[str, float, list[dict[str, Any]]] | None:
    """``(reason, yes_price, criteria)`` when the row says the market resolved.

    A cancelled market closes at the position's own entry price (a refund);
    that is the one case where the position, not just the market, sets the price.
    """
    cancelled = cancellation_exit(row, entry_price=position.entry_price)
    if cancelled is not None:
        return cancelled
    return resolution_exit(row, market_closed=is_market_resolved(row))


def level_crossed(
    position: SimulatedPosition, row: dict[str, Any]
) -> tuple[str, float, list[dict[str, Any]]] | None:
    """The first of the position's own take-profit / stop-loss the price has crossed.

    Returns ``(kind, yes_price, criteria)`` with the price AT THE LEVEL, not
    the current price: a paused paper position is booked as if a resting order
    had filled exactly there. Levels are on the held side; the result is YES.

    None once the market is over: its last trade is not a price anything could
    have filled at, and booking a stop on it fixes a P&L the outcome may
    reverse. ``resolution`` closes such a position when the outcome is posted.
    """
    if is_market_resolved(row) or is_market_cancelled(row):
        return None
    yes = primary_price(row)
    if yes is None:
        return None
    crossed = crossed_exit_level(position.exit_plan, side=position.side, yes_price=yes)
    if crossed is None:
        return None
    kind, threshold = crossed
    held_no = str(position.side or "").strip().lower() == "no"
    yes_level = (1.0 - threshold) if held_no else threshold
    summary = "Take-profit reached" if kind == "take_profit" else "Stop-loss reached"
    return kind, yes_level, [
        {"type": kind, "summary": summary, "threshold": threshold, "exit_price": yes_level}
    ]


def exit_cost_bps(policy: Any, reason: str) -> int:
    """Paper cost for one close: a resolution is one leg, every other exit two."""
    if str(reason or "").strip().lower() in RESOLUTION_REASONS:
        return entry_leg_cost_bps(policy)
    return round_trip_cost_bps(policy)


@dataclass
class PaperBooking:
    """What one paper intent booked. Replayed operations book nothing."""

    opened: list[SimulatedPosition] = field(default_factory=list)
    closed: list[SimulatedPosition] = field(default_factory=list)
    adjusted: list[SimulatedPosition] = field(default_factory=list)
    events: list[PositionEvent] = field(default_factory=list)
    # Patch-shaped rows and the pre-booking book, for notifications only.
    patches: list[dict[str, Any]] = field(default_factory=list)
    pre_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return bool(self.opened or self.closed or self.adjusted)

    def to_response(self) -> dict[str, Any]:
        """The rows the sandbox folds into its local book.

        A replay reports nothing, so a sandbox can never bank the same
        ``realized_pnl_usd`` twice.
        """
        from contracts.runtime.position import decision_view

        return {
            "opened": [decision_view(p.to_dict()) for p in self.opened],
            "closed": [
                {
                    "position_id": p.position_id,
                    "condition_id": p.condition_id,
                    "realized_pnl_usd": p.realized_pnl_usd,
                }
                for p in self.closed
            ],
            "adjusted": [decision_view(p.to_dict()) for p in self.adjusted],
        }


def _float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number


def _find(
    positions: list[SimulatedPosition], operation: dict[str, Any]
) -> SimulatedPosition | None:
    position_id = str(operation.get("position_id") or "").strip()
    condition_id = str(operation.get("condition_id") or "").strip().lower()
    for position in positions:
        if position_id and position.position_id == position_id:
            return position
        if condition_id and position.condition_id == condition_id:
            return position
    return None


def _book_entry(
    config: Any,
    operation: dict[str, Any],
    open_rows: list[SimulatedPosition],
    *,
    run_id: str,
    trigger_id: str,
) -> SimulatedPosition | None:
    from trading.simulation import build_position_from_decision

    condition_id = str(operation.get("condition_id") or "").strip().lower()
    entry_price = _float(operation.get("entry_price"))
    stake_usd = _float(operation.get("stake_usd"))
    if not condition_id or entry_price is None or not 0 < entry_price < 1:
        logger.warning("paper entry refused: no condition_id or entry_price in (0, 1)")
        return None
    if stake_usd is None or stake_usd <= 0:
        logger.warning("paper entry refused: stake_usd must be positive")
        return None
    # The same venue minimum a live order must clear, from the market's own terms
    # the worker stamped on this operation. None is an answer: an operation that
    # does not carry them is not booked on an assumed minimum.
    from contracts.order_minimum import min_viable_stake_usd
    side_price = round(1 - entry_price, 6) if str(operation.get("side") or "").upper() == "NO" else entry_price
    try:
        floor = min_viable_stake_usd(
            side_price,
            min_order_size=operation.get("min_order_size"),
            fee_rate=operation.get("fee_rate"),
            fee_exponent=operation.get("fee_exponent"),
        )
    except ValueError as exc:
        logger.warning("paper entry refused: no_venue_minimum: %s", exc)
        return None
    if stake_usd < float(floor):
        logger.warning("paper entry refused: below_venue_minimum: stake $%.2f at %.4f needs at least $%s", stake_usd, side_price, floor)
        return None
    if _find(open_rows, {"condition_id": condition_id}) is not None:
        return None  # already open — a replay, or the market is already held
    confidence = operation.get("confidence")
    market = {
        "conditionId": condition_id,
        "question": str(operation.get("question") or ""),
        "slug": str(operation.get("slug") or ""),
        "market_url": str(operation.get("market_url") or ""),
        "tagsList": list(operation.get("tags") or []),
        "platform": "Polymarket",
    }
    position = build_position_from_decision(
        config,
        market,
        {
            "should_enter": True,
            "side": "no" if str(operation.get("side") or "").upper() == "NO" else "yes",
            "confidence": confidence if confidence is not None else 0.6,
            "estimated_probability": operation.get("estimated_probability"),
            "entry_thesis": str(operation.get("rationale") or ""),
            "entry_conditions": [
                {"type": "trigger_wake", "summary": "event-driven"},
                *filter(None, [memory_path_condition(operation.get("memory_path"))]),
            ],
            "exit_plan": list(operation.get("exit_conditions") or []),
        },
        source_goal=str(operation.get("source_goal") or ""),
        entry_price=entry_price,
        stake_usd=stake_usd,
        entry_event_headline=str(operation.get("entry_event_headline") or ""),
    )
    if str(operation.get("position_id") or "").strip():
        position.position_id = str(operation["position_id"]).strip()
    position.trigger_id = trigger_id
    position.entry_run_id = run_id
    return position


def _book_exit(
    config: Any,
    operation: dict[str, Any],
    open_rows: list[SimulatedPosition],
    *,
    run_id: str,
) -> SimulatedPosition | None:
    from trading.simulation import close_position

    position = _find(open_rows, operation)
    if position is None:
        return None  # already closed — a replay, the owner's button, or a reload
    exit_price = _float(operation.get("exit_price"))
    if exit_price is None or not 0 <= exit_price <= 1:
        logger.warning(
            "paper exit refused position_id=%s: no YES exit_price in [0, 1]",
            position.position_id,
        )
        return None
    reason = str(operation.get("reason") or "agent_exit")
    criteria = operation.get("exit_criteria")
    if not isinstance(criteria, list) or not criteria:
        criteria = [
            {
                "type": "agent_judgement",
                "reason": reason,
                "summary": str(operation.get("rationale") or ""),
                "run_id": run_id,
            }
        ]
    close_position(
        position,
        cost_bps=exit_cost_bps(getattr(config, "scoring_policy", None), reason),
        exit_price=exit_price,
        exit_reason=reason,
        exit_criteria_met=criteria,
    )
    position.exit_run_id = run_id
    return position


def _adjust_patch(
    config: Any,
    operation: dict[str, Any],
    open_rows: list[SimulatedPosition],
    *,
    run_id: str,
    as_of: str,
) -> dict[str, Any] | None:
    position = _find(open_rows, operation)
    if position is None:
        return None
    patch: dict[str, Any] = {
        "_kind": "adjust",
        "position_id": position.position_id,
        "condition_id": position.condition_id,
        "status": "open",
        "user_id": config.user_id,
        "agent_id": config.agent_id,
    }
    # Absent means "leave the levels alone"; a list (empty or not) replaces them.
    if operation.get("exit_conditions") is not None:
        patch["exit_plan"] = list(operation.get("exit_conditions") or [])
    if operation.get("confidence") is not None:
        patch["current_conviction"] = operation["confidence"]
    thesis = str(operation.get("thesis") or operation.get("rationale") or "").strip()
    if thesis:
        patch["current_thesis"] = thesis
    stored = position.to_dict()
    if all(stored.get(k) == v for k, v in patch.items() if k in _ADJUSTABLE_FIELDS):
        return None  # changes nothing — a replay, or a restatement of the row
    events = position.revised_events(
        run_id=run_id, at=as_of, thesis=thesis, conviction=operation.get("confidence"),
        exit_plan=patch.get("exit_plan"),
    )
    if events is not None:
        patch["lifecycle_events"] = events  # the next linked reasoning version
    if thesis or operation.get("confidence") is not None:
        patch["conviction_updated_at"] = as_of
        patch["conviction_run_id"] = run_id
    return patch


def book_paper_intent(
    registry: Any,
    config: Any,
    intent: Any,
    *,
    run_id: str = "",
    trigger_id: str = "",
) -> PaperBooking:
    """Book one paper wake's operations, in order, against the stored book.

    ``enter`` opens at the YES ``entry_price`` the worker quoted; ``exit``
    closes at its YES ``exit_price``, charged by ``exit_cost_bps``; ``adjust``
    revises exit levels and conviction. Live-only kinds are ignored. Nothing
    here talks to a venue, the dispatcher or Telegram — see the caller.
    """
    from core.utc_clock import format_utc_timestamp

    context = intent.context if isinstance(intent.context, dict) else {}
    as_of = str(context.get("as_of") or "") or format_utc_timestamp()
    run_id = run_id or str(context.get("run_id") or "")
    out = PaperBooking()
    open_rows = list(
        registry.list_simulated_positions(agent_id=config.agent_id, status="open")
    )
    out.pre_snapshots = {p.position_id: p.to_dict() for p in open_rows}

    for operation in intent.operations or []:
        if not isinstance(operation, dict):
            continue
        kind = str(operation.get("kind") or "").lower()
        decision_id = str(operation.get("decision_id") or "")
        if kind == "enter":
            position = _book_entry(
                config, operation, open_rows, run_id=run_id, trigger_id=trigger_id
            )
            if position is None:
                continue
            registry.open_simulated_position(position)
            open_rows.append(position)
            out.opened.append(position)
            out.patches.append({**position.to_dict(), "_kind": "open"})
            out.events.append(
                PositionEvent(
                    position_event_id=new_id("pe"),
                    position_id=position.position_id,
                    user_id=config.user_id,
                    agent_id=config.agent_id,
                    event_type="opened",
                    trigger_id=trigger_id,
                    run_id=run_id,
                    decision_id=decision_id,
                    price=position.entry_price,
                    stake_usd=position.stake_usd,
                    conviction=position.entry_confidence,
                    created_at=as_of,
                )
            )
        elif kind == "exit":
            position = _book_exit(config, operation, open_rows, run_id=run_id)
            if position is None:
                continue
            registry.save_simulated_position(position)
            open_rows = [p for p in open_rows if p.position_id != position.position_id]
            out.closed.append(position)
            out.patches.append({**position.to_dict(), "_kind": "close"})
            out.events.append(
                PositionEvent(
                    position_event_id=new_id("pe"),
                    position_id=position.position_id,
                    user_id=config.user_id,
                    agent_id=config.agent_id,
                    event_type="closed",
                    trigger_id=trigger_id,
                    run_id=run_id,
                    decision_id=decision_id,
                    price=position.exit_price,
                    stake_usd=position.stake_usd,
                    pnl_usd=position.realized_pnl_usd,
                    pnl_pct=position.realized_pnl_pct,
                    detail={
                        "exit_kind": "resolution"
                        if position.exit_reason in RESOLUTION_REASONS
                        else "agent",
                        "reason": position.exit_reason,
                    },
                    created_at=as_of,
                )
            )
        elif kind == "adjust":
            patch = _adjust_patch(config, operation, open_rows, run_id=run_id, as_of=as_of)
            if patch is None:
                continue
            position = registry.apply_position_patch(patch)
            open_rows = [
                position if p.position_id == position.position_id else p for p in open_rows
            ]
            out.adjusted.append(position)
            out.patches.append(patch)
    return out
