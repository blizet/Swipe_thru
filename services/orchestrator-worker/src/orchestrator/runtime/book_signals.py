"""Book signals — what the reserved book worker notices before the agent is asked.

Runs at the start of every book wake. It prices the whole book and flags two
facts, and books neither of them:

- a held market has resolved (both modes) — the YES resolution price;
- a live position's own ``stop_loss`` is hit — a stop cannot rest on the
  exchange's book, so this is where it fires.

The control plane turns each signal into money (``agents.settlement``): paper
resolutions are flushed straight after this runs, live signals ride the wake's
execution intent. Nothing here computes a cost or a realized P&L, and nothing
here releases capital — a book wake never enters, so it has nothing to spend it
on. Paper take-profit/stop-loss stay the agent's call, and live take-profit
rests on the exchange as a SELL the control plane placed.

A paused agent gets no book wakes. Its positions are settled by the control
plane when its page is opened (``agents.wallet_reconcile``), not here.

The whole book is priced every wake, uncapped — ``market_fetcher`` batches the
fetch through ``get_market_snapshots`` (chunked 50 condition_ids per request
server-side; see ``vendors.predexon.tools.get_market_snapshots``), so pricing the full
book costs a handful of requests regardless of its size, not one per position.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from contracts.markets import (
    cancellation_exit,
    crossed_exit_level,
    is_market_cancelled,
    is_market_resolved,
    primary_price,
    resolution_exit,
)
from contracts.runtime.position import SimulatedPosition

if TYPE_CHECKING:
    from orchestrator.loop.state import WakeState

logger = logging.getLogger(__name__)

# A mark newer than this is good enough; do not spend a call refreshing it.
MARK_FRESHNESS_MS = 15 * 60 * 1000
_SNAPSHOTS_TOOL = "get_market_snapshots"
_FETCH_TIMEOUT_S = 25.0


@dataclass(frozen=True)
class ExitSignal:
    """One exit the book worker found, not one the agent chose.

    ``exit_price`` is YES-denominated: the resolution price for a resolved
    market, or the price that tripped a stop.
    """

    position_id: str
    condition_id: str
    reason: str
    exit_price: float
    criteria: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class BookSignals:
    """What this wake's book check found."""

    resolved: list[ExitSignal] = field(default_factory=list)
    # Live positions at or past their own stop_loss. The control plane sells
    # them from this wake's execution intent.
    stopped: list[ExitSignal] = field(default_factory=list)
    marks: dict[str, float] = field(default_factory=dict)
    snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    checked: int = 0
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def signals(self) -> list[ExitSignal]:
        return [*self.resolved, *self.stopped]

    @property
    def position_ids(self) -> set[str]:
        return {s.position_id for s in self.signals if s.position_id}

    @property
    def condition_ids(self) -> set[str]:
        return {s.condition_id.lower() for s in self.signals if s.condition_id}


