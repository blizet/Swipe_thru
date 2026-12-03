"""Unwinding one live position against a fake venue.

The rule under test throughout: a close is only booked when the venue actually
paid. A resolved market accepts no orders, so proceeds come from redemption; if
redemption is unavailable the position stays open and flagged rather than being
booked at a price nobody paid.

The stop watcher (``trading.stop_index``, ``trading.stop_watcher``) is the one
caller that decides an exit without an agent, so it is tested here too: a stop
sells once, only after the market has held under it, and only on the claim.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from trading.domain.models import (
    CancelResult,
    ExecutionMarket,
    MarketNotTradableError,
    OrderRecord,
    OrderRequest,
)
from trading.settlement import (
    EXIT_CLOSED,
    EXIT_CLOSING,
    EXIT_DEFERRED,
    exit_live_position,
)
from trading.stop_index import (
    StopEntry,
    StopIndex,
    SubscriptionBuckets,
    stop_entry_from_row,
)
from trading.stop_watcher import FeedSession, StopWatcher, WatchSettings, fire_stop

pytestmark = pytest.mark.asyncio


@dataclass
class _Position:
    position_id: str = "p1"
    condition_id: str = "c1"
    side: str = "yes"
    token_id: str = "t1"
    shares: float | None = 100.0
    stake_usd: float = 50.0
    exit_price: float | None = 0.80
    target_sell_order_id: str = ""


@dataclass
class _FakeExecutor:
    """Scripted venue. Records what it was asked to do."""

    market: ExecutionMarket | None = None
    record: OrderRecord | None = None
    redeemable: bool = True
    cancel_fails: bool = False
    order_raises: Exception | None = None
    market_raises: Exception | None = None
    submitted: list[OrderRequest] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    redeemed: list[str] = field(default_factory=list)

    async def resolve_market(self, config: Any, *, condition_id: str, side: str):
        if self.market_raises is not None:
            raise self.market_raises
        return self.market or ExecutionMarket(
            token_id="t1", tick_size=Decimal("0.01"), accepting_orders=True
        )

    async def execute_order(self, config, request, *, stake_usd):
        self.submitted.append(request)
        if self.order_raises is not None:
            raise self.order_raises
        return self.record or _filled(request)

    async def cancel_order(self, config, order_id: str):
        if self.cancel_fails:
            raise RuntimeError("venue rejected the cancel")
        self.cancelled.append(order_id)
        return CancelResult(order_id=order_id, success=True)

    async def get_order(self, config, order_id: str):
        return None

    async def redeem(self, config, *, condition_id: str) -> bool:
        self.redeemed.append(condition_id)
        return self.redeemable


def _filled(
    request: OrderRequest,
    *,
    filled: str | None = None,
    price: str | None = "0.80",
) -> OrderRecord:
    return OrderRecord(
        id="o1",
        exchange_order_id="x1",
        token_id=request.token_id,
        side=request.side,
        size=request.size,
        filled_size=Decimal(filled) if filled is not None else request.size,
        avg_fill_price=Decimal(price) if price is not None else None,
        correlation_id="corr1",
    )


class TestTradableMarketSellsOut:
    async def test_a_filled_sell_books_the_close_at_the_fill(self) -> None:
        executor = _FakeExecutor()
        outcome = await exit_live_position(executor, None, _Position())
        assert outcome.status == EXIT_CLOSED
        assert outcome.exit_price_yes == 0.80
        assert outcome.filled_shares == 100.0
        assert executor.submitted[0].side == "SELL"
        assert executor.submitted[0].order_type == "FAK"

    async def test_a_no_side_fill_is_folded_back_into_yes_terms(self) -> None:
        position = _Position(side="no", exit_price=0.30)
        executor = _FakeExecutor()
        executor.record = OrderRecord(
            id="o1",
            exchange_order_id="x1",
            token_id="t1",
            side="SELL",
            size=Decimal("100"),
            filled_size=Decimal("100"),
            # The NO token filled at 0.70, i.e. a YES probability of 0.30.
            avg_fill_price=Decimal("0.70"),
            correlation_id="corr1",
        )
        outcome = await exit_live_position(executor, None, position)
        assert outcome.exit_price_yes == pytest.approx(0.30)

    async def test_the_reference_price_is_the_intended_exit_on_the_venue_grid(self) -> None:
        executor = _FakeExecutor()
        await exit_live_position(executor, None, _Position(exit_price=0.8049))
        # A SELL rounds up, so the reference never asks for less than intended.
        assert executor.submitted[0].price == Decimal("0.81")

    async def test_a_resting_sell_is_pulled_before_the_exit(self) -> None:
        executor = _FakeExecutor()
        position = _Position(target_sell_order_id="resting-1")
        outcome = await exit_live_position(executor, None, position)
        assert executor.cancelled == ["resting-1"]
        assert position.target_sell_order_id == ""
        assert outcome.status == EXIT_CLOSED

    async def test_a_partial_exit_books_only_what_filled(self) -> None:
        executor = _FakeExecutor()
        executor.record = _filled(
            OrderRequest(token_id="t1", side="SELL", size=Decimal("100")), filled="40"
        )
        outcome = await exit_live_position(executor, None, _Position())
        assert outcome.status == EXIT_CLOSED
        assert outcome.filled_shares == 40.0


class TestNothingSafeToBook:
    async def test_a_failed_cancel_leaves_the_position_alone(self) -> None:
        executor = _FakeExecutor(cancel_fails=True)
        outcome = await exit_live_position(
            executor, None, _Position(target_sell_order_id="resting-1")
        )
        assert outcome.status == EXIT_DEFERRED
        assert "could not be cancelled" in outcome.reason
        assert executor.submitted == []

    async def test_an_unfilled_exit_is_not_booked(self) -> None:
        executor = _FakeExecutor()
        executor.record = _filled(
            OrderRequest(token_id="t1", side="SELL", size=Decimal("100")), filled="0"
        )
        outcome = await exit_live_position(executor, None, _Position())
        assert outcome.status == EXIT_DEFERRED
        assert "no fill" in outcome.reason

    async def test_a_fill_without_a_price_defers_to_a_later_reconcile(self) -> None:
        executor = _FakeExecutor()
        executor.record = _filled(
            OrderRequest(token_id="t1", side="SELL", size=Decimal("100")), price=None
        )
        outcome = await exit_live_position(executor, None, _Position())
        assert outcome.status == EXIT_CLOSING
        assert outcome.exit_order_id == "x1"
        assert outcome.exit_price_yes is None

    async def test_a_market_lookup_failure_defers(self) -> None:
        executor = _FakeExecutor(market_raises=RuntimeError("gateway down"))
        outcome = await exit_live_position(executor, None, _Position())
        assert outcome.status == EXIT_DEFERRED
        assert "market lookup failed" in outcome.reason

    async def test_a_rejected_order_defers(self) -> None:
        executor = _FakeExecutor(order_raises=RuntimeError("rejected"))
        outcome = await exit_live_position(executor, None, _Position())
        assert outcome.status == EXIT_DEFERRED
        assert "FAK exit failed" in outcome.reason


class TestNoConfirmedInventory:
    async def test_an_unconfirmed_position_books_the_intended_price(self) -> None:
        executor = _FakeExecutor()
        outcome = await exit_live_position(
            executor, None, _Position(token_id="", shares=0, exit_price=0.95)
        )
        assert outcome.status == EXIT_CLOSED
        assert outcome.exit_price_yes == 0.95
        assert executor.submitted == []

    async def test_no_inventory_and_no_price_is_left_open(self) -> None:
        executor = _FakeExecutor()
        outcome = await exit_live_position(
            executor, None, _Position(token_id="", shares=0, exit_price=None)
        )
        assert outcome.status == EXIT_DEFERRED


class TestResolvedMarketRedeems:
    CLOSED = ExecutionMarket(token_id="t1", closed=True, accepting_orders=False)

    async def test_a_closed_market_redeems_instead_of_selling(self) -> None:
        executor = _FakeExecutor(market=self.CLOSED)
        outcome = await exit_live_position(executor, None, _Position(exit_price=1.0))
        assert executor.submitted == []
        assert executor.redeemed == ["c1"]
        assert outcome.status == EXIT_CLOSED
        assert outcome.exit_price_yes == 1.0

    async def test_a_market_that_closes_mid_flight_falls_back_to_redemption(self) -> None:
        executor = _FakeExecutor(order_raises=MarketNotTradableError("closed"))
        outcome = await exit_live_position(executor, None, _Position(exit_price=0.0))
        assert executor.redeemed == ["c1"]
        assert outcome.status == EXIT_CLOSED
        assert outcome.exit_price_yes == 0.0

    async def test_unavailable_redemption_leaves_the_position_open(self) -> None:
        executor = _FakeExecutor(market=self.CLOSED, redeemable=False)
        outcome = await exit_live_position(executor, None, _Position())
        assert outcome.status == EXIT_DEFERRED
        assert "redemption is unavailable" in outcome.reason

    async def test_redeemed_without_a_settlement_price_is_not_booked(self) -> None:
        executor = _FakeExecutor(market=self.CLOSED)
        outcome = await exit_live_position(executor, None, _Position(exit_price=None))
        assert outcome.status == EXIT_DEFERRED
        assert "no settlement price" in outcome.reason



class TestSettlementExitOperation:
    """``intent_processor._exit`` — the control plane's side of a book-worker exit."""

    async def test_a_resolution_books_its_price_an_unfilled_entry_flat_and_a_repeat_is_a_no_op(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from trading.intent_processor import _exit
        from contracts.runtime.position import SimulatedPosition

        venue = _FakeExecutor(
            market=ExecutionMarket(token_id="t1", tick_size=Decimal("0.01"), accepting_orders=False)
        )
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)

        def held(cid: str, *, shares: float, token: str) -> SimulatedPosition:
            return SimulatedPosition(
                position_id=f"p-{cid}", user_id="u1", agent_id="a1", condition_id=cid,
                side="yes", stake_usd=40.0, entry_price=0.40, token_id=token, shares=shares,
                live_order_status="matched" if shares else "pending",
            )

        rows = [held("0xwon", shares=100.0, token="t1"), held("0xnever", shares=0.0, token="")]
        saved: list[SimulatedPosition] = []

        def save(position: SimulatedPosition) -> None:
            position_id = position.position_id
            rows[:] = [r for r in rows if r.position_id != position_id]
            saved.append(position)

        registry = SimpleNamespace(
            list_simulated_positions=lambda **_kw: list(rows), save_simulated_position=save
        )
        config = SimpleNamespace(user_id="u1", agent_id="a1")
        for cid in ("0xwon", "0xnever"):
            await _exit(registry, config, {"condition_id": cid, "reason": "market_closed", "exit_price": 1.0})
        by_cid = {p.condition_id: p for p in saved}
        assert (by_cid["0xwon"].status, by_cid["0xwon"].exit_price) == ("closed", 1.0)
        assert venue.redeemed == ["0xwon"]
        assert (by_cid["0xnever"].exit_price, by_cid["0xnever"].realized_pnl_usd) == (0.40, 0.0)

        # The same op again (a retry, or a page reload got there first): no-op.
        await _exit(registry, config, {"condition_id": "0xwon", "reason": "market_closed", "exit_price": 1.0})
        assert (len(saved), venue.redeemed) == (2, ["0xwon"])


