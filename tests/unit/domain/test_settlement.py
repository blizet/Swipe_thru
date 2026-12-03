"""Book signals — what the book worker notices, and that it never books it."""
from __future__ import annotations

import asyncio

import pytest

from orchestrator.runtime.book_signals import detect_exits, resolution_signal
from contracts.runtime.position import SimulatedPosition
from trading.simulation import default_exit_plan

NOW_MS = 1_800_000_000_000


def position(
    *,
    position_id="sim-1",
    condition_id="0x1",
    side="yes",
    entry=0.30,
    stake=200.0,
    last_checked_at=0,
) -> SimulatedPosition:
    return SimulatedPosition(
        position_id=position_id,
        user_id="u1",
        agent_id="agent-1",
        condition_id=condition_id,
        title="Will X?",
        side=side,
        stake_usd=stake,
        entry_price=entry,
        exit_plan=default_exit_plan(entry, side=side),
        last_mark_price=entry,
        last_checked_at=last_checked_at,
    )


def market(*, condition_id="0x1", price=0.30, closed=False) -> dict:
    return {
        "conditionId": condition_id,
        "slug": f"slug-{condition_id}",
        "question": "Will X?",
        "outcomes": ["Yes", "No"],
        "outcomePrices": [price, round(1.0 - price, 4)],
        "closed": closed,
    }


def resolved_market(*, outcome: str, condition_id="0x1") -> dict:
    yes = 1.0 if outcome.lower() == "yes" else 0.0
    return {
        "conditionId": condition_id,
        "slug": f"slug-{condition_id}",
        "question": "Will X?",
        "outcomes": ["Yes", "No"],
        "outcomePrices": [yes, 1.0 - yes],
        "status": "resolved",
        "closed": False,
    }


def fetcher(rows: dict):
    async def _fetch(condition_ids: list[str]) -> dict:
        return {cid: rows[cid] for cid in condition_ids if cid in rows}

    return _fetch


def test_exit_plan_no_longer_fires_mechanically() -> None:
    rows = [position(entry=0.30).to_dict()]
    out = asyncio.run(
        detect_exits(positions=rows, fetch_markets=fetcher({"0x1": market(price=0.50)}), now_ms=NOW_MS)
    )
    assert out.signals == []
    assert out.marks["0x1"] == pytest.approx(0.50)


def test_a_position_with_no_price_is_never_resolved() -> None:
    assert resolution_signal(position(), {"conditionId": "0x1"}) is None


def test_a_closed_market_with_an_unreadable_outcome_is_never_resolved() -> None:
    """A guessed settlement price would become a permanent P&L."""
    row = {"conditionId": "0x1", "closed": True, "status": "resolved"}
    assert resolution_signal(position(), row) is None


@pytest.mark.parametrize("resolution", ["yes", "no"])
@pytest.mark.parametrize("side", ["yes", "no"])
def test_a_resolution_signal_carries_the_yes_price_whatever_side_is_held(
    side: str, resolution: str
) -> None:
    signal = resolution_signal(
        position(side=side), resolved_market(outcome=resolution)
    )
    assert signal.reason == "market_closed"
    assert signal.exit_price == (1.0 if resolution == "yes" else 0.0)


def test_a_resolution_signal_leaves_the_position_money_untouched() -> None:
    """The book worker notices a resolution; the control plane books it."""
    held = position(side="yes", entry=0.30, stake=200.0)
    signal = resolution_signal(held, resolved_market(outcome="yes"))
    assert signal.exit_price == 1.0
    assert held.status == "open"
    assert held.realized_pnl_usd is None
    assert held.stake_usd == 200.0


@pytest.mark.parametrize("price", [0.333, 0.9825, 0.005])
def test_a_market_past_its_end_date_but_still_trading_is_not_resolved(price: float) -> None:
    """The wrong behaviour: a passed endDate read as a resolution. The Nov 22
    ceasefire market kept trading for its 14-day window, and the position was
    closed at the live quote. A quote near 0 or 1 is not a settlement either."""
    row = {**market(price=price), "status": "open", "endDate": "2020-01-01T00:00:00Z"}
    out = asyncio.run(
        detect_exits(
            positions=[position().to_dict()],
            fetch_markets=fetcher({"0x1": row}),
            now_ms=NOW_MS,
        )
    )
    assert out.resolved == []
    assert out.marks["0x1"] == pytest.approx(price)


