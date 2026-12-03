"""A live entry is priced off the book as it is now, and does not outlive its decision.

The agent's ``max_entry_price`` is the worst it would pay, decided some time
before the control plane signs. Signed as it stood, a cap below today's ask
rested unfilled and a cap far above it was sized for a price nobody pays; a
decision stuck in the outbox could be signed hours later; and a stake under the
venue minimum looped in the retry branch forever. Every assertion is a literal.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from trading import intent_processor
from trading.book import BookQuote
from trading.domain.models import ExecutionMarket, OrderRecord, OrderRequest
from trading.intent_processor import ExecutionIntentRejected, _age_seconds, _enter
from trading.sizing import floor_to_step, polymarket_size

CONFIG = SimpleNamespace(user_id="u1", agent_id="a1")
CONDITION = "0xabc"


def _quote(ask: str | None) -> BookQuote:
    return BookQuote(
        vwap=Decimal(ask) if ask else None,
        fillable_size=Decimal(1000) if ask else Decimal(0),
        best_price=Decimal(ask) if ask else None,
        requested_size=Decimal(1),
    )


@dataclass
class _Venue:
    """A control-plane executor over a scripted book."""

    ask: str | None = "0.25"
    book_readable: bool = True
    tick: str = "0.01"
    fee_rate: Decimal | None = Decimal(0)  # most tests are not about fees; None means "not reported"
    min_order_size: Decimal | None = Decimal(5)  # the venue's stated minimum; None means "not reported"
    submitted: list[OrderRequest] = field(default_factory=list)
    resolved: int = 0
    book_reads: int = 0

    async def resolve_market(self, config, *, condition_id, side):
        self.resolved += 1
        return ExecutionMarket(
            token_id="tok", condition_id=condition_id, tick_size=Decimal(self.tick),
            min_order_size=self.min_order_size, fee_rate=self.fee_rate, fee_exponent=None if self.fee_rate is None else Decimal(1),
        )

    async def book_quote(self, *, token_id, side, size):
        self.book_reads += 1
        return _quote(self.ask) if self.book_readable else None

    async def execute_order(self, config, request: OrderRequest, *, stake_usd):
        self.submitted.append(request)
        return OrderRecord(
            id="o1", exchange_order_id="x1", token_id=request.token_id, condition_id=request.condition_id,
            side=request.side, price=request.price, size=request.size, correlation_id="c",
        )


@pytest.fixture
def venue(monkeypatch: pytest.MonkeyPatch) -> _Venue:
    v = _Venue()

    async def commit(**kw):
        return None

    monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: v)
    monkeypatch.setattr("api.routers.internal_trading._commit_live_entry", commit)
    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: None)
    return v


def _op(*, side: str = "YES", stake: float = 20.0, cap: float = 0.30, **extra: Any) -> dict[str, Any]:
    return {"operation_id": "op1", "condition_id": extra.pop("condition_id", CONDITION), "side": side,
            "stake_usd": stake, "max_entry_price": cap, **extra}


def _run(op: dict[str, Any], *, age_s: float | None = None) -> None:
    asyncio.run(_enter(SimpleNamespace(), CONFIG, op, intent_id="i1", intent_age_s=age_s))


class TestPricedAgainstTheLiveOffer:
    def test_an_ask_past_the_cap_is_refused_instead_of_resting_at_a_stale_price(self, venue: _Venue) -> None:
        venue.ask = "0.35"
        with pytest.raises(ExecutionIntentRejected, match="best ask 0.35 is above the entry's cap 0.30"):
            _run(_op(cap=0.30))
        assert venue.submitted == []

    def test_a_cap_far_above_the_ask_bids_just_over_the_ask_and_sizes_from_that_bid(self, venue: _Venue) -> None:
        # The measured case: cap 0.83 against an ask of 0.051. Sized at the cap
        # this bought 120 shares for $6 of a $100 stake; sized from the ask but
        # bid at the cap it could have swept the book past the stake. Bid at the
        # ask plus the slippage allowance (250 bps), floored onto the tick.
        venue.ask, venue.tick = "0.051", "0.001"
        _run(_op(cap=0.83, stake=100.0))
        order = venue.submitted[0]
        assert order.price == Decimal("0.052")
        assert order.size == Decimal("1923.07")  # floored onto the CLOB's 2-decimal size grid
        assert order.size * order.price <= Decimal(100)  # worst-case notional never passes the stake

    def test_the_bid_never_passes_the_cap(self, venue: _Venue) -> None:
        venue.ask, venue.tick = "0.299", "0.001"
        _run(_op(cap=0.30))
        assert venue.submitted[0].price == Decimal("0.300")

    def test_the_bid_stays_under_the_entrys_own_take_profit(self, venue: _Venue) -> None:
        # Filled at or above 0.60, the resting sell at 0.60 would cross at once.
        plan = [{"type": "take_profit", "threshold": 0.60}]
        venue.ask = "0.65"
        with pytest.raises(ExecutionIntentRejected, match="above the entry's cap 0.59"):
            _run(_op(cap=0.70, exit_conditions=plan))
        venue.ask = "0.59"
        _run(_op(cap=0.70, exit_conditions=plan))
        assert [o.price for o in venue.submitted] == [Decimal("0.59")]

    def test_a_coarse_tick_bids_exactly_the_ask(self, venue: _Venue) -> None:
        venue.ask = "0.25"  # 0.25 * 1.025 floors back onto 0.25 at a 0.01 tick
        _run(_op(cap=0.30))
        assert venue.submitted[0].price == Decimal("0.25")

    def test_a_no_entry_is_priced_on_the_no_token_book(self, venue: _Venue) -> None:
        # max_entry_price is on the side bought; the book read is that side's.
        venue.ask = "0.28"
        _run(_op(side="NO", cap=0.30))
        assert venue.submitted[0].price == Decimal("0.28")

    def test_a_book_that_parses_to_no_asks_is_treated_as_unreadable_not_as_a_permanent_refusal(
        self, venue: _Venue
    ) -> None:
        # A degraded CLOB reply can parse to an empty ask side. Refusing for
        # good on that would discard an entry that, before pricing existed,
        # simply rested as a GTC at its cap; it is handled like a failed read.
        venue.ask = None
        _run(_op(cap=0.30))
        assert venue.submitted[0].price == Decimal("0.30")

    def test_an_unreadable_book_keeps_the_cap_as_the_price_as_before(self, venue: _Venue) -> None:
        venue.book_readable = False
        _run(_op(cap=0.30))
        assert venue.submitted[0].price == Decimal("0.30")


class TestSizeIsWhatTheVenueReceives:
    def test_the_workers_fee_aware_minimum_clears_live_execution(self, venue: _Venue, monkeypatch) -> None:
        from contracts.order_minimum import min_viable_stake_usd

        monkeypatch.setenv("TRADING_MAX_SLIPPAGE_BPS", "250")
        venue.ask, venue.tick, venue.fee_rate = "0.586", "0.001", Decimal("0.05")
        floor = min_viable_stake_usd(
            Decimal("0.600"), ask=Decimal(venue.ask), min_order_size=5,
            fee_rate=venue.fee_rate, fee_exponent=1,
        )
        # The old $3.06 floor budgets only the limit-price fee and buys 4.99.
        with pytest.raises(ExecutionIntentRejected, match="below min order size"):
            _run(_op(cap=.6, stake=3.06))
        _run(_op(cap=.6, stake=float(floor)))
        assert floor == Decimal("3.07")
        assert venue.submitted[0].price == Decimal("0.600")
        assert venue.submitted[0].size >= 5

    def test_shares_are_floored_onto_the_size_grid_the_sdk_signs(self, venue: _Venue) -> None:
        # $10 at 0.30 is 33.333333 shares; the SDK floors to 33.33 before
        # signing, so booking 33.333333 reported a partial fill of a full order.
        venue.ask = "0.30"
        _run(_op(cap=0.30, stake=10.0))
        assert venue.submitted[0].size == Decimal("33.33")

    def test_the_grid_applies_when_the_book_cannot_be_read_too(self, venue: _Venue) -> None:
        venue.book_readable = False
        _run(_op(cap=0.30, stake=10.0))
        assert venue.submitted[0].size == Decimal("33.33")

    def test_the_constant_matches_the_sdks_own_rounding_for_every_documented_tick(self) -> None:
        from polymarket._internal.actions.orders.context import resolve_rounding_config

        from trading.sizing import POLYMARKET_SIZE_DECIMALS

        for tick in ("0.1", "0.01", "0.005", "0.0025", "0.001", "0.0001"):
            assert resolve_rounding_config(Decimal(tick)).size == POLYMARKET_SIZE_DECIMALS


class TestTheOnlyMinimumIsTheMarketsOwn:
    """No dollar constant: the floor is the market's stated minimum order size, at the price."""

    def test_a_stake_that_buys_the_markets_minimum_goes_through_whatever_its_dollar_size(self, venue: _Venue) -> None:
        # 5.5 shares at 0.10 clears the 5-share minimum; nothing here invents a $1 floor.
        venue.ask = "0.10"
        _run(_op(cap=0.30, stake=0.55))
        assert venue.submitted[0].size >= Decimal(5)

    def test_a_stake_under_the_markets_minimum_is_refused_before_an_order_exists(self, venue: _Venue) -> None:
        # $1 at 0.47 buys 2.12 shares of a 5-share market: the case that was refused live.
        venue.ask = "0.47"
        with pytest.raises(ExecutionIntentRejected, match="below min order size 5"):
            _run(_op(cap=0.50, stake=1.0))
        assert venue.submitted == []

    def test_the_minimum_is_whatever_the_venue_reports_for_that_market(self, venue: _Venue) -> None:
        venue.ask, venue.min_order_size = "0.47", Decimal(10)
        with pytest.raises(ExecutionIntentRejected, match="below min order size 10"):
            _run(_op(cap=0.50, stake=4.0))  # 8.5 shares: enough for 5, not for 10
        assert venue.submitted == []

    def test_a_market_that_does_not_report_its_minimum_is_refused_not_assumed(self, venue: _Venue) -> None:
        venue.min_order_size = None
        with pytest.raises(ExecutionIntentRejected, match="did not report a minimum order size"):
            _run(_op(cap=0.30, stake=20.0))
        assert venue.submitted == []

    def test_a_one_dollar_stake_is_not_refused_for_landing_a_cent_short_in_shares(self, venue: _Venue) -> None:
        # $1.00 at 0.15 floors to 6.66 shares = $0.999. The stake is what is checked.
        venue.ask = "0.15"
        _run(_op(cap=0.30, stake=1.0))
        assert venue.submitted[0].size == Decimal("6.66")

    def test_with_no_book_the_order_may_rest_so_the_floor_is_not_applied(self, venue: _Venue) -> None:
        # Unknown whether it takes; a resting bid may be smaller in dollars.
        venue.book_readable = False
        _run(_op(cap=0.10, stake=0.55))
        assert len(venue.submitted) == 1


