"""Paper booking — opening and closing a simulated position, and what it costs.

Control plane only: ``agents.settlement`` is the one caller that books, from a
paper wake's intent or a paused agent's page reload. How a market row is read
lives in ``contracts.markets``, the position itself in
``contracts.runtime.position``.
"""
from __future__ import annotations

import time
from typing import Any

from agents.config import AgentConfig
from contracts.markets import resolution_exit, simulate_pnl
from contracts.runtime.position import DEFAULT_STAKE_USD, SimulatedPosition


def _now_ms() -> int:
    return int(time.time() * 1000)


def default_exit_plan(
    entry_price: float,
    *,
    side: str = "yes",
) -> list[dict[str, Any]]:
    """Conservative exits expressed in the entered outcome's price.

    ``entry_price`` remains the persisted YES price for compatibility. For NO
    positions, thresholds are based on ``1 - entry_price`` so take-profit and
    stop-loss retain their usual directions.

    NOTE: no production caller. Entries carry the agent's own
    ``exit_conditions`` (or none at all — see the worker's
    ``orchestrator.loop.vetoes.bound_exit_conditions``), so this survives as a test fixture
    and as the worked example ``prompts.py`` cites for the side-relative
    threshold convention.
    """
    side_norm = "no" if str(side or "").strip().lower() == "no" else "yes"
    entry_side_price = 1.0 - entry_price if side_norm == "no" else entry_price
    outcome = side_norm.upper()
    return [
        {
            "type": "take_profit",
            "threshold": min(round(entry_side_price + 0.15, 4), 0.95),
            "description": f"Take profit after a 15pt {outcome} move",
        },
        {
            "type": "stop_loss",
            "threshold": max(round(entry_side_price - 0.12, 4), 0.05),
            "description": f"Stop if {outcome} falls 12pts against entry",
        },
        {
            "type": "market_closed",
            "description": "Exit when the market resolves",
        },
    ]


def build_position_from_decision(
    config: AgentConfig,
    market: dict[str, Any],
    decision: dict[str, Any],
    *,
    source_goal: str,
    entry_price: float,
    stake_usd: float | None = None,
    entry_event_headline: str = "",
) -> SimulatedPosition:
    side_raw = str(decision.get("side") or "yes").strip().lower()
    side = "no" if side_raw == "no" else "yes"
    # No fallback to a fixed plan here: an entry with no exit_plan is a real
    # decision (the agent is confident and rides to resolution), not a gap to
    # patch. evaluate_exit handles an empty list fine — nothing but
    # market resolution closes the position.
    exit_plan = decision.get("exit_plan")
    exit_plan = list(exit_plan) if isinstance(exit_plan, list) else []
    conditions = decision.get("entry_conditions")
    if not isinstance(conditions, list):
        conditions = []
    resolved_stake = float(stake_usd) if stake_usd is not None else DEFAULT_STAKE_USD
    if resolved_stake <= 0:
        resolved_stake = DEFAULT_STAKE_USD
    raw_tags = market.get("tagsList")
    tags = [str(t).strip() for t in raw_tags if str(t or "").strip()] if isinstance(raw_tags, list) else []
    return SimulatedPosition(
        user_id=config.user_id,
        agent_id=config.agent_id,
        condition_id=str(
            market.get("conditionId") or market.get("condition_id") or ""
        ).strip().lower(),
        title=str(market.get("question") or market.get("title") or ""),
        slug=str(market.get("slug") or ""),
        market_url=str(market.get("market_url") or market.get("url") or "").strip()
        or None,
        platform=str(market.get("platform") or "Polymarket"),
        side=side,
        stake_usd=resolved_stake,
        entry_price=entry_price,
        entry_thesis=str(decision.get("entry_thesis") or "").strip(),
        entry_event_headline=str(entry_event_headline or "").strip()[:500],
        entry_conditions=conditions,
        exit_plan=exit_plan,
        source_goal=source_goal,
        last_mark_price=entry_price,
        last_checked_at=_now_ms(),
        entry_estimated_probability=decision.get("estimated_probability"),
        entry_confidence=decision.get("confidence"),
        current_conviction=decision.get("confidence"),
        current_thesis=str(decision.get("entry_thesis") or "").strip(),
        tags=tags,
    )


def evaluate_exit(
    position: SimulatedPosition,
    snapshot: dict[str, Any],
    *,
    market_closed: bool,
) -> tuple[bool, str, list[dict[str, Any]], float | None]:
    """Return (should_exit, reason, criteria_met, exit_price).

    Only market resolution closes a position mechanically. ``position.exit_plan``
    (take_profit / stop_loss / a description) is advisory — the agent's own
    stated levels for when it would judge its thesis proven right or wrong,
    surfaced back to it on every wake (see ``prompts.open_book_block``), not an
    order sitting on the book. Nothing here checks price against it; closing
    on it, if the agent chooses to, goes through the same judgement path
    (``kept_exits``) as any other close.
    """
    del position  # a resolution is a fact about the market, not the position
    resolved = resolution_exit(snapshot, market_closed=market_closed)
    if resolved is None:
        return False, "", [], None
    reason, exit_price, criteria = resolved
    return True, reason, criteria, exit_price


def close_position(
    position: SimulatedPosition,
    *,
    exit_price: float,
    exit_reason: str,
    exit_criteria_met: list[dict[str, Any]],
    cost_bps: int = 0,
) -> SimulatedPosition:
    """Book a close, optionally charging simulated execution cost.

    ``cost_bps`` is basis points of the staked notional, and it defaults to
    zero so a caller has to opt in. That default is doing real work: there are
    several call sites and the LIVE ones (``trading.settlement.book_live_exit``
    and ``agents.wallet_reconcile``) book a real fill that already
    contains real slippage and real fees. Charging a model on top would book a
    cost that was already paid. Passing the cost in explicitly, rather than
    branching on ``exit_reason`` here, is what keeps that safe as call sites are
    added — the reason vocabulary now spans ``market_closed``, ``resolution``,
    ``live_exit``, ``agent_exit``, ``manual_close`` and the six agent-facing
    EXIT_REASONS, and
    matching on strings would silently start charging a new one.

    Paper resolution should pass roughly half a round trip: the position was
    bought, but it was never sold — it settled.
    """
    pnl_usd, pnl_pct = simulate_pnl(
        side=position.side,
        entry_price=float(position.entry_price or 0),
        exit_price=exit_price,
        stake_usd=position.stake_usd,
    )
    if cost_bps:
        stake = max(0.0, float(position.stake_usd or 0.0))
        cost = stake * (max(0, int(cost_bps)) / 10_000.0)
        if cost:
            pnl_usd = round(pnl_usd - cost, 4)
            pnl_pct = round((pnl_usd / stake) * 100.0, 2) if stake > 0 else pnl_pct
    position.status = "closed"
    position.exit_price = exit_price
    position.exit_at = _now_ms()
    position.exit_reason = exit_reason
    position.exit_criteria_met = exit_criteria_met
    position.realized_pnl_usd = pnl_usd
    position.realized_pnl_pct = pnl_pct
    position.last_mark_price = exit_price
    position.last_checked_at = position.exit_at
    return position
