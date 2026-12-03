"""Outcome-side pricing, sizing, ticks, and book VWAP. Pure — no SDK."""
from __future__ import annotations

from decimal import Decimal

import pytest

from trading.book import quote_for_size, resting_levels
from trading.pricing import (
    DEFAULT_MAX_SLIPPAGE_BPS,
    PriceOutOfRangeError,
    SlippageExceededError,
    assert_within_slippage,
    max_slippage_bps,
    outcome_price,
    round_to_tick,
    slippage_bps,
    yes_price_from_outcome,
)
from trading.sizing import (
    clob_status_is_matched,
    min_viable_stake_usd,
    normalize_side,
    shares_from_stake,
    take_profit_price,
)


class TestOutcomePrice:
    def test_yes_passes_the_quote_through(self) -> None:
        assert outcome_price(0.42, "yes") == Decimal("0.42")

    def test_no_is_one_minus_yes(self) -> None:
        assert outcome_price(0.42, "no") == Decimal("0.58")

    def test_round_trips_back_to_yes_terms(self) -> None:
        assert yes_price_from_outcome(outcome_price(0.42, "no"), "no") == Decimal("0.42")
        assert yes_price_from_outcome(outcome_price(0.42, "yes"), "yes") == Decimal("0.42")

    @pytest.mark.parametrize(("yes", "side"), [(0.0, "yes"), (1.0, "yes"), (1.0, "no")])
    def test_untradable_band_is_refused(self, yes: float, side: str) -> None:
        with pytest.raises(PriceOutOfRangeError):
            outcome_price(yes, side)


class TestRoundToTick:
    def test_buy_rounds_down_so_it_never_pays_more(self) -> None:
        assert round_to_tick(0.4567, Decimal("0.01"), side="BUY") == Decimal("0.45")

    def test_sell_rounds_up_so_it_never_asks_less(self) -> None:
        assert round_to_tick(0.4512, Decimal("0.01"), side="SELL") == Decimal("0.46")

    def test_absent_tick_falls_back_to_a_cent(self) -> None:
        assert round_to_tick(0.4567, None, side="BUY") == Decimal("0.45")

    def test_honours_a_finer_grid(self) -> None:
        assert round_to_tick(0.4567, Decimal("0.001"), side="BUY") == Decimal("0.456")

    def test_clamps_into_the_tradable_band(self) -> None:
        assert round_to_tick(0.0001, Decimal("0.01"), side="BUY") == Decimal("0.01")
        assert round_to_tick(0.99999, Decimal("0.01"), side="SELL") == Decimal("0.99")


class TestSlippage:
    def test_favourable_fills_report_zero(self) -> None:
        assert slippage_bps(Decimal("0.50"), Decimal("0.45"), side="BUY") == 0
        assert slippage_bps(Decimal("0.50"), Decimal("0.55"), side="SELL") == 0

    def test_buying_higher_is_adverse(self) -> None:
        assert slippage_bps(Decimal("0.50"), Decimal("0.51"), side="BUY") == 200

    def test_selling_lower_is_adverse(self) -> None:
        assert slippage_bps(Decimal("0.50"), Decimal("0.49"), side="SELL") == 200

    def test_within_the_ceiling_passes(self) -> None:
        assert_within_slippage(
            expected=Decimal("0.50"), actual=Decimal("0.51"), side="BUY", limit_bps=250
        )

    def test_beyond_the_ceiling_raises(self) -> None:
        with pytest.raises(SlippageExceededError):
            assert_within_slippage(
                expected=Decimal("0.50"), actual=Decimal("0.55"), side="BUY", limit_bps=250
            )

    def test_unparseable_limit_falls_back_to_the_default(self) -> None:
        assert max_slippage_bps(None) == DEFAULT_MAX_SLIPPAGE_BPS
        assert max_slippage_bps("nonsense") == DEFAULT_MAX_SLIPPAGE_BPS


class TestBookQuote:
    BOOK = {
        "asks": [
            {"price": "0.52", "size": "40"},
            {"price": "0.50", "size": "10"},
            {"price": "0.55", "size": "100"},
        ],
        "bids": [
            {"price": "0.48", "size": "20"},
            {"price": "0.49", "size": "5"},
        ],
    }

    def test_a_buy_lifts_the_cheapest_asks_first(self) -> None:
        levels = resting_levels(self.BOOK, side="BUY")
        assert [level.price for level in levels] == [
            Decimal("0.50"),
            Decimal("0.52"),
            Decimal("0.55"),
        ]

    def test_a_sell_hits_the_highest_bids_first(self) -> None:
        levels = resting_levels(self.BOOK, side="SELL")
        assert [level.price for level in levels] == [Decimal("0.49"), Decimal("0.48")]

    def test_vwap_walks_across_levels(self) -> None:
        quote = quote_for_size(self.BOOK, side="BUY", size=Decimal("20"))
        assert quote.vwap == Decimal("0.51")
        assert quote.best_price == Decimal("0.50")
        assert quote.depth_sufficient is True

    def test_thin_depth_is_reported_not_averaged_away(self) -> None:
        quote = quote_for_size(self.BOOK, side="SELL", size=Decimal("100"))
        assert quote.fillable_size == Decimal("25")
        assert quote.depth_sufficient is False

    def test_an_empty_book_yields_no_price(self) -> None:
        quote = quote_for_size({"asks": []}, side="BUY", size=Decimal("10"))
        assert quote.vwap is None
        assert quote.depth_sufficient is False

    def test_malformed_levels_are_dropped(self) -> None:
        book = {"asks": [{"price": "0", "size": "10"}, {"price": "x", "size": "5"}]}
        assert quote_for_size(book, side="BUY", size=Decimal("1")).vwap is None