@pytest.mark.parametrize("yes", [1.0, 0.0])
def test_an_open_market_printing_exactly_one_or_zero_is_not_a_settlement(yes: float) -> None:
    """A live book that emptied prints exactly 0/1 too. Only the provider's own
    ``closed`` status settles a position, never the price alone."""
    row = {
        **market(),
        "status": "open",
        "endDate": "2020-01-01T00:00:00Z",
        "outcomePrices": [yes, 1.0 - yes],
    }
    assert resolution_signal(position(), row) is None


@pytest.mark.parametrize("price", [0.62, 0.50, 0.97])
def test_a_closed_market_with_a_mid_range_quote_waits_for_its_outcome(price: float) -> None:
    """Closed with the outcome not posted yet: the quote is a last trade, not a
    settlement. Booking it would fix a wrong realized P&L for good."""
    assert resolution_signal(position(), market(price=price, closed=True)) is None
    out = asyncio.run(
        detect_exits(
            positions=[position().to_dict()],
            fetch_markets=fetcher({"0x1": market(price=price, closed=True)}),
            now_ms=NOW_MS,
        )
    )
    assert out.resolved == []
    assert out.marks["0x1"] == pytest.approx(price)


@pytest.mark.parametrize(("price", "settles"), [(0.99, 1.0), (0.01, 0.0)])
def test_a_closed_market_quoting_near_an_extreme_settles_at_it(price: float, settles: float) -> None:
    signal = resolution_signal(position(), market(price=price, closed=True))
    assert (signal.reason, signal.exit_price) == ("market_closed", settles)


def test_expiry_is_read_from_the_end_date_and_never_means_resolved() -> None:
    from contracts.markets import is_market_expired, is_market_resolved, market_end_ms

    row = {"endDate": "2026-11-22T20:29:00Z", "status": "open"}
    end = market_end_ms(row)
    assert end == 1_795_379_340_000
    assert not is_market_expired(row, end - 1)
    assert is_market_expired(row, end)
    assert not is_market_resolved(row)
    assert market_end_ms({"endDate": "soon"}) is None
    assert market_end_ms({}) is None
    assert not is_market_expired({}, NOW_MS)


def test_days_past_end_counts_from_the_end_date() -> None:
    from agents.settlement import days_past_end

    end = 1_795_379_340_000
    row = {"endDate": "2026-11-22T20:29:00Z"}
    assert days_past_end(row, end - 1) is None
    assert days_past_end(row, end + 3 * 86_400_000) == pytest.approx(3.0)
    assert days_past_end({"endDate": ""}, end) is None


def test_a_market_resolved_before_its_end_date_is_resolved() -> None:
    row = {**resolved_market(outcome="no"), "endDate": "2099-01-01T00:00:00Z"}
    out = asyncio.run(
        detect_exits(
            positions=[position().to_dict()],
            fetch_markets=fetcher({"0x1": row}),
            now_ms=NOW_MS,
        )
    )
    assert [s.exit_price for s in out.resolved] == [0.0]


def test_the_check_flags_what_resolved_and_reports_the_marks() -> None:
    rows = [position(position_id="sim-1", condition_id="0x1").to_dict()]
    out = asyncio.run(
        detect_exits(
            positions=rows,
            fetch_markets=fetcher({"0x1": market(price=0.99, closed=True)}),
            now_ms=NOW_MS,
        )
    )
    assert [s.position_id for s in out.resolved] == ["sim-1"]
    assert out.condition_ids == {"0x1"}
    assert out.marks["0x1"] == pytest.approx(0.99)
    assert [s.exit_price for s in out.resolved] == [1.0]


def test_one_unfetchable_market_does_not_stop_the_others() -> None:
    rows = [
        position(position_id="sim-1", condition_id="0x1").to_dict(),
        position(position_id="sim-2", condition_id="0x2").to_dict(),
    ]

    async def _fetch(cids):
        return {"0x2": market(condition_id="0x2", price=0.99, closed=True)}

    out = asyncio.run(detect_exits(positions=rows, fetch_markets=_fetch, now_ms=NOW_MS))
    assert out.position_ids == {"sim-2"}


def test_a_whole_fetch_failure_is_reported_and_flags_nothing() -> None:
    rows = [position(condition_id="0x1").to_dict()]

    async def _fetch(cids):
        raise RuntimeError("upstream is down")

    out = asyncio.run(detect_exits(positions=rows, fetch_markets=_fetch, now_ms=NOW_MS))
    assert out.signals == []
    assert "book" in out.errors