# -- the stop watcher ------------------------------------------------------------

_NOW = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)


def _live_row(**overrides: Any) -> dict[str, Any]:
    """An ``agent_markets`` row as ``list_live_position_rows`` returns it."""
    row: dict[str, Any] = {
        "market_id": "p1",
        "user_id": "u1",
        "agent_id": "a1",
        "condition_id": "0xc1",
        "token_id": "t-held",
        "side": "yes",
        "status": "open",
        "trading_mode": "live",
        "live_order_status": "matched",
        "shares": 100.0,
        "exit_plan": [
            {"type": "take_profit", "threshold": 0.80},
            {"type": "stop_loss", "threshold": 0.30},
        ],
        "updated_at": _NOW.isoformat(),
    }
    row.update(overrides)
    return row


def _stop(position_id: str = "p1", *, token: str = "t-held", threshold: float = 0.30) -> StopEntry:
    return StopEntry(
        position_id=position_id,
        user_id="u1",
        agent_id="a1",
        condition_id="0xc1",
        token_id=token,
        threshold=threshold,
    )


class TestStopIndex:
    async def test_only_a_live_open_confirmed_row_with_a_readable_stop_is_watched(self) -> None:
        assert stop_entry_from_row(_live_row()) == _stop()
        for unwatched in (
            {"trading_mode": "paper"},
            {"status": "closed"},
            {"live_order_status": "pending"},
            {"live_order_status": "stopping"},
            {"shares": 0},
            {"token_id": ""},
            {"exit_plan": [{"type": "take_profit", "threshold": 0.80}]},
            {"exit_plan": [{"type": "stop_loss", "threshold": "n/a"}]},
        ):
            assert stop_entry_from_row(_live_row(**unwatched)) is None, unwatched
        # A deferred exit stays watched, so the next breach retries it.
        assert stop_entry_from_row(_live_row(live_order_status="pending_settlement")) == _stop()
        # A claim older than the cutoff belonged to a process that died mid-exit.
        stale_before = _NOW + timedelta(seconds=1)
        claimed = _live_row(live_order_status="stopping")
        assert stop_entry_from_row(claimed, stale_before=stale_before) == _stop()

    async def test_a_breach_trips_once_after_two_quotes_or_two_seconds_and_a_wick_does_not(
        self,
    ) -> None:
        index = StopIndex(confirm_quotes=2, confirm_s=2.0)
        index.put(_stop("p1", threshold=0.30))
        index.put(_stop("p2", threshold=0.25))

        assert index.quote("t-held", 0.29, now=0.0) == []
        assert index.quote("t-held", 0.31, now=0.5) == []
        assert index.due(10.0) == []

        assert index.quote("t-held", 0.29, now=11.0) == []
        assert [e.position_id for e in index.quote("t-held", 0.28, now=11.2)] == ["p1"]
        assert "p1" not in index and "p2" in index

        assert index.quote("t-held", 0.20, now=20.0) == []
        assert index.due(21.9) == []
        assert [e.position_id for e in index.due(22.0)] == ["p2"]
        assert index.tokens() == set()

        index.put(_stop("p3", token="t-thin"))
        assert index.quote("t-thin", None, now=30.0) == []
        assert index.quote("t-thin", None, now=31.0) == []
        assert index.due(40.0) == []

    async def test_the_tokens_nearest_their_stops_rank_first_and_unpriced_ones_lead(self) -> None:
        index = StopIndex()
        index.put(_stop("far", token="t-far", threshold=0.10))
        index.put(_stop("near", token="t-near", threshold=0.40))
        index.put(_stop("new", token="t-new", threshold=0.30))
        index.quote("t-far", 0.60, now=0.0)
        index.quote("t-near", 0.45, now=0.0)
        assert index.ranked() == ["t-new", "t-near", "t-far"]

    async def test_a_token_with_no_stops_left_frees_its_slot_and_only_changed_buckets_rebuild(
        self,
    ) -> None:
        buckets = SubscriptionBuckets(max_buckets=2, per_bucket=2)
        assert buckets.plan(["a", "b", "c"]) == {0: frozenset({"a", "c"}), 1: frozenset({"b"})}
        assert buckets.plan(["b", "c"]) == {0: frozenset({"c"})}
        assert buckets.plan(["b", "c", "d"]) == {0: frozenset({"c", "d"})}
        # Over capacity the most urgent tokens hold the slots; the rest stay on the sweep.
        assert buckets.plan(["e", "b", "c", "d", "f"]) == {1: frozenset({"b", "e"})}
        assert buckets.planned() == {"b", "c", "d", "e"}
        assert buckets.plan([]) == {0: frozenset(), 1: frozenset()}


