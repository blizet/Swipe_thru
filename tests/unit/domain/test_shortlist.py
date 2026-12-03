"""Which discovered markets survive to Reasoning, and what Reasoning forwards."""
from __future__ import annotations

from types import SimpleNamespace

from orchestrator.loop import shortlist

from tests.unit.orchestrator.conftest import make_wake_state

from orchestrator.loop.state import BookContext

from orchestrator.loop.state import MarketRegistry


def _row(**over):
    row = {
        "conditionId": "0x1",
        "question": "Will X?",
        "liquidity_usd": 50_000,
        "rollingMetrics": {"volume_1d": 9_000},
    }
    row.update(over)
    return row


def _market_board(n, *, start=1):
    markets = {
        f"0x{i}": _row(conditionId=f"0x{i}", rollingMetrics={"volume_1d": 1_000 * i})
        for i in range(start, start + n)
    }
    return markets


def test_a_thin_book_is_dead_whatever_the_quote_says() -> None:
    dead, reason = shortlist.is_dead(_row(liquidity_usd=1_500))
    assert dead is True
    assert "liquidity" in reason


def test_a_market_with_no_flow_yesterday_is_dead() -> None:
    dead, reason = shortlist.is_dead(_row(rollingMetrics={"volume_1d": 10}))
    assert dead is True
    assert "24h volume" in reason


def test_an_absent_volume_field_is_unknown_not_zero() -> None:
    """The doctrine tells the model to read a missing volume as no flow. That is
    sound advice for a judgement and unsound as a silent mechanical delete: the
    field is also missing on rows a provider simply did not enrich."""
    dead, _reason = shortlist.is_dead(
        {"conditionId": "0x1", "liquidity_usd": 50_000}
    )
    assert dead is False


def test_a_closed_market_is_dead_at_any_price() -> None:
    assert shortlist.is_dead(_row(closed=True))[0] is True
    assert shortlist.is_dead(_row(status="resolved"))[0] is True


def test_the_lifetime_total_can_never_stand_in_for_yesterday() -> None:
    """The flat volume24hr alias borrows the lifetime figure when the venue
    reported no 24-hour flow, which prints a huge number on exactly the dead
    markets this filter exists to remove."""
    row = _row(rollingMetrics={"volume_1d": 5}, volume24hr=52_000_000)
    assert shortlist.volume_1d_usd(row) == 5.0
    assert shortlist.is_dead(row)[0] is True


def test_a_held_market_is_never_dropped() -> None:
    """Whatever its book looks like now, the agent has money in it and has to be
    able to argue its way out."""
    state = make_wake_state(book=BookContext(positions=[{"condition_id": "0x1"}]), markets=MarketRegistry(rows={"0x1": _row(liquidity_usd=10)}))
    keep, rejected = shortlist.build(state)
    assert keep == ["0x1"]
    assert rejected == []


def test_a_focused_market_survives_the_filter() -> None:
    """A stage that named a market is asking about that market. Answering "it
    looked thin so I dropped it" is worse than showing it with its numbers."""
    state = make_wake_state(book=BookContext(positions=[]), markets=MarketRegistry(rows={"0x1": _row(liquidity_usd=10)}))
    keep, _rejected = shortlist.build(state, focus_ids=["0x1"])
    assert keep == ["0x1"]


def test_every_live_market_is_passed_on_without_a_cap() -> None:
    """Harness contract: Load Context removes dead markets and passes ALL the
    rest to Reasoning — a wide sweep's fifteen live rows must not shrink to a
    default handful."""
    markets = _market_board(15) | {"0xdead": _row(conditionId="0xdead", closed=True)}
    state = make_wake_state(book=BookContext(positions=[]), markets=MarketRegistry(rows=markets))

    keep, rejected = shortlist.build(state)

    assert len(keep) == 15
    assert "0xdead" not in keep
    assert any(r["condition_id"] == "0xdead" for r in rejected)