class TestNonFiniteInputsNeverReachTheVenue:
    @pytest.mark.parametrize("stake", [float("nan"), float("inf"), float("-inf"), -5.0, 0.0])
    def test_a_stake_that_is_not_a_positive_number_is_refused(self, venue: _Venue, stake: float) -> None:
        # NaN compares false to everything, so ``stake <= 0`` let it through to a
        # Decimal that raised InvalidOperation, which is not a ValueError and
        # retried forever.
        with pytest.raises(ExecutionIntentRejected, match="invalid market, stake, or maximum price"):
            _run(_op(stake=stake))
        assert (venue.resolved, venue.submitted) == (0, [])

    @pytest.mark.parametrize("cap", [float("nan"), float("inf"), 0.0, 1.0, -0.2])
    def test_a_cap_outside_the_open_unit_interval_is_refused(self, venue: _Venue, cap: float) -> None:
        with pytest.raises(ExecutionIntentRejected):
            _run(_op(cap=cap))
        assert venue.submitted == []


class TestSizingFailuresAreRefusals:
    def test_a_stake_under_the_venue_minimum_is_a_refusal_not_a_retry(self, venue: _Venue) -> None:
        # 2 shares at 0.50 is under the 5-share minimum. A bare ValueError here
        # reached the drain loop's retry branch and looped without end.
        with pytest.raises(ExecutionIntentRejected, match="below min order size"):
            _run(_op(stake=1.0, cap=0.50))
        assert venue.submitted == []

    def test_the_refusal_is_one_the_drain_loop_does_not_retry(self) -> None:
        assert ExecutionIntentRejected in intent_processor._operation_rejections()


