from types import SimpleNamespace
from decimal import Decimal
import pytest

from contracts.order_minimum import min_viable_stake_usd
from contracts.agent.scoring_policy import ScoringPolicy
from orchestrator.agent.bankroll import Bankroll
from orchestrator.loop.state import WakeState, Decision, MarketEntry
from orchestrator.loop.decision import _fill_metrics, clamp_stake, _scale_for_memory_hop
from orchestrator.loop.vetoes import apply_factual_vetoes
from agents.settlement import _book_entry


def state_for(price, *, side="NO", stake=1):
    e = MarketEntry(
        condition_id="0x1",
        side=side,
        estimated_probability=0.8,
        confidence=0.9,
        stake_usd=stake,
        proposed_stake_usd=stake,
        max_entry_price=price,
        exit_conditions=[
            {"type": "take_profit", "threshold": 0.8},
            {"type": "stop_loss", "threshold": 0.1},
        ],
    )
    yes = price if side == "YES" else round(1 - price, 6)
    row = {
        "conditionId": "0x1",
        "outcomePrices": [yes, 1 - yes],
        "yes_ask": yes,
        "no_ask": 1 - yes,
        "fee_rate": 0,
        "min_order_size": 5,
    }
    s = WakeState(
        config=SimpleNamespace(trading_mode="paper", scoring_policy=ScoringPolicy())
    )
    s.decision = Decision(act="enter", entries=[e])
    s.markets.rows["0x1"] = row
    s.trails.id_registry["condition_id"] = {"0x1"}
    s.book.bankroll = Bankroll(starting_capital_usd=40)
    _fill_metrics(e, s)
    return s, e


@pytest.mark.parametrize("price", [0.47, 0.40, 0.47])
@pytest.mark.parametrize("mode", ["paper", "live"])
def test_refused_entries_replayed_through_worker_veto(price, mode):
    s, e = state_for(price)
    s.config.trading_mode = mode
    apply_factual_vetoes(s)
    assert e.veto_reason == "below_venue_minimum"
    # The entry's own cap is the price, and it binds the live slippage allowance.
    bid = min(price * (1.025 if mode == "live" else 1.0), price)
    assert f"${5 * bid:.2f}" in e.veto_detail
    assert not s.decision.kept_entries


def test_live_floor_is_not_inflated_by_a_generous_cap():
    s, e = state_for(0.47)
    s.config.trading_mode = "live"
    e.max_entry_price = 0.60
    _fill_metrics(e, s)
    assert e.venue_minimum_stake_usd == 2.41
    s.config.trading_mode = "paper"
    _fill_metrics(e, s)
    assert e.venue_minimum_stake_usd == 2.35


def test_a_cheap_side_under_a_generous_cap_is_floored_at_its_own_ask():
    from orchestrator.trading.decision_sizing import entry_minimum_stake

    market = {"outcomePrices": [0.2, 0.8], "yes_ask": 0.20, "no_ask": 0.80, "fee_rate": 0, "min_order_size": 5}
    paper, _ = entry_minimum_stake(market, "YES", 0.60, live=False)
    live, side_price = entry_minimum_stake(market, "YES", 0.60, live=True)
    assert side_price == 0.2
    assert paper == 1.0
    assert 1.0 < live <= 1.03


def test_a_cap_at_or_past_one_does_not_make_the_floor_unknown():
    from orchestrator.trading.decision_sizing import entry_minimum_stake

    market = {"outcomePrices": [0.99, 0.01], "yes_ask": 0.99, "no_ask": 0.01, "fee_rate": 0, "min_order_size": 5}
    for cap in (1.0, 1.5):
        floor, side_price = entry_minimum_stake(market, "YES", cap, live=True)
        assert side_price == 0.99
        assert floor is not None


def test_exact_five_share_budget_passes():
    s, e = state_for(0.47, stake=2.35)
    apply_factual_vetoes(s)
    assert e.kept


@pytest.mark.parametrize(
    "available,capital,raised", [(40, 40, True), (2, 40, False), (40, 5, False)]
)
def test_clamp_raises_only_inside_all_risk_ceilings(available, capital, raised):
    s, e = state_for(0.47)
    clamp_stake(
        e, s.config, equity_usd=capital, available_usd=available, committed_usd=0
    )
    assert (e.stake_usd >= 2.35) == raised


def test_memory_discount_keeps_a_viable_order_at_its_side_floor():
    _, e = state_for(0.47, stake=2.35)
    e.memory_hop = 3
    _scale_for_memory_hop(e)
    assert e.stake_usd == 2.35


@pytest.mark.parametrize("price", [0.47, 0.40])
@pytest.mark.parametrize("side", ["YES", "NO"])
def test_paper_refuses_same_undersized_entries(price, side, caplog):
    operation = {
        "condition_id": "0x1",
        "entry_price": price if side == "YES" else 1 - price,
        "side": side,
        "stake_usd": 1,
        "min_order_size": 5,
        "fee_rate": 0,
    }
    assert (
        _book_entry(SimpleNamespace(), operation, [], run_id="r", trigger_id="t")
        is None
    )
    assert "below_venue_minimum" in caplog.text