def test_shares_from_stake_divides_usd_by_price() -> None:
    assert shares_from_stake(stake_usd=10, limit_price=0.10) == Decimal("100")


def test_shares_respects_min_order_size() -> None:
    sized = shares_from_stake(
        stake_usd=10, limit_price=0.09, min_order_size=Decimal("5")
    )
    assert sized == Decimal("111.111111")
    assert sized >= Decimal("5")


def test_shares_from_stake_does_not_snap_a_dollar_four_no_to_five_shares() -> None:
    sized = shares_from_stake(
        stake_usd=1.04, limit_price=0.12, min_order_size=Decimal("5")
    )
    assert sized == Decimal("8.666666")
    assert sized != Decimal("5")


def test_shares_below_min_raises() -> None:
    with pytest.raises(ValueError):
        shares_from_stake(stake_usd=1, limit_price=0.50, min_order_size=Decimal("10"))


def test_min_viable_stake_is_the_markets_own_minimum_at_the_price() -> None:
    # No dollar constant: 5 shares at 12 cents is 60 cents, and that is the floor.
    assert min_viable_stake_usd(0.12, min_order_size=5, fee_rate=0) == Decimal("0.60")
    assert min_viable_stake_usd(0.88, min_order_size=5, fee_rate=0) == Decimal("4.40")
    assert min_viable_stake_usd(0.47, min_order_size=10, fee_rate=0) == Decimal("4.70")


def test_min_viable_stake_includes_the_markets_own_taker_fee() -> None:
    # 5 x 0.47 = 2.35, plus 5 x 0.05 x (0.47 x 0.53) = 0.06228 of fee.
    assert min_viable_stake_usd(
        0.47, min_order_size=5, fee_rate=0.05, fee_exponent=1
    ) == Decimal("2.42")


def test_min_viable_stake_has_no_default_for_what_the_venue_did_not_report() -> None:
    with pytest.raises(ValueError):
        min_viable_stake_usd(0.47, min_order_size=None, fee_rate=0)
    with pytest.raises(ValueError):
        min_viable_stake_usd(0.47, min_order_size=5, fee_rate=None)
    with pytest.raises(ValueError):  # a fee with no exponent is an incomplete schedule
        min_viable_stake_usd(0.47, min_order_size=5, fee_rate=0.05)
    with pytest.raises(ValueError):
        min_viable_stake_usd(0.47, min_order_size=0, fee_rate=0)


@pytest.mark.parametrize("ask,limit,expected", [(".586", ".600", "3.07"), (".47", ".48", "2.47")])
def test_minimum_budgets_the_same_fee_as_live_share_sizing(ask, limit, expected):
    from trading.sizing import polymarket_shares_within_budget

    floor = min_viable_stake_usd(
        Decimal(limit), ask=Decimal(ask), min_order_size=5, fee_rate=Decimal(".05"), fee_exponent=1,
    )
    assert floor == Decimal(expected)
    assert polymarket_shares_within_budget(
        stake_usd=float(floor), price=Decimal(limit), ask=Decimal(ask), fee_rate=Decimal(".05"),
    ) >= 5
    assert polymarket_shares_within_budget(
        stake_usd=float(floor - Decimal(".01")), price=Decimal(limit), ask=Decimal(ask), fee_rate=Decimal(".05"),
    ) < 5


@pytest.mark.parametrize("ask", [0, 1, -0.1, float("nan"), float("inf"), True])
def test_minimum_rejects_invalid_explicit_asks(ask):
    with pytest.raises(ValueError, match="ask"):
        min_viable_stake_usd(.6, ask=ask, min_order_size=5, fee_rate=0)


def test_take_profit_only_when_set() -> None:
    assert take_profit_price([]) is None
    assert take_profit_price([{"type": "stop_loss", "threshold": 0.2}]) is None
    assert take_profit_price([{"type": "take_profit", "threshold": 0.65}]) == 0.65


def test_yes_no_not_buy_sell() -> None:
    assert normalize_side("YES") == "yes"
    assert normalize_side("NO") == "no"
    assert normalize_side("buy") == "yes"


def test_clob_ack_is_not_a_fill() -> None:
    assert clob_status_is_matched("live", 0) is False
    assert clob_status_is_matched("matched", 0) is True
    assert clob_status_is_matched("live", "12") is True