def _ms(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def select_positions_to_check(
    positions: list[dict[str, Any]],
    *,
    now_ms: int,
    freshness_ms: int = MARK_FRESHNESS_MS,
    already_priced: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Which positions are worth spending a price lookup on this wake.

    Every open, non-fresh position not already priced this wake for free —
    uncapped. A bulk fetch prices the whole book in a bounded number of
    chunked requests regardless of book size (see ``market_fetcher``), so
    there is no longer a reason to ration which positions get checked.
    """
    priced = already_priced or set()
    out: list[dict[str, Any]] = []
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "open").strip().lower() != "open":
            continue
        cid = str(row.get("condition_id") or "").strip().lower()
        if cid and cid in priced:
            continue
        checked_at = _ms(row.get("last_checked_at"))
        if checked_at and (now_ms - checked_at) < freshness_ms:
            continue
        out.append(row)
    return out


#: The exit levels this worker enforces on a live position. A stop always: no
#: exchange rests one. A take-profit is a resting SELL the control plane places,
#: so it is not checked here.
LIVE_EXIT_KINDS: tuple[str, ...] = ("stop_loss",)


def resolution_signal(
    position: SimulatedPosition, market_row: dict[str, Any]
) -> ExitSignal | None:
    """The resolution this row proves, or None. Pure — no I/O, no clock.

    None when the market is still live, or when it is over but its outcome is
    unreadable: a guessed settlement price would become a permanent P&L. A
    cancelled market closes at the position's entry price (a refund).
    """
    cancelled = cancellation_exit(market_row, entry_price=position.entry_price)
    if cancelled is not None:
        reason, exit_price, criteria = cancelled
        return ExitSignal(
            position_id=str(position.position_id or ""),
            condition_id=str(position.condition_id or "").lower(),
            reason=reason,
            exit_price=float(exit_price),
            criteria=list(criteria),
        )
    resolved = resolution_exit(market_row, market_closed=is_market_resolved(market_row))
    if resolved is None:
        return None
    reason, exit_price, criteria = resolved
    return ExitSignal(
        position_id=str(position.position_id or ""),
        condition_id=str(position.condition_id or "").lower(),
        reason=reason,
        exit_price=float(exit_price),
        criteria=list(criteria),
    )


async def detect_exits(
    *,
    positions: list[dict[str, Any]],
    fetch_markets: Any,
    now_ms: int,
    known_markets: dict[str, dict[str, Any]] | None = None,
    freshness_ms: int = MARK_FRESHNESS_MS,
    detect_stops: bool = False,
) -> BookSignals:
    """Mark the book to market and flag what resolved and, live, what stopped.

    ``fetch_markets`` is injected so the core stays testable: it takes the
    full list of condition_ids to check in ONE call and returns
    ``{condition_id: market_row}`` for however many it could read — a
    condition_id absent from the result means no mark. ``freshness_ms``
    defaults to the module constant but is an override point — see
    ``check_book``, which reads an agent's own
    ``ScoringPolicy.mark_freshness_ms`` when set.
    """
    out = BookSignals()
    known = {k.lower(): v for k, v in (known_markets or {}).items()}

    free_rows: dict[str, dict[str, Any]] = {}
    for row in positions or []:
        cid = str(row.get("condition_id") or "").strip().lower()
        if cid and cid in known:
            free_rows[cid] = known[cid]

    to_fetch = select_positions_to_check(
        positions,
        now_ms=now_ms,
        freshness_ms=freshness_ms,
        already_priced=set(free_rows),
    )

    fetched: dict[str, dict[str, Any]] = {}
    if to_fetch:
        cids = [str(r.get("condition_id") or "").strip().lower() for r in to_fetch]
        try:
            result = await asyncio.wait_for(fetch_markets(cids), timeout=_FETCH_TIMEOUT_S)
            if isinstance(result, dict):
                fetched = result
        except asyncio.TimeoutError:
            out.errors["book"] = "timed out fetching marks"
        except Exception as exc:  # noqa: BLE001 — a bad fetch must not kill the wake
            out.errors["book"] = str(exc)

    rows = {**free_rows, **fetched}
    out.snapshots = dict(fetched)
    out.checked = len(rows)

    for row in positions or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "open").strip().lower() != "open":
            continue
        cid = str(row.get("condition_id") or "").strip().lower()
        market_row = rows.get(cid)
        if market_row is None:
            continue
        price = primary_price(market_row)
        if price is not None:
            out.marks[cid] = price
        try:
            position = SimulatedPosition.from_dict(row)
        except Exception as exc:  # noqa: BLE001 — a bad row must not kill the wake
            out.errors[cid or "?"] = f"unreadable position: {exc}"
            continue
        resolved = resolution_signal(position, market_row)
        if resolved is not None:
            out.resolved.append(resolved)
        elif is_market_resolved(market_row) or is_market_cancelled(market_row):
            # Over, outcome not posted: the quote is a last trade no stop could
            # fill at. The position waits for its resolution.
            continue
        elif detect_stops and price is not None and (
            stop := crossed_exit_level(
                position.exit_plan, side=position.side, yes_price=price, kinds=LIVE_EXIT_KINDS
            )
        ):
            out.stopped.append(
                ExitSignal(
                    position_id=str(position.position_id or ""),
                    condition_id=cid,
                    reason=stop[0],
                    exit_price=price,
                    criteria=[
                        {
                            "type": stop[0],
                            "summary": "Stop-loss hit",
                            "threshold": stop[1],
                            "exit_price": price,
                        }
                    ],
                )
            )

    if out.resolved or out.stopped:
        logger.info(
            "book signals resolved=%s stopped=%s", len(out.resolved), len(out.stopped)
        )
    return out


def market_fetcher(state: WakeState) -> Any:
    """A ``fetch_markets`` (bulk) bound to this wake's MCP credentials.

    One ``get_market_snapshots`` call (chunked 50 ids per request
    server-side) instead of one ``get_market_snapshot`` call per position —
    see ``vendors.predexon.tools.get_market_snapshots``. Server-only: minted into this
    wake's capability token unconditionally (see the sandbox worker's
    ``_ensure_capability_token``), never through the agent's own
    ``tool_catalog``.
    """
    from unified_mcp.client import call_agent_tool

    async def _fetch(condition_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not condition_ids:
            return {}
        started = time.perf_counter()
        result = await call_agent_tool(
            _SNAPSHOTS_TOOL,
            {"condition_ids": condition_ids},
            settings=state.settings,
            agent_id=getattr(state.config, "agent_id", ""),
            capability_token=state.capability_token,
        )
        # The book check makes a real provider call on every book wake, and it
        # never entered the tool trail — so it was invisible to the audit AND to
        # the meter, which prices from that trail. Record it like any other.
        trail = state.trails.tool_trail
        if isinstance(trail, list):
            ok = isinstance(result, dict) and bool(result.get("success"))
            trail.append(
                {
                    "round": 0,
                    "pass": 0,
                    "launched_pass": 0,
                    "tool": _SNAPSHOTS_TOOL,
                    "arguments": {"condition_ids": list(condition_ids)},
                    "success": ok,
                    "error": None
                    if ok
                    else str((result or {}).get("error") or "book snapshot failed"),
                    "skip_reason": "",
                    "status": "completed" if ok else "failed",
                    "latency_ms": round((time.perf_counter() - started) * 1000, 3),
                    "resource_usage": (result or {}).get("resource_usage")
                    if isinstance((result or {}).get("resource_usage"), dict)
                    else {},
                    "created_at": "",
                    "evidence_id": "",
                    "evidence_class": "settlement",
                    "condition_ids": list(condition_ids),
                    "fingerprint": "",
                    "result_full": "",
                    "result_preview": "",
                }
            )
        if not isinstance(result, dict) or not result.get("success"):
            return {}
        data = result.get("data")
        if not isinstance(data, dict):
            return {}
        markets = data.get("markets")
        errors = data.get("errors")
        if isinstance(errors, dict) and errors:
            logger.warning(
                "book bulk fetch could not read %d market(s): %s",
                len(errors),
                sorted(errors)[:10],
            )
        return markets if isinstance(markets, dict) else {}

    return _fetch


async def check_book(state: WakeState) -> BookSignals:
    """Check the book before the loop runs, then hand the signals to the wake.

    Order matters. Doing this first means the book the agent is shown carries
    this wake's prices, and a position that resolved or stopped is gone from
    that book, so the agent cannot propose closing something already leaving.

    Never raises. A failed check is a worse book, not a dead wake.
    """
    out = BookSignals()
    if not state.book.positions:
        return out
    if not state.monitor_results:
        return out

    from contracts.agent.config import normalize_trading_mode

    live = normalize_trading_mode(getattr(state.config, "trading_mode", "paper")) == "live"
    policy = getattr(state.config, "scoring_policy", None)
    freshness_ms = int(getattr(policy, "mark_freshness_ms", None) or MARK_FRESHNESS_MS)

    now_ms = int(time.time() * 1000)
    try:
        out = await detect_exits(
            positions=state.book.positions,
            fetch_markets=market_fetcher(state),
            now_ms=now_ms,
            known_markets=state.markets.rows,
            freshness_ms=freshness_ms,
            detect_stops=live,
        )
    except Exception as exc:  # noqa: BLE001 — never kill a wake over a price fetch
        logger.warning(
            "book check failed agent_id=%s: %s", getattr(state.config, "agent_id", ""), exc
        )
        return BookSignals(errors={"book": str(exc)})

    apply_to_state(state, out)
    return out


def apply_to_state(state: WakeState, signals: BookSignals) -> None:
    """Fold the book check into the wake before anything reads it."""
    from orchestrator.loop import toolplan

    state.book.signals = signals
    state.book.marks.update(signals.marks)

    # Ground the markets the check fetched, so the agent may research a
    # position it holds. Without this, get_market_snapshot on a held market is
    # dropped as ungrounded — the identifier never came back from a tool.
    for cid, row in signals.snapshots.items():
        state.markets.rows.setdefault(cid, row)
        # ``salient`` is the shape register_ids actually walks — a top-level
        # "markets" key is ignored, which would drop the slug.
        toolplan.register_ids(
            state.trails.id_registry, {"condition_ids": [cid], "salient": {"markets": [row]}}
        )

    # Resolved and stopped positions leave this wake's book: each is already
    # on its way to the control plane. The agent must not close or revise it a
    # second time — an exit on a row it no longer holds is vetoed.
    gone_ids = signals.position_ids
    gone_cids = signals.condition_ids
    if gone_ids or gone_cids:
        state.book.positions = [
            p
            for p in state.book.positions
            if str(p.get("position_id") or "") not in gone_ids
            and str(p.get("condition_id") or "").lower() not in gone_cids
        ]