def test_a_live_stop_is_flagged_at_or_below_its_level() -> None:
    """Only with detect_stops: held-side price <= stop_loss lands in ``stopped``."""

    def held(position_id: str, condition_id: str, side: str) -> dict:
        row = position(position_id=position_id, condition_id=condition_id, side=side)
        row.exit_plan = [{"type": "stop_loss", "threshold": 0.25}]
        return row.to_dict()

    rows = [held("sim-1", "0x1", "yes"), held("sim-2", "0x2", "yes"), held("sim-3", "0x3", "no")]
    prices = fetcher(
        {
            "0x1": market(condition_id="0x1", price=0.25),  # YES held at its stop
            "0x2": market(condition_id="0x2", price=0.26),  # YES held just above it
            "0x3": market(condition_id="0x3", price=0.80),  # NO held at 0.20
        }
    )
    live = asyncio.run(
        detect_exits(positions=rows, fetch_markets=prices, now_ms=NOW_MS, detect_stops=True)
    )
    assert {s.position_id for s in live.stopped} == {"sim-1", "sim-3"}
    assert all(s.reason == "stop_loss" for s in live.stopped)
    assert live.resolved == []

    paper = asyncio.run(detect_exits(positions=rows, fetch_markets=prices, now_ms=NOW_MS))
    assert paper.stopped == []


@pytest.mark.parametrize("over", [{"closed": True}, {"status": "resolved"}, {"status": "cancelled"}])
def test_a_stop_is_never_read_from_the_last_trade_of_a_market_that_is_over(over: dict) -> None:
    """Closed with its outcome not posted: the position waits for a resolution
    that may go the other way, on paper and live."""
    from agents.settlement import level_crossed

    held = position(position_id="sim-1", condition_id="0x1", side="yes")
    held.exit_plan = [{"type": "stop_loss", "threshold": 0.35}]
    trading = market(condition_id="0x1", price=0.32)
    ended = {**trading, **over}
    assert level_crossed(held, trading) is not None
    assert level_crossed(held, ended) is None

    # A cancelled row with no entry price to refund has nothing else to read.
    unpriced = {**held.to_dict(), "entry_price": 0.0}
    live = asyncio.run(
        detect_exits(
            positions=[unpriced], fetch_markets=fetcher({"0x1": ended}), now_ms=NOW_MS, detect_stops=True
        )
    )
    assert live.signals == []


def test_an_acknowledgement_does_not_count_requested_shares_as_inventory() -> None:
    from decimal import Decimal
    from trading.domain.models import OrderRecord
    from trading.live import _apply_fill

    held = position(entry=0.15, stake=2)
    record = OrderRecord(id='r1', token_id='t1', side='BUY', size=Decimal('13.33'), correlation_id='c1')
    status = _apply_fill(held, record, requested=Decimal('13.33'))
    assert (status, held.shares) == ('pending', 0.0)


def test_a_partial_entry_does_not_keep_the_requested_stake() -> None:
    from decimal import Decimal
    from trading.domain.models import OrderRecord
    from trading.live import _apply_fill, _record_entry_fill

    held = position(side='no', entry=0.6, stake=40)
    record = OrderRecord(id='r1', token_id='t1', side='BUY', size=100,
                         filled_size=25, avg_fill_price=Decimal('0.38'), correlation_id='c1')
    status = _apply_fill(held, record, requested=Decimal(100))
    _record_entry_fill(held, record)
    assert (status, held.shares, held.stake_usd, held.entry_price) == ('partial', 25.0, 9.5, 0.62)


@pytest.mark.parametrize(('side', 'exit_yes'), [('yes', 0.8), ('no', 0.2)])
def test_a_partial_sale_does_not_erase_unsold_shares(side, exit_yes) -> None:
    from trading.settlement import ExitOutcome, book_partial_exit

    held = position(side=side, entry=0.4 if side == 'yes' else 0.6, stake=40)
    held.shares = 100
    outcome = ExitOutcome(status='closed', exit_price_yes=exit_yes, filled_shares=40, exit_order_id='x1')
    book_partial_exit(held, outcome)
    book_partial_exit(held, outcome)
    assert (held.status, held.shares, held.stake_usd, held.realized_pnl_usd) == ('open', 60.0, 24.0, 16.0)
    assert held.lifecycle_events == [{'type': 'partial_exit', 'order_id': 'x1', 'shares': 40.0,
                                      'cost_usd': 16.0, 'proceeds_usd': 32.0, 'held_before': 100.0}]