class TestStopWatcher:
    async def test_a_dropped_token_is_unsubscribed_only_after_its_replacement_is_acked(self) -> None:
        session = FeedSession(SubscriptionBuckets(max_buckets=1, per_bucket=10))
        session.replan(["t1", "t2"], now=0.0, rerank=True)
        first = session.next_action()
        assert first is not None
        assert (first["action"], first["type"], first["filters"]) == (
            "subscribe",
            "orderbook",
            {"token_ids": ["t1", "t2"]},
        )
        session.on_ack("sub-a")
        assert session.streaming() == {"t1", "t2"}

        session.replan(["t2"], now=2.0, rerank=True)
        replacement = session.next_action()
        assert replacement is not None and replacement["filters"] == {"token_ids": ["t2"]}
        assert session.next_action() is None
        assert session.streaming() == {"t1", "t2"}
        session.on_ack("sub-b")
        assert session.next_action() == {"action": "unsubscribe", "subscription_id": "sub-a"}
        assert session.streaming() == {"t2"}
        session.on_ack("sub-a")

        session.replan([], now=4.0, rerank=True)
        assert session.next_action() == {"action": "unsubscribe", "subscription_id": "sub-b"}
        assert session.idle()

    async def test_predexon_frames_trip_one_claimed_fak_sell_that_closes_the_row_as_a_stop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from contracts.runtime.position import SimulatedPosition

        venue = _FakeExecutor(
            record=_filled(
                OrderRequest(token_id="t-held", side="SELL", size=Decimal("100")), price="0.28"
            )
        )
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        pushed: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "agents.lifecycle.push_current_open_positions",
            lambda registry, **kw: pushed.append(kw),
        )
        monkeypatch.setattr(
            "notifications.telegram_delivery.record_position_close", lambda *a, **kw: None
        )

        rows = {
            "p1": SimulatedPosition(
                position_id="p1", user_id="u1", agent_id="a1", condition_id="0xc1",
                side="yes", stake_usd=50.0, entry_price=0.50, token_id="t-held",
                shares=100.0, live_order_status="matched",
                exit_plan=[{"type": "stop_loss", "threshold": 0.30}],
            )
        }
        claims: list[tuple[str, bool]] = []

        class _Registry:
            def __init__(self, user_id: str, **_kw: Any) -> None:
                self.user_id = user_id

            def get(self, agent_id: str) -> Any:
                # Trading paused: a stop still sells, as the close button does.
                return SimpleNamespace(
                    agent_id=agent_id, user_id=self.user_id, name="A",
                    trading_mode="live", trading_paused=True,
                )

            def claim_stop_exit(self, position_id: str, *, stale_before: str) -> bool:
                row = rows[position_id]
                won = row.status == "open" and row.live_order_status == "matched"
                if won:
                    row.live_order_status = "stopping"
                claims.append((position_id, won))
                return won

            def list_simulated_positions(self, *, agent_id: str = "", status: str = "") -> list[Any]:
                return [
                    SimulatedPosition.from_dict(r.to_dict())
                    for r in rows.values()
                    if r.status == status
                ]

            def save_simulated_position(self, position: Any) -> Any:
                rows[position.position_id] = position
                return position

        monkeypatch.setattr("agents.store.AgentRegistry", _Registry)

        async def no_rest(_tokens: list[str]) -> dict[str, float | None]:
            return {}

        watcher = StopWatcher(
            load_rows=lambda _since: [_live_row()],
            claim_lease=lambda: True,
            fire=fire_stop,
            fetch_bids=no_rest,
            settings=WatchSettings(confirm_quotes=2, confirm_s=2.0),
            clock=lambda: 100.0,
            utc_now=lambda: _NOW,
        )
        await watcher.reload()
        watcher.open_session()

        def frame(event_type: str, **data: Any) -> dict[str, Any]:
            return {"type": "event", "data": {"event_type": event_type, "token_id": "t-held", **data}}

        watcher.handle(frame("book_snapshot", bids=[{"price": "0.50", "size": "900"}], asks=[]))
        watcher.handle(frame("price_change", side="BUY", price="0.29", size="0", best_bid="0.29"))
        await watcher.settle()
        assert venue.submitted == []

        watcher.handle(frame("price_change", side="BUY", price="0.28", size="0", best_bid="0.28"))
        watcher.handle(frame("price_change", side="BUY", price="0.27", size="0", best_bid="0.27"))
        await watcher.settle()

        sold = rows["p1"]
        assert [(r.side, r.order_type) for r in venue.submitted] == [("SELL", "FAK")]
        assert (sold.status, sold.exit_reason, sold.exit_price) == ("closed", "stop_loss", 0.28)
        assert claims == [("p1", True)]
        assert pushed == [{"user_id": "u1", "agent_id": "a1"}]
        assert watcher.index.tokens() == set()

    async def test_the_agents_exit_and_the_close_button_leave_a_claimed_row_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from agents.settle_agent import close_position_on_demand
        from contracts.runtime.position import SimulatedPosition
        from trading.intent_processor import _exit

        venue = _FakeExecutor()
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        claimed = SimulatedPosition(
            position_id="p1", user_id="u1", agent_id="a1", condition_id="0xc1",
            side="yes", stake_usd=50.0, entry_price=0.50, token_id="t-held",
            shares=100.0, live_order_status="stopping",
        )
        saved: list[Any] = []
        registry = SimpleNamespace(
            list_simulated_positions=lambda **_kw: [claimed],
            save_simulated_position=saved.append,
        )
        config = SimpleNamespace(user_id="u1", agent_id="a1", trading_mode="live", trading_paused=False)

        await _exit(registry, config, {"condition_id": "0xc1", "reason": "stop_loss", "exit_price": 0.29})
        result = await close_position_on_demand(registry=registry, config=config, position_id="p1")

        assert (venue.submitted, venue.cancelled, saved) == ([], [], [])
        assert (result["status"], result["reason"]) == ("refused", "stop-loss exit already in flight")