@pytest.mark.parametrize("missing", ["min_order_size", "fee_rate"])
def test_paper_does_not_book_on_an_assumed_minimum(missing, caplog):
    operation = {
        "condition_id": "0x1",
        "entry_price": 0.47,
        "side": "YES",
        "stake_usd": 50,
        "min_order_size": 5,
        "fee_rate": 0,
    }
    del operation[missing]
    assert (
        _book_entry(SimpleNamespace(), operation, [], run_id="r", trigger_id="t")
        is None
    )
    assert "no_venue_minimum" in caplog.text


@pytest.mark.parametrize("dropped", ["min_order_size", "fee_rate"])
def test_a_market_that_does_not_state_its_terms_is_vetoed_not_guessed(dropped):
    s, e = state_for(0.47, stake=50)
    del s.markets.rows["0x1"][dropped]
    apply_factual_vetoes(s)
    assert e.veto_reason == "no_venue_minimum"
    assert not s.decision.kept_entries


def test_a_fee_with_no_exponent_is_an_incomplete_schedule():
    s, e = state_for(0.47, stake=50)
    s.markets.rows["0x1"].update({"fee_rate": 0.05})
    apply_factual_vetoes(s)
    assert e.veto_reason == "no_venue_minimum"


def test_the_floor_is_the_markets_own_terms_not_a_constant():
    s, e = state_for(0.47)
    s.markets.rows["0x1"].update({"min_order_size": 10})
    apply_factual_vetoes(s)
    assert e.venue_minimum_stake_usd == 4.7
    s, e = state_for(0.47)
    s.markets.rows["0x1"].update({"fee_rate": 0.05, "fee_exponent": 1})
    apply_factual_vetoes(s)
    assert e.venue_minimum_stake_usd == 2.42


def test_a_cheap_side_is_not_held_to_a_dollar_the_venue_never_stated():
    # 5 shares at 12 cents is 60 cents; a $0.60 stake is a legal order.
    s, e = state_for(0.12, side="YES", stake=0.60)
    apply_factual_vetoes(s)
    assert e.venue_minimum_stake_usd == 0.6
    assert e.kept


def test_the_worker_stamps_the_markets_terms_on_both_modes_operations():
    from orchestrator.loop.commit import _with_venue_terms

    s, e = state_for(0.47, stake=2.35)
    op = {}
    assert _with_venue_terms(s, e, op)
    assert op == {"min_order_size": 5.0, "fee_rate": 0.0, "fee_exponent": 1.0}
    del s.markets.rows["0x1"]["min_order_size"]
    assert not _with_venue_terms(s, e, {})


def test_fee_budget_floor_is_sufficient_for_live_share_arithmetic():
    from trading.sizing import polymarket_shares_within_budget

    floor = min_viable_stake_usd(0.47, min_order_size=5, fee_rate=0.07, fee_exponent=1)
    assert floor > Decimal("2.35")
    assert (
        polymarket_shares_within_budget(
            stake_usd=float(floor),
            price=Decimal(".47"),
            ask=Decimal(".47"),
            fee_rate=Decimal(".07"),
        )
        >= 5
    )


def test_custom_share_minimum():
    assert min_viable_stake_usd(0.47, min_order_size=10, fee_rate=0) == Decimal("4.70")


@pytest.mark.parametrize("side", ["YES", "NO"])
def test_live_entry_floor_keeps_the_held_side_ask_for_fee_sizing(monkeypatch, side):
    from orchestrator.trading.decision_sizing import entry_minimum_stake
    from trading.sizing import polymarket_shares_within_budget

    monkeypatch.delenv("TRADING_MAX_SLIPPAGE_BPS", raising=False)
    yes = .586 if side == "YES" else .414
    market = {"yes_ask": yes, "no_ask": round(1 - yes, 6),
              "min_order_size": 5, "fee_rate": .05, "fee_exponent": 1}
    floor, ask = entry_minimum_stake(market, side, .6, live=True)
    assert ask == .586
    assert floor == 3.07
    assert polymarket_shares_within_budget(
        stake_usd=floor, price=Decimal(".600"), ask=Decimal(str(ask)), fee_rate=Decimal(".05"),
    ) >= 5


@pytest.mark.parametrize(
    "price,probability,confidence",
    [(0.47, 0.60, 0.70), (0.47, 0.64, 0.70), (0.40, 0.52, 0.66)],
)
def test_original_three_live_intents_through_commit_sizing(
    price, probability, confidence
):
    from orchestrator.loop.commit import size_and_veto

    state, entry = state_for(price)
    entry.estimated_probability = probability
    entry.confidence = confidence
    size_and_veto(state)
    assert entry.stake_usd != 1 or entry.veto_reason == "below_venue_minimum"
    assert not entry.kept or entry.stake_usd >= 5 * price