def test_a_live_market_is_never_rejected_as_outside_the_top() -> None:
    """A market that clears the dead-filter is forwarded; nothing is dropped
    merely for ranking below the most tradeable few."""
    markets = _market_board(12, start=1)
    state = make_wake_state(book=BookContext(positions=[]), markets=MarketRegistry(rows=markets))

    keep, rejected = shortlist.build(state)

    assert len(keep) == 12
    assert rejected == []
    assert keep[0] == "0x12", "most tradeable first"


def test_nothing_is_removed_from_the_market_dict() -> None:
    """state.markets is read for pricing, grounding, exits and commit
    enrichment. Dropping a row there breaks a market the agent HOLDS."""
    markets = {"0x1": _row(liquidity_usd=10), "0x2": _row(conditionId="0x2")}
    state = make_wake_state(book=BookContext(positions=[]), markets=MarketRegistry(rows=markets))

    shortlist.build(state)

    assert set(markets) == {"0x1", "0x2"}


def _cand(cid):
    return {"condition_id": cid}


def _state(markets, *, held=(), focus=()):
    """A state whose ``shortlist`` matches what ``build`` produces in the loop:
    rank-ordered live markets, holdings and focus attached separately."""
    inner = make_wake_state(book=BookContext(positions=[{"condition_id": c} for c in held]), markets=MarketRegistry(rows=markets))
    shortlist_ids, _rejected = shortlist.build(inner)
    return make_wake_state(book=BookContext(positions=list(inner.book.positions)), markets=MarketRegistry(rows=markets, shortlist=shortlist_ids, focus_market_ids=list(focus)))


def test_forward_hands_decision_reasonings_named_candidates_in_order() -> None:
    """The board is the model's own top markets, in the model's order — not the
    mechanical tradeability ranking — and markets it did not name stay out."""
    markets = _market_board(8)
    state = _state(markets)
    board = shortlist.forward(
        state, candidates=[_cand("0x3"), _cand("0x7"), _cand("0x2")]
    )
    assert board == ["0x3", "0x7", "0x2"]


def test_forward_skips_candidates_that_are_not_on_the_list() -> None:
    """A candidate naming a market the dead-filter removed, or that otherwise is
    not in front of Decision, cannot smuggle it onto the board."""
    markets = _market_board(5)
    state = _state(markets)
    board = shortlist.forward(state, candidates=[_cand("0xnope"), _cand("0x2")])
    assert board == ["0x2"]


def test_forward_pins_held_markets_the_model_did_not_name() -> None:
    """Decision must be able to argue an exit: a held market survives onto the
    board even when Reasoning omitted it from its candidates."""
    markets = _market_board(6)
    state = _state(markets, held=("0x1",))
    board = shortlist.forward(state, candidates=[_cand("0x5")])
    assert "0x1" in board
    assert len(board) == 2


def test_forward_pins_focused_markets_the_model_did_not_name() -> None:
    markets = _market_board(6)
    state = _state(markets, focus=("0x2",))
    board = shortlist.forward(state, candidates=[_cand("0x6")])
    assert "0x2" in board


def test_forward_caps_the_board_at_ten() -> None:
    """Harness contract: Reasoning shares at most 10 markets with Decision."""
    markets = _market_board(14)
    state = _state(markets)
    board = shortlist.forward(
        state, candidates=[_cand(f"0x{i}") for i in range(14, 0, -1)]
    )
    assert board == [f"0x{i}" for i in range(14, 4, -1)]
    assert len(board) == 10


def test_forward_pins_beat_the_last_candidate_when_the_board_is_full() -> None:
    """The cap stays fixed at ten: a pinned market the model forgot takes the
    slot of its last-named candidate instead of growing the board."""
    markets = _market_board(12)
    state = _state(markets, held=("0x12",))
    board = shortlist.forward(
        state, candidates=[_cand(f"0x{i}") for i in range(1, 11)]
    )

    assert len(board) == 10
    assert "0x12" in board
    assert board[-1] == "0x12"
    assert "0xa" not in board