class TestAnOrderCarriesItsOwnDeadline:
    def test_expires_at_is_stamped_from_the_intent_ttl(self, venue: _Venue, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("time.time", lambda: 1_000_000.0)
        monkeypatch.setenv("ORDER_INTENT_TTL_S", "120")
        _run(_op())
        assert venue.submitted[0].expires_at == 1_000_120


class TestAnEntryDoesNotOutliveItsDecision:
    def test_an_entry_past_the_age_limit_is_refused_before_any_market_read(self, venue: _Venue) -> None:
        with pytest.raises(ExecutionIntentRejected, match="waited 1000s in the queue, past the 900s limit"):
            _run(_op(), age_s=1000.0)
        assert (venue.resolved, venue.submitted) == (0, [])

    def test_a_fresh_entry_goes_through(self, venue: _Venue) -> None:
        _run(_op(), age_s=10.0)
        assert len(venue.submitted) == 1

    def test_an_unknown_age_never_expires_an_entry(self, venue: _Venue) -> None:
        _run(_op())
        assert len(venue.submitted) == 1

    def test_the_limit_is_configurable_and_clamped(self, venue: _Venue, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("EXECUTION_INTENT_ENTRY_MAX_AGE_S", "60")
        with pytest.raises(ExecutionIntentRejected):
            _run(_op(), age_s=61.0)
        monkeypatch.setenv("EXECUTION_INTENT_ENTRY_MAX_AGE_S", "1")  # clamped up to 30
        _run(_op(), age_s=29.0)
        assert len(venue.submitted) == 1

    def test_an_order_already_sent_is_recovered_however_old_the_intent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The replay branch runs before the age check: an order that went out
        # must still be booked, only a NEW order is a bet on a stale price.
        prior = OrderRequest(token_id="tok", condition_id=CONDITION, side="BUY", price=Decimal("0.30"),
                             size=Decimal("66"), idempotency_key="k")
        store = SimpleNamespace(get_order_submission=lambda key: {"request": prior.model_dump(mode="json")})
        recovered: list[Any] = []

        async def replay(_store, **kw):
            return OrderRecord(id="o", exchange_order_id="x", token_id="tok", side="BUY", size=Decimal("66"),
                               correlation_id="c")

        async def commit(**kw):
            recovered.append(kw["requested"])

        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
        monkeypatch.setattr("trading.submissions.replay_submission", replay)
        monkeypatch.setattr("api.routers.internal_trading._commit_live_entry", commit)
        _run(_op(), age_s=999_999.0)
        assert recovered == [Decimal("66")]

    def test_a_stale_entry_does_not_stop_the_exit_in_the_same_intent(
        self, monkeypatch: pytest.MonkeyPatch, venue: _Venue
    ) -> None:
        # Only entries expire: a close that waited is still worth sending.
        from contracts.runtime.orders import OrderIntentV1

        config = SimpleNamespace(user_id="u1", agent_id="a1", trading_mode="live")
        monkeypatch.setattr("agents.store.AgentRegistry", lambda user_id: SimpleNamespace(get=lambda _a: config))
        monkeypatch.setattr("agents.lifecycle.push_current_open_positions", lambda *a, **k: None)
        sent: list[str] = []

        async def exit_(_registry, _config, operation):
            sent.append(operation["operation_id"])

        monkeypatch.setattr(intent_processor, "_exit", exit_)
        intent = OrderIntentV1(
            intent_id="i2", user_id="u1", agent_id="a1", trading_mode="live",
            operations=[
                {"operation_id": "enter-1", "kind": "enter", "condition_id": CONDITION, "side": "YES",
                 "stake_usd": 20.0, "max_entry_price": 0.30},
                {"operation_id": "exit-1", "kind": "exit", "position_id": "p1"},
            ],
        )
        rejected = asyncio.run(intent_processor._process_intent(intent, age_s=5000.0))
        assert (sent, [r["operation_id"] for r in rejected], venue.submitted) == (["exit-1"], ["enter-1"], [])


    def test_an_entry_that_aged_out_behind_an_earlier_operation_is_not_sent(
        self, monkeypatch: pytest.MonkeyPatch, venue: _Venue
    ) -> None:
        # Regression: the age was read once at claim, so time spent on earlier
        # operations never counted against a later entry.
        from contracts.runtime.orders import OrderIntentV1

        config = SimpleNamespace(user_id="u1", agent_id="a1", trading_mode="live")
        monkeypatch.setattr("agents.store.AgentRegistry", lambda user_id: SimpleNamespace(get=lambda _a: config))
        monkeypatch.setattr("agents.lifecycle.push_current_open_positions", lambda *a, **k: None)
        monkeypatch.setenv("EXECUTION_INTENT_ENTRY_MAX_AGE_S", "900")
        clock = [0.0]
        monkeypatch.setattr("time.monotonic", lambda: clock[0])

        async def slow_exit(_registry, _config, _operation):
            clock[0] += 20.0

        monkeypatch.setattr(intent_processor, "_exit", slow_exit)
        intent = OrderIntentV1(
            intent_id="i4", user_id="u1", agent_id="a1", trading_mode="live",
            operations=[
                {"operation_id": "exit-1", "kind": "exit", "position_id": "p1"},
                {"operation_id": "enter-1", "kind": "enter", "condition_id": CONDITION, "side": "YES",
                 "stake_usd": 20.0, "max_entry_price": 0.30},
            ],
        )
        rejected = asyncio.run(intent_processor._process_intent(intent, age_s=890.0))
        assert ([r["operation_id"] for r in rejected], venue.submitted) == (["enter-1"], [])

    def test_an_order_deadline_is_capped_at_the_decision_age_limit(
        self, venue: _Venue, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Regression: an entry 10s from the limit still got a full order TTL.
        monkeypatch.setattr("time.time", lambda: 1_000_000.0)
        monkeypatch.setenv("ORDER_INTENT_TTL_S", "120")
        monkeypatch.setenv("EXECUTION_INTENT_ENTRY_MAX_AGE_S", "900")
        _run(_op(), age_s=890.0)
        assert venue.submitted[0].expires_at == 1_000_010


class TestOutboxAge:
    def test_an_iso_stamp_with_z_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("time.time", lambda: 1_700_000_100.0)
        assert _age_seconds("2023-11-14T22:13:20Z") == pytest.approx(100.0)

    def test_a_naive_stamp_is_read_as_utc(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("time.time", lambda: 1_700_000_100.0)
        assert _age_seconds("2023-11-14T22:13:20") == pytest.approx(100.0)

    @pytest.mark.parametrize("bad", [None, "", "not a date"])
    def test_an_unreadable_stamp_means_do_not_expire(self, bad: Any) -> None:
        assert _age_seconds(bad) is None

    def test_a_stamp_in_the_future_is_zero_not_negative(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("time.time", lambda: 0.0)
        assert _age_seconds("2023-11-14T22:13:20Z") == 0.0

    def test_the_drain_loop_hands_each_intent_its_age(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from contracts.runtime.orders import OrderIntentV1

        seen: list[Any] = []

        async def process(_intent, *, age_s=None):
            seen.append(age_s)
            return []

        intent = OrderIntentV1(intent_id="i3", user_id="u1", agent_id="a1", trading_mode="live",
                               operations=[{"operation_id": "r", "kind": "reconcile"}])
        monkeypatch.setattr("time.time", lambda: 1_700_000_100.0)
        monkeypatch.setattr(intent_processor, "_process_intent", process)
        store = SimpleNamespace(
            list_pending_execution_intents=lambda limit: [{"intent_id": "i3"}],
            claim_execution_intent=lambda iid: {"intent_id": iid, "intent": intent.to_dict(),
                                                "created_at": "2023-11-14T22:13:20+00:00"},
            mark_execution_intent_complete=lambda *a, **k: None,
        )
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda require=False: store)
        asyncio.run(intent_processor.process_pending_execution_intents())
        assert seen == [pytest.approx(100.0)]


class TestEntryAgeLimitConfig:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("900", 900.0), ("1", 30.0), ("99999999", 86400.0), ("not a number", 900.0), ("", 900.0)],
    )
    def test_the_limit_clamps_and_a_garbage_value_is_the_default_never_off(
        self, monkeypatch: pytest.MonkeyPatch, raw: str, expected: float
    ) -> None:
        from trading.config import execution_intent_entry_max_age_s

        monkeypatch.setenv("EXECUTION_INTENT_ENTRY_MAX_AGE_S", raw)
        assert execution_intent_entry_max_age_s() == expected


class TestTheStakeIsABudgetForNotionalPlusTakerFee:
    """The exchange asks the wallet for notional + fee. A stake sized as notional alone came up short by the fee."""

    def test_the_live_rejection_is_reproduced_to_the_micro_pusd(self) -> None:
        # Measured 2026-11-20: 5 shares at 0.036 on a market whose feeSchedule.rate is 0.05 was rejected with
        # "balance: 0, order amount: 188670". 0.18 of notional + floor5(5 * 0.05 * 0.036 * 0.964) = 0.00867.
        from trading.sizing import taker_fee_per_share

        fee = (Decimal(5) * taker_fee_per_share(Decimal("0.036"), rate=Decimal("0.05"))).quantize(
            Decimal("0.00001"), rounding="ROUND_DOWN"
        )
        assert fee == Decimal("0.00867")
        assert int((Decimal("0.18") + fee) * 10**6) == 188670

    def test_a_market_with_a_fee_schedule_is_sized_so_notional_plus_fee_fits_the_stake(self, venue: _Venue) -> None:
        venue.fee_rate, venue.ask, venue.tick = Decimal("0.05"), "0.31", "0.01"
        _run(_op(cap=0.35, stake=200.0))
        order = venue.submitted[0]
        assert (order.price, order.size) == (Decimal("0.31"), Decimal("623.64"))  # 200 / 0.320695
        fee = (order.size * Decimal("0.05") * Decimal("0.31") * Decimal("0.69")).quantize(
            Decimal("0.00001"), rounding="ROUND_UP"
        )
        assert order.size * order.price + fee <= Decimal(200)

    def test_a_fee_free_market_spends_the_whole_stake(self, venue: _Venue) -> None:
        venue.fee_rate, venue.ask = Decimal(0), "0.31"
        _run(_op(cap=0.35, stake=200.0))
        assert venue.submitted[0].size == Decimal("645.16")  # 200 / 0.31

    def test_a_market_that_does_not_report_its_fee_is_refused_not_sized_on_an_assumed_rate(self, venue: _Venue) -> None:
        venue.fee_rate, venue.ask = None, "0.31"
        with pytest.raises(ExecutionIntentRejected, match="did not report this market's fee terms"):
            _run(_op(cap=0.35, stake=200.0))
        assert venue.submitted == []

    def test_the_fee_is_taken_at_the_worse_of_the_bid_and_the_ask_it_fills_at(self) -> None:
        # Above 0.5 the fee falls as the price rises, so an order that fills at an ask BELOW its bid pays more.
        from trading.sizing import polymarket_shares_within_budget

        at_bid = polymarket_shares_within_budget(
            stake_usd=100.0, price=Decimal("0.80"), ask=None, fee_rate=Decimal("0.05")
        )
        at_ask = polymarket_shares_within_budget(
            stake_usd=100.0, price=Decimal("0.80"), ask=Decimal("0.70"), fee_rate=Decimal("0.05")
        )
        assert at_ask < at_bid

    @pytest.mark.parametrize("rate", ["0", "0.01", "0.05", "0.07"])
    @pytest.mark.parametrize("stake", [1.0, 7.37, 100.0, 4_321.5])
    def test_across_every_price_the_all_in_cost_never_passes_the_stake_and_is_not_wastefully_below_it(
        self, rate: str, stake: float
    ) -> None:
        from trading.sizing import polymarket_shares_within_budget, taker_fee_per_share

        r, budget = Decimal(rate), Decimal(str(stake))
        for cents in range(2, 99):
            price = Decimal(cents) / 100
            try:
                shares = polymarket_shares_within_budget(stake_usd=stake, price=price, ask=price, fee_rate=r)
            except ValueError:
                assert budget / price < Decimal("0.02")  # only refused when not even 0.01 of a share fits
                continue
            fee_ps = taker_fee_per_share(price, rate=r)
            cost = shares * price + (shares * fee_ps).quantize(Decimal("0.00001"), rounding="ROUND_UP")
            assert cost <= budget
            assert (shares + Decimal("0.02")) * price + (shares + Decimal("0.02")) * fee_ps > budget

    def test_with_no_readable_book_the_fee_is_still_reserved_at_the_cap_price(self, venue: _Venue) -> None:
        # The cap may be marketable, so the fee may apply: the budget must hold whether the order rests or takes.
        venue.fee_rate, venue.book_readable = Decimal("0.05"), False
        _run(_op(cap=0.35, stake=200.0))
        order = venue.submitted[0]
        assert (order.price, order.size) == (Decimal("0.35"), Decimal("553.44"))  # 200 / (0.35 + 0.05 * 0.35 * 0.65)

    def test_a_fee_that_needs_rounding_up_cannot_push_the_cost_past_the_stake(self) -> None:
        # 100.01 shares at 0.31 cost 32.07270695 exactly, but the exchange rounds the fee UP to 5 decimals, which
        # lands 0.00000305 over. The closed-form answer is 100.01; the backstop steps down one grid step.
        from trading.sizing import polymarket_shares_within_budget

        shares = polymarket_shares_within_budget(
            stake_usd=32.07270695, price=Decimal("0.31"), ask=Decimal("0.31"), fee_rate=Decimal("0.05")
        )
        assert shares == Decimal("100.00")
        fee = (shares * Decimal("0.05") * Decimal("0.31") * Decimal("0.69")).quantize(
            Decimal("0.00001"), rounding="ROUND_UP"
        )
        assert shares * Decimal("0.31") + fee <= Decimal("32.07270695")

    def test_the_exponent_shapes_the_fee_curve_the_way_the_sdk_does(self) -> None:
        from trading.sizing import taker_fee_per_share

        # SDK adjust_buy_amount_for_fees: effective_rate = rate * (p * (1 - p)) ** exponent
        assert taker_fee_per_share(Decimal("0.5"), rate=Decimal("0.07"), exponent=Decimal(1)) == Decimal("0.0175")
        assert taker_fee_per_share(Decimal("0.5"), rate=Decimal("0.07"), exponent=Decimal(2)) == Decimal("0.004375")

    def test_a_markets_fee_schedule_is_read_from_the_sdk_model(self) -> None:
        from types import SimpleNamespace as NS

        from trading.markets.market_service import market_from_sdk

        sdk = NS(id="m", slug="s", condition_id="0xAB", question="q",
                 outcomes=NS(yes=NS(token_id="y"), no=NS(token_id="n")),
                 trading=NS(minimum_tick_size="0.01", minimum_order_size="5"),
                 state=NS(closed=False, accepting_orders=True))
        assert (market_from_sdk(sdk).fee_rate, market_from_sdk(sdk).fee_exponent) == (None, None)  # not reported
        sdk.fee_schedule = NS(rate=Decimal("0.05"), exponent=1, taker_only=True)
        info = market_from_sdk(sdk)
        assert (info.fee_rate, info.fee_exponent) == (Decimal("0.05"), Decimal("1"))
        sdk.fees_enabled = False
        assert market_from_sdk(sdk).fee_rate == Decimal(0)  # fees switched off outranks a stale schedule

    def test_fees_switched_off_on_the_trading_block_are_a_known_zero_fee(self) -> None:
        from types import SimpleNamespace as NS

        from trading.markets.market_service import market_from_sdk

        sdk = NS(id="m", slug="s", condition_id="0xAB", question="q",
                 outcomes=NS(yes=NS(token_id="y"), no=NS(token_id="n")),
                 trading=NS(minimum_tick_size="0.01", minimum_order_size="5",
                            fees_enabled=False, fee_schedule=None),
                 state=NS(closed=False, accepting_orders=True))
        info = market_from_sdk(sdk)
        assert (info.fee_rate, info.fee_exponent) == (Decimal(0), Decimal(1))


def test_a_new_position_takes_its_title_and_slug_from_the_resolved_market():
    from types import SimpleNamespace as NS

    from trading.domain.models import ExecutionMarket
    from trading.intent_processor import _entry_position

    market = ExecutionMarket(token_id="t", condition_id="0x1", question="Will X?", slug="will-x")
    request = NS(idempotency_key="k", condition_id="0x1", token_id="t")
    config = NS(user_id="u", agent_id="a")
    operation = {"stake_usd": 2.6, "side": "YES"}
    position = _entry_position(config, operation, request, 0.5, market=market)
    assert (position.title, position.slug) == ("Will X?", "will-x")
    named = _entry_position(config, {**operation, "question": "Q"}, request, 0.5, market=market)
    assert named.title == "Q"


class TestFloorToStep:
    @pytest.mark.parametrize(
        ("size", "step", "expected"),
        [
            ("10.9", "1", "10"),
            ("3.3339", "0.001", "3.333"),
            ("33.339", "0.01", "33.33"),
            ("0.009", "0.01", "0"),
            ("5", "0.01", "5"),
        ],
    )
    def test_a_size_is_floored_never_rounded_up_into_money(self, size: str, step: str, expected: str) -> None:
        assert floor_to_step(Decimal(size), Decimal(step)) == Decimal(expected)

    @pytest.mark.parametrize("step", [None, Decimal(0), Decimal("-1")])
    def test_no_usable_step_leaves_the_size_alone(self, step: Decimal | None) -> None:
        assert floor_to_step(Decimal("3.3339"), step) == Decimal("3.3339")

    def test_the_polymarket_grid_is_two_decimals(self) -> None:
        assert polymarket_size(Decimal("623.649")) == Decimal("623.64")
