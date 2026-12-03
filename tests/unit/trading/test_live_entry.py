"""Live position helpers against a fake venue — no CLOB, no SDK, no network.

This is the seam where the two price conventions meet: an order is priced in the
token being traded (NO trades at ``1 - yes``) while the position row stores the
YES probability. Most of these assertions exist to catch a regression that would
silently trade the wrong price or book inventory that was never filled.

Every live order is placed by the control plane, so these drive the control
plane's own helpers directly: folding a venue fill into a row, resting the
take-profit SELL, and moving it when the book worker revises the level.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from trading.domain.models import CancelResult, OrderRecord, OrderRequest
from trading.live import (
    STATUS_MATCHED,
    STATUS_PARTIAL,
    STATUS_PENDING,
    _apply_fill,
    _maybe_place_target_sell,
    _record_entry_fill,
)
from contracts.runtime.position import SimulatedPosition

pytestmark = pytest.mark.asyncio

CONDITION_ID = "0xabc"
#: A take-profit exit plan, the shape that earns a resting sell.
TAKE_PROFIT = [{"type": "take_profit", "threshold": 0.65}]
CONFIG = SimpleNamespace(user_id="u1", agent_id="a1")


def _record(*, filled: str, size: str = "100", price: str | None = "0.40") -> OrderRecord:
    return OrderRecord(
        id="o1",
        exchange_order_id="x1",
        token_id="yes-token",
        condition_id=CONDITION_ID,
        side="BUY",
        price=Decimal("0.40"),
        size=Decimal(size),
        filled_size=Decimal(filled),
        avg_fill_price=Decimal(price) if price is not None else None,
        correlation_id="c1",
    )


def _position(**kw: Any) -> SimulatedPosition:
    return SimulatedPosition(
        position_id=kw.pop("position_id", "sim-live"),
        user_id="u1",
        agent_id="a1",
        condition_id=kw.pop("condition_id", CONDITION_ID),
        side=kw.pop("side", "yes"),
        stake_usd=40.0,
        entry_price=0.40,
        token_id="yes-token",
        shares=kw.pop("shares", 100.0),
        live_order_status=kw.pop("live_order_status", STATUS_MATCHED),
        exit_plan=kw.pop("exit_plan", list(TAKE_PROFIT)),
        **kw,
    )


@dataclass
class _FakeVenue:
    """Records every order and cancel; every order is acknowledged."""

    submitted: list[OrderRequest] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

    async def execute_order(self, config, request: OrderRequest, *, stake_usd):
        self.submitted.append(request)
        return OrderRecord(
            id=f"o{len(self.submitted)}",
            exchange_order_id=f"x{len(self.submitted)}",
            token_id=request.token_id,
            condition_id=request.condition_id,
            side=request.side,
            price=request.price,
            size=request.size,
            correlation_id="c",
        )

    async def cancel_order(self, config, order_id: str):
        self.cancelled.append(order_id)
        return CancelResult(order_id=order_id, success=True)

    async def book_quote(self, **_kw):
        return None  # an unreadable book: the entry keeps its cap as the price


class TestFillAccounting:
    """Folding a venue answer back into the row."""

    async def test_a_full_fill_matches_and_books_the_fill_price(self) -> None:
        position = _position(live_order_status=STATUS_PENDING)
        record = _record(filled="100", price="0.38")
        status = _apply_fill(position, record, requested=Decimal("100"))
        _record_entry_fill(position, record)
        # Booked at what it cost, not at the quote it was priced from.
        assert (status, position.shares, position.entry_price) == (STATUS_MATCHED, 100.0, 0.38)

    async def test_a_partial_fill_books_only_the_confirmed_shares(self) -> None:
        position = _position(live_order_status=STATUS_PENDING)
        status = _apply_fill(position, _record(filled="30"), requested=Decimal("100"))
        assert (status, position.shares) == (STATUS_PARTIAL, 30.0)

    async def test_an_acknowledgement_alone_is_not_inventory(self) -> None:
        position = _position(live_order_status=STATUS_PENDING)
        record = _record(filled="0", price=None)
        status = _apply_fill(position, record, requested=Decimal("100"))
        _record_entry_fill(position, record)
        assert (status, position.entry_price) == (STATUS_PENDING, 0.40)

    async def test_a_no_side_fill_is_stored_as_a_yes_probability(self) -> None:
        position = _position(side="no")
        _record_entry_fill(position, _record(filled="100", price="0.62"))
        # The NO token filled at 0.62, so the book records YES = 0.38.
        assert position.entry_price == pytest.approx(0.38)


class TestTargetSell:
    async def test_no_take_profit_means_no_resting_sell(self) -> None:
        venue = _FakeVenue()
        order_id = await _maybe_place_target_sell(
            SimpleNamespace(config=CONFIG), venue, _position(exit_plan=[])
        )
        assert (order_id, venue.submitted) == ("", [])

    async def test_a_take_profit_rests_a_gtc_sell_for_the_confirmed_shares_only(self) -> None:
        venue = _FakeVenue()
        order_id = await _maybe_place_target_sell(
            SimpleNamespace(config=CONFIG),
            venue,
            _position(live_order_status=STATUS_PARTIAL, shares=25.0),
        )
        sell = venue.submitted[0]
        assert (order_id, sell.side, sell.order_type, sell.size, sell.price) == (
            "x1",
            "SELL",
            "GTC",
            Decimal("25.0"),
            Decimal("0.65"),
        )

    async def test_an_unconfirmed_buy_never_rests_a_naked_sell(self) -> None:
        venue = _FakeVenue()
        order_id = await _maybe_place_target_sell(
            SimpleNamespace(config=CONFIG), venue, _position(live_order_status=STATUS_PENDING)
        )
        assert (order_id, venue.submitted) == ("", [])

    async def test_a_row_that_already_rests_a_sell_does_not_rest_a_second(self) -> None:
        # Without the guard every revisit mints a fresh idempotency key and
        # rests another sell against the same shares.
        venue = _FakeVenue()
        order_id = await _maybe_place_target_sell(
            SimpleNamespace(config=CONFIG),
            venue,
            _position(target_sell_order_id="already-resting"),
        )
        assert (order_id, venue.submitted) == ("", [])

    async def test_revising_the_take_profit_moves_the_resting_sell_and_a_stop_does_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The book worker's adjust: a new take-profit cancels the old SELL and
        rests one at the new level; a stop-only revision leaves the exchange alone."""
        from trading.intent_processor import _adjust

        venue = _FakeVenue()
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        patches: list[dict] = []
        held = _position(target_sell_order_id="old-tp")
        registry = SimpleNamespace(
            list_simulated_positions=lambda **_kw: [held],
            apply_position_patch=patches.append,
        )
        await _adjust(
            registry,
            CONFIG,
            {"position_id": "sim-live", "exit_conditions": [{"type": "take_profit", "threshold": 0.75}]},
        )
        assert venue.cancelled == ["old-tp"]
        assert [(o.side, o.price) for o in venue.submitted] == [("SELL", Decimal("0.75"))]
        assert patches[-1]["target_sell_order_id"] == "x1"

        held.exit_plan = [{"type": "take_profit", "threshold": 0.75}]
        held.target_sell_order_id = "x1"
        await _adjust(
            registry,
            CONFIG,
            {
                "position_id": "sim-live",
                "exit_conditions": [
                    {"type": "take_profit", "threshold": 0.75},
                    {"type": "stop_loss", "threshold": 0.30},
                ],
            },
        )
        assert (venue.cancelled, len(venue.submitted)) == (["old-tp"], 1)
        assert "target_sell_order_id" not in patches[-1]


