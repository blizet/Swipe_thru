"""What an agent can actually spend.

Paper capital is **derived, never stored as a counter**. Three numbers come
straight off the position rows:

    equity    = starting_capital + min(0, Σ realized_pnl_usd)   (status='closed')
    committed = Σ stake_usd                             (status='open')
    available = equity - committed                      (floored at 0)

``equity`` is the agent's capital limit, so banked profit never raises it: only
net losses move it, and it never exceeds the starting capital.

There is deliberately no balance column anywhere. A decrementing counter would
drift here for reasons that are all real in this codebase: positions and runs
are written through two independent PostgREST clients with no transaction
between them; run persistence is fire-and-forget; the patch loop in the API
swallows exceptions, so partial application is a normal outcome; and the
sandbox's persist outbox **replays payloads on delivery failure**, making every
write at-least-once. Re-deriving from stored values is idempotent under all of
that — ``realized_pnl_usd`` is a value, not a delta, so applying the same close
patch three times yields the same equity.

Equity excludes unrealized P&L on purpose. Marking to market into the sizing
base would make stake size depend on whether a price fetch happened to succeed
this wake, which is not something that belongs in an audit trail. Unrealized
stays a display number.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from contracts.agent.scoring_policy import capital_limit_usd

logger = logging.getLogger(__name__)

# Statuses that carry money. ``agent_markets`` also holds 'watching' rows — a
# watchlist entry with stake_usd defaulted to 0 — which must never be counted.
_OPEN = "open"
_CLOSED = "closed"


def _f(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out and out not in (float("inf"), float("-inf")) else default


def _field(row: Any, name: str) -> Any:
    """Read a field off either a ``SimulatedPosition`` or a plain dict."""
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def _status(row: Any) -> str:
    return str(_field(row, "status") or "").strip().lower()


@dataclass(frozen=True)
class Bankroll:
    """One agent's paper capital at a point in time. Immutable by design."""

    starting_capital_usd: float
    realized_pnl_usd: float = 0.0
    committed_usd: float = 0.0
    open_positions: int = 0
    closed_positions: int = 0

    @property
    def equity_usd(self) -> float:
        """The capital limit: starting capital, less net losses. Never above it."""
        return capital_limit_usd(self.starting_capital_usd, self.realized_pnl_usd)

    @property
    def available_usd(self) -> float:
        """Uncommitted cash. Floored at zero — you cannot spend a deficit."""
        return round(max(0.0, self.equity_usd - self.committed_usd), 2)

    def spend(self, amount: float) -> "Bankroll":
        """A copy with ``amount`` moved from available into committed.

        Used to allocate several entries in one wake without letting them
        collectively overspend.
        """
        return Bankroll(
            starting_capital_usd=self.starting_capital_usd,
            realized_pnl_usd=self.realized_pnl_usd,
            committed_usd=round(self.committed_usd + max(0.0, _f(amount)), 2),
            open_positions=self.open_positions,
            closed_positions=self.closed_positions,
        )

    def to_dict(self) -> dict[str, Any]:
        """Wire format for the sandbox ``/state`` push. Derived values included
        so a reader that never imports this module still sees them."""
        return {
            "starting_capital_usd": self.starting_capital_usd,
            "realized_pnl_usd": self.realized_pnl_usd,
            "committed_usd": self.committed_usd,
            "open_positions": self.open_positions,
            "closed_positions": self.closed_positions,
            "equity_usd": self.equity_usd,
            "available_usd": self.available_usd,
        }

    @classmethod
    def from_dict(cls, raw: Any, *, starting_capital_usd: float | None = None) -> "Bankroll":
        raw = raw if isinstance(raw, dict) else {}
        start = (
            _f(starting_capital_usd)
            if starting_capital_usd is not None
            else _f(raw.get("starting_capital_usd"))
        )
        return cls(
            starting_capital_usd=start,
            realized_pnl_usd=_f(raw.get("realized_pnl_usd")),
            committed_usd=_f(raw.get("committed_usd")),
            open_positions=int(_f(raw.get("open_positions"))),
            closed_positions=int(_f(raw.get("closed_positions"))),
        )


def from_positions(starting_capital_usd: float, positions: Any) -> Bankroll:
    """Derive from a full position list — ``SimulatedPosition`` or dicts.

    Anything that is not exactly open or closed is ignored, so watchlist rows
    never masquerade as committed capital.
    """
    committed = 0.0
    realized = 0.0
    open_count = 0
    closed_count = 0
    for row in positions or []:
        status = _status(row)
        if status == _OPEN:
            committed += max(0.0, _f(_field(row, "stake_usd")))
            open_count += 1
        elif status == _CLOSED:
            realized += _f(_field(row, "realized_pnl_usd"))
            closed_count += 1
    return Bankroll(
        starting_capital_usd=_f(starting_capital_usd),
        realized_pnl_usd=round(realized, 4),
        committed_usd=round(committed, 2),
        open_positions=open_count,
        closed_positions=closed_count,
    )


def from_snapshot(
    starting_capital_usd: float,
    open_positions: Any,
    *,
    realized_pnl_usd: float = 0.0,
    closed_positions: int = 0,
) -> Bankroll:
    """Derive when only the open positions are in hand.

    This is the sandbox's situation: it holds a live open-position list pushed
    from the control plane, plus the realized totals that rode along with it.
    """
    committed = 0.0
    open_count = 0
    for row in open_positions or []:
        if _status(row) not in ("", _OPEN):
            continue
        committed += max(0.0, _f(_field(row, "stake_usd")))
        open_count += 1
    return Bankroll(
        starting_capital_usd=_f(starting_capital_usd),
        realized_pnl_usd=_f(realized_pnl_usd),
        committed_usd=round(committed, 2),
        open_positions=open_count,
        closed_positions=int(_f(closed_positions)),
    )


def load_bankroll(
    registry: Any, config: Any, *, open_positions: Any = None
) -> Bankroll:
    """The one I/O path. Never raises — a lookup failure must not kill a wake.

    Pass ``open_positions`` when the caller already has them; the wake path
    fetches them for the vetoes anyway, and re-reading the same rows here would
    be a second round trip for data already in hand.

    On failure it falls back to starting capital with nothing committed. That is
    optimistic, but the alternative is an agent that stops trading because one
    read blipped, and the sandbox path re-reads under the commit lock before
    anything is written.
    """
    from contracts.agent.scoring_policy import starting_capital_for

    start = starting_capital_for(config)
    agent_id = str(getattr(config, "agent_id", "") or "")
    try:
        rows = (
            open_positions
            if open_positions is not None
            else registry.list_simulated_positions(agent_id=agent_id, status="open")
        )
        summary = registry.realized_summary(agent_id=agent_id)
    except Exception as exc:  # noqa: BLE001 — a read failure must not kill the wake
        logger.warning("bankroll lookup failed agent_id=%s: %s", agent_id, exc)
        return from_snapshot(start, open_positions or [])
    return from_snapshot(
        start,
        rows,
        realized_pnl_usd=_f((summary or {}).get("realized_pnl_usd")),
        closed_positions=int(_f((summary or {}).get("closed_positions"))),
    )