async def test_a_refused_cancellation_does_not_send_another_sell() -> None:
    executor = _FakeExecutor()

    async def refuse(config, order_id):
        return CancelResult(order_id=order_id, success=False, message='still live')

    executor.cancel_order = refuse
    held = _Position(target_sell_order_id='resting-1')
    outcome = await exit_live_position(executor, None, held)
    assert (outcome.status, held.target_sell_order_id, executor.submitted) == (EXIT_DEFERRED, 'resting-1', [])


async def test_a_retried_exit_does_not_mint_a_new_submission_key() -> None:
    executor = _FakeExecutor(order_raises=TimeoutError('answer lost'))
    held = _Position()
    first = await exit_live_position(executor, None, held)
    second = await exit_live_position(executor, None, held)
    assert (first.status, second.status) == (EXIT_DEFERRED, EXIT_DEFERRED)
    assert [o.idempotency_key for o in executor.submitted] == ['p1:exit:1E+2', 'p1:exit:1E+2']


async def test_the_final_sale_does_not_discard_earlier_partial_proceeds(monkeypatch) -> None:
    from types import SimpleNamespace
    from contracts.runtime.position import SimulatedPosition
    from trading.settlement import book_live_exit

    held = SimulatedPosition(user_id='u1', agent_id='a1', condition_id='c1', position_id='p1',
                             token_id='t1', side='yes', shares=100, stake_usd=40,
                             entry_price=0.4, exit_price=0.8, exit_reason='manual_close')
    executor = _FakeExecutor(record=_filled(OrderRequest(token_id='t1', side='SELL', size=100), filled='40'))
    monkeypatch.setattr('trading.executor.LocalExecutor', lambda registry: executor)
    deferred, first_id = await book_live_exit(None, SimpleNamespace(), held)
    assert (held.status, held.shares, held.stake_usd, first_id) == ('open', 60.0, 24.0, 'x1')
    executor.record = _filled(OrderRequest(token_id='t1', side='SELL', size=60), price='0.5')
    executor.record.exchange_order_id = 'x2'
    result, second_id = await book_live_exit(None, SimpleNamespace(), held)
    assert (result, second_id, held.status, held.stake_usd, held.realized_pnl_usd) == ('', 'x2', 'closed', 40.0, 22.0)