class TestEntrySizing:
    async def test_a_no_entry_is_not_bid_at_one_minus_its_own_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # max_entry_price is on the side bought. Read as a YES price, a NO cap of
        # 0.30 became a 0.70 BUY limit, paying more than twice the stated worst.
        from trading.domain.models import ExecutionMarket
        from trading.intent_processor import _enter

        venue = _FakeVenue()

        async def resolve_market(config, *, condition_id, side):
            return ExecutionMarket(token_id="t-no", condition_id=condition_id, tick_size=Decimal("0.01"), min_order_size=Decimal(5), fee_rate=Decimal(0), fee_exponent=Decimal(1))

        booked: list[float] = []

        async def commit(**kw):
            booked.append(kw["position_raw"]["entry_price"])

        venue.resolve_market = resolve_market  # type: ignore[attr-defined]
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        monkeypatch.setattr("api.routers.internal_trading._commit_live_entry", commit)
        await _enter(
            SimpleNamespace(),
            CONFIG,
            {"condition_id": "0xabc", "side": "NO", "stake_usd": 3.0, "max_entry_price": 0.30},
            intent_id="i-no",
        )
        assert ([o.price for o in venue.submitted], booked) == ([Decimal("0.30")], [0.70])


async def test_a_failed_dispatcher_update_does_not_repeat_the_buy_or_reopen_a_closed_row(monkeypatch):
    from trading.domain.models import ExecutionMarket
    from trading.domain.order_state import OrderStatus
    from trading.intent_processor import _enter
    from trading.submissions import submit_once

    class Store:
        row = None
        def get_order_submission(self, key):
            return self.row
        def begin_order_submission(self, key, **row):
            if self.row is not None:
                return False
            self.row = {**row, 'status': 'submitting'}
            return True
        def record_order_submission(self, key, record):
            self.row.update(record=record, status='submitted')

    store, sends, pushes = Store(), [], []
    stored = []

    class Registry:
        user_id = 'u1'
        def list_simulated_positions(self, **kwargs):
            return stored
        def apply_position_patch(self, patch):
            stored[:] = [SimulatedPosition.from_dict(patch)]

    class Venue:
        async def book_quote(self, **kwargs):
            return None
        async def resolve_market(self, config, **kwargs):
            return ExecutionMarket(token_id='t1', condition_id=CONDITION_ID, tick_size=Decimal('0.01'), min_order_size=Decimal(5), fee_rate=Decimal(0), fee_exponent=Decimal(1))
        async def execute_order(self, config, request, **kwargs):
            async def send():
                sends.append(request.side)
                return OrderRecord(id='r1', exchange_order_id='x1', token_id='t1', condition_id=CONDITION_ID,
                                   side='BUY', size=request.size, filled_size=Decimal('13.33'),
                                   avg_fill_price=request.price, status=OrderStatus.MATCHED, correlation_id='c1')
            return await submit_once(store, user_id='u1', agent_id='a1', request=request, submit=send)

    def push(*args, **kwargs):
        pushes.append('push')
        return len(pushes) > 1

    monkeypatch.setattr('fleet.route_store.get_route_store', lambda **kw: store)
    monkeypatch.setattr('trading.executor.LocalExecutor', lambda registry: Venue())
    monkeypatch.setattr('agents.lifecycle.push_current_open_positions', push)
    operation = {'operation_id': 'op1', 'condition_id': CONDITION_ID, 'side': 'YES',
                 'stake_usd': 2, 'max_entry_price': 0.15}
    with pytest.raises(RuntimeError, match='dispatcher did not accept'):
        await _enter(Registry(), CONFIG, operation, intent_id='intent-1')
    assert (sends, stored[0].shares, stored[0].stake_usd) == (['BUY'], 13.33, 1.9995)
    stored[0].status = 'closed'
    await _enter(Registry(), CONFIG, operation, intent_id='intent-1')
    assert (sends, pushes, stored[0].status) == (['BUY'], ['push', 'push'], 'closed')