def test_forward_falls_back_to_tradeability_order_without_candidates() -> None:
    """A Reasoning reply that names nothing (unstructured output) still leaves
    Decision a board — the most tradeable markets, in rank order."""
    markets = _market_board(14)
    state = _state(markets)
    board = shortlist.forward(state, candidates=None)
    assert board == [f"0x{i}" for i in range(14, 4, -1)]
    assert len(board) == 10


# ---------------------------------------------------------------------------
# Floors scale with the agent's own size; a reported 0 is not a reading
# ---------------------------------------------------------------------------


def _sized_state(markets, *, capital: float, max_stake_fraction: float):
    from contracts.agent.scoring_policy import ScoringPolicy
    from orchestrator.agent.bankroll import Bankroll

    from tests.unit.orchestrator.conftest import make_config

    return make_wake_state(
        config=make_config(
            scoring_policy=ScoringPolicy(
                starting_capital_usd=capital, max_stake_fraction=max_stake_fraction
            )
        ),
        book=BookContext(positions=[], bankroll=Bankroll(starting_capital_usd=capital)),
        markets=MarketRegistry(rows=markets),
    )


def test_a_zero_liquidity_is_unreported_not_an_empty_book() -> None:
    """Discovery coerces a liquidity the provider did not send to 0.0, so a zero
    is the same as an absent field: unknown demotes, it never removes."""
    row = _row(liquidity_usd=0, rollingMetrics={"volume_1d": 5_000})
    assert shortlist.liquidity_usd(row) is None
    assert shortlist.is_dead(row)[0] is False


def test_a_zero_liquidity_with_no_flow_is_still_dead() -> None:
    """A market that truly has no book has no flow either: the volume floor
    still removes it once liquidity stops doing so."""
    dead, reason = shortlist.is_dead(_row(liquidity_usd=0, rollingMetrics={"volume_1d": 0}))
    assert dead is True
    assert "24h volume" in reason


def test_floors_scale_with_the_largest_stake_and_stay_within_bounds() -> None:
    # $40 at 84%: a $33.60 stake. 3x is under the $250 minimum; 1x under $50.
    small = _sized_state({}, capital=40.0, max_stake_fraction=0.84)
    assert shortlist.floors_for(small) == (250.0, 50.0)
    # $500 at 50%: a $250 stake -> 3x = $750 of liquidity, 1x = $250 of volume.
    medium = _sized_state({}, capital=500.0, max_stake_fraction=0.5)
    assert shortlist.floors_for(medium) == (750.0, 250.0)
    # $10,000 at 25%: capped at the fixed floors every agent used before.
    large = _sized_state({}, capital=10_000.0, max_stake_fraction=0.25)
    assert shortlist.floors_for(large) == (2_000.0, 1_000.0)


def test_an_agent_of_unknown_size_keeps_the_strictest_floors() -> None:
    state = make_wake_state(book=BookContext(positions=[]), markets=MarketRegistry(rows={}))
    assert shortlist.floors_for(state) == (
        shortlist.MAX_LIQUIDITY_FLOOR_USD,
        shortlist.MAX_VOLUME_1D_FLOOR_USD,
    )


def test_a_thin_live_book_survives_for_a_small_agent_but_not_a_large_one() -> None:
    """Regression: a $1,006 / $917-a-day ceasefire market was dropped for a $40
    agent whose whole stake it absorbs many times over."""
    markets = {"0xthin": _row(conditionId="0xthin", liquidity_usd=1_006, rollingMetrics={"volume_1d": 917})}

    keep, rejected = shortlist.build(_sized_state(markets, capital=40.0, max_stake_fraction=0.84))
    assert keep == ["0xthin"] and rejected == []

    keep, rejected = shortlist.build(_sized_state(markets, capital=10_000.0, max_stake_fraction=0.25))
    assert keep == []
    assert rejected[0]["reason"] == "liquidity 1,006 < 2,000"