async def test_a_saved_exit_result_is_replayed_before_cancel_or_market_lookup(monkeypatch) -> None:
    from types import SimpleNamespace
    from trading.submissions import submission_request

    request = OrderRequest(token_id='t1', side='SELL', size=100, order_type='FAK',
                           idempotency_key='p1:exit:1E+2')
    record = _filled(request)
    row = {'user_id': 'u1', 'agent_id': 'a1', 'request': submission_request(request),
           'status': 'submitted', 'record': record.model_dump(mode='json')}
    monkeypatch.setattr('fleet.route_store.get_route_store',
                        lambda: SimpleNamespace(get_order_submission=lambda key: row))
    executor = _FakeExecutor(cancel_fails=True, market_raises=RuntimeError('now closed'))
    held = _Position(target_sell_order_id='previous-target')
    result = await exit_live_position(executor, SimpleNamespace(user_id='u1', agent_id='a1'), held)
    assert (result.status, result.filled_shares, executor.submitted, executor.cancelled) == (EXIT_CLOSED, 100.0, [], [])


async def test_later_price_reconciliation_does_not_send_another_exit(monkeypatch) -> None:
    from types import SimpleNamespace
    from agents.wallet_reconcile import reconcile_live_agent
    from contracts.runtime.position import SimulatedPosition

    held = SimulatedPosition(user_id='u1', agent_id='a1', condition_id='c1', token_id='t1',
                             shares=100, stake_usd=40, entry_price=0.4, exchange_order_id='x1',
                             live_order_status='closing', exit_reason='manual_close')
    executor = _FakeExecutor()

    async def get_order(config, order_id):
        assert order_id == 'x1'
        return _filled(OrderRequest(token_id='t1', side='SELL', size=100), price='0.5')

    executor.get_order = get_order
    saved = []
    registry = SimpleNamespace(list_simulated_positions=lambda **kw: [held],
                               save_simulated_position=lambda p: saved.append(p.status))
    monkeypatch.setattr('trading.executor.LocalExecutor', lambda registry: executor)
    monkeypatch.setattr('agents.wallet_reconcile._notify_close', lambda *args, **kw: None)
    result = await reconcile_live_agent(registry, SimpleNamespace(user_id='u1', agent_id='a1', trading_mode='live'))
    assert (result['closed'], saved, held.realized_pnl_usd, executor.submitted) == (1, ['closed'], 10.0, [])