async def test_a_live_entry_books_the_run_that_opened_it(monkeypatch):
    """The position row names its entry run, so its detail shows that run's
    reasoning instead of a guess from the agent's recent runs."""
    from trading.domain.models import ExecutionMarket
    from trading.domain.order_state import OrderStatus
    from trading.intent_processor import _enter

    stored: list[SimulatedPosition] = []

    class Registry:
        user_id = 'u1'
        def list_simulated_positions(self, **kwargs):
            return stored
        def apply_position_patch(self, patch):
            stored[:] = [SimulatedPosition.from_dict(patch)]

    class Venue:
        async def book_quote(self, **kwargs):
            return None
        async def resolve_market(self, config, **kwargs):
            return ExecutionMarket(token_id='t1', condition_id=CONDITION_ID, tick_size=Decimal('0.01'),
                                   min_order_size=Decimal(5), fee_rate=Decimal(0), fee_exponent=Decimal(1))
        async def execute_order(self, config, request, **kwargs):
            return OrderRecord(id='r1', exchange_order_id='x1', token_id='t1', condition_id=CONDITION_ID,
                               side='BUY', size=request.size, filled_size=request.size,
                               avg_fill_price=request.price, status=OrderStatus.MATCHED, correlation_id='c1')

    monkeypatch.setattr('fleet.route_store.get_route_store', lambda **kw: None)
    monkeypatch.setattr('trading.executor.LocalExecutor', lambda registry: Venue())
    monkeypatch.setattr('agents.lifecycle.push_current_open_positions', lambda *a, **kw: True)
    operation = {'operation_id': 'op1', 'condition_id': CONDITION_ID, 'side': 'YES',
                 'stake_usd': 2, 'max_entry_price': 0.15,
                 'context': {'run_id': 'run-entry', 'trigger_id': 'trig-1'}}
    await _enter(Registry(), CONFIG, operation, intent_id='intent-2')
    assert (stored[0].entry_run_id, stored[0].trigger_id) == ('run-entry', 'trig-1')