async def test_only_a_confirmed_zero_fill_rejection_allows_a_fresh_exit_attempt(monkeypatch) -> None:
    from types import SimpleNamespace
    from trading.domain.order_state import OrderStatus
    from trading.submissions import submission_request

    request = OrderRequest(token_id='t1', side='SELL', size=100, order_type='FAK',
                           idempotency_key='p1:exit:1E+2')
    rejected = _filled(request, filled='0')
    rejected.status = OrderStatus.FAILED
    row = {'user_id': 'u1', 'agent_id': 'a1', 'request': submission_request(request),
           'status': 'submitted', 'record': rejected.model_dump(mode='json')}
    monkeypatch.setattr('fleet.route_store.get_route_store', lambda: SimpleNamespace(
        get_order_submission=lambda key: row if key == request.idempotency_key else None))
    executor = _FakeExecutor()
    result = await exit_live_position(executor, SimpleNamespace(user_id='u1', agent_id='a1'), _Position())
    assert (result.status, [r.idempotency_key for r in executor.submitted]) == (EXIT_CLOSED, ['p1:exit:1E+2:retry:o1'])
    row['status'], row['record'] = 'submitting', None
    executor.submitted.clear()
    result = await exit_live_position(executor, SimpleNamespace(user_id='u1', agent_id='a1'), _Position())
    assert (result.status, executor.submitted) == (EXIT_DEFERRED, [])
