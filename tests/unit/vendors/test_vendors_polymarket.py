"""Polymarket market tools: executable quotes on cards, smart-money fallback, bulk snapshots.

Network seams are replaced: ``polymarket_book.quotes`` and Predexon's
``find_markets`` / ``get_market_snapshot(s)`` are scripted, so no socket opens.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from vendors.polymarket import book as polymarket_book
from vendors.polymarket import smart as polymarket_smart
from vendors.polymarket import tools

POLY = "0x" + "cd" * 32


def _envelope(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"tool": "find_markets", "success": True, "status": "complete", "data": rows, "error": None}


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {"quotes": {}, "rows": [{"conditionId": POLY, "outcomePrices": [0.42, 0.58]}]}

    async def poly_find(**_kwargs: Any) -> dict[str, Any]:
        return _envelope(state["rows"])

    async def quotes(ids: list[str], *, timeout_s: float) -> dict[str, dict[str, Any]]:
        return {cid: state["quotes"][cid] for cid in ids if cid in state["quotes"]}

    async def poly_snapshots(*, condition_ids: list[str]) -> dict[str, Any]:
        return {
            "tool": "get_market_snapshots",
            "success": True,
            "data": {"markets": {cid: {"conditionId": cid} for cid in condition_ids[:1]}, "errors": {}},
        }

    monkeypatch.setattr(tools.predexon_tools, "find_markets", poly_find)
    monkeypatch.setattr(tools.predexon_tools, "get_market_snapshots", poly_snapshots)
    monkeypatch.setattr(tools.polymarket_book, "quotes", quotes)
    return state


def test_a_polymarket_row_carried_mids_but_no_executable_ask(scripted) -> None:
    scripted["quotes"][POLY] = polymarket_book.quote_fields({"bestBid": 0.41, "bestAsk": 0.43, "spread": 0.02})
    envelope = asyncio.run(tools.find_markets(query="btc touch", limit=4))
    row = envelope["data"][0]
    assert (row["yes_ask"], row["no_ask"], row["yes_bid"], row["no_bid"]) == (0.43, 0.59, 0.41, 0.57)
    assert polymarket_book.book_depth(
        {"asks": [{"price": "0.43", "size": "100"}], "bids": [{"price": "0.41", "size": "200"}]}
    ) == {"yes_ask_depth_usd": 43.0, "no_ask_depth_usd": 82.0}


def test_a_row_gamma_does_not_answer_for_keeps_its_mid_prices(scripted) -> None:
    envelope = asyncio.run(tools.find_markets(query="btc touch", limit=4))
    assert envelope["data"] == [{"conditionId": POLY, "outcomePrices": [0.42, 0.58]}]


def test_a_slow_search_answers_with_what_predexon_returned(scripted, monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow_quotes(ids: list[str], *, timeout_s: float) -> dict[str, Any]:
        await asyncio.Event().wait()
        return {}

    monkeypatch.setattr(tools.polymarket_book, "quotes", slow_quotes)
    monkeypatch.setattr(tools, "_FIND_MARKETS_BUDGET_S", 0.05)
    envelope = asyncio.run(tools.find_markets(query="btc touch", limit=4))
    assert envelope["success"] is True
    assert [row["conditionId"] for row in envelope["data"]] == [POLY]


def test_a_bulk_snapshot_names_what_it_could_not_read(scripted, monkeypatch: pytest.MonkeyPatch) -> None:
    other = "0x" + "ab" * 32

    async def snapshots(*, condition_ids: list[str]) -> dict[str, Any]:
        return {
            "success": True,
            "data": {"markets": {POLY: {"conditionId": POLY}}, "errors": {other: "not listed"}},
        }

    monkeypatch.setattr(tools.predexon_tools, "get_market_snapshots", snapshots)
    data = asyncio.run(tools.get_market_snapshots(condition_ids=[POLY, other, POLY]))["data"]
    assert sorted(data["markets"]) == [POLY]
    assert data["errors"] == {other: "not listed"}


def test_a_bulk_snapshot_without_a_valid_id_is_an_invalid_input_error() -> None:
    envelope = asyncio.run(tools.get_market_snapshots(condition_ids=["nonsense", ""]))
    assert (envelope["success"], envelope["code"]) == (False, "invalid_input")


def test_a_side_with_nothing_on_offer_was_quoted_as_a_one_dollar_ask() -> None:
    # Gamma reports bestAsk 1 for an empty side; it reached the agent as an ask it could not beat.
    assert "yes_ask" not in polymarket_book.quote_fields({"bestBid": 0.967, "bestAsk": 1})
    quote = polymarket_book.book_quote({"asks": [], "bids": [{"price": "0.972", "size": "36.1"}]})
    assert (quote["yes_ask"], quote["no_ask"], quote["yes_ask_depth_usd"]) == (None, 0.028, 0.0)


def test_a_plan_refused_smart_money_read_left_the_agent_with_no_lean_at_all() -> None:
    board = {"0xa": {"rank": 3, "pnl": 9e5, "name": "a"}, "0xb": {"rank": 40, "pnl": 2e5, "name": "b"}}
    holders = [
        {"holders": [{"proxyWallet": "0xA", "outcomeIndex": 1, "amount": 900}, {"proxyWallet": "0xc", "outcomeIndex": 0, "amount": 5000}]},
        {"holders": [{"proxyWallet": "0xb", "outcomeIndex": 1, "amount": 100}]},
    ]
    view = polymarket_smart.positioning(holders, board)["positioning"]
    assert (view["smart_wallet_count"], view["smart_no_shares"], view["smart_yes_shares"], view["smart_lean"]) == (
        2,
        1000.0,
        0,
        "no",
    )


def test_a_plan_refused_smart_activity_scan_ranked_nothing() -> None:
    positions = {
        "0xa": [
            {"conditionId": "0xM1", "title": "M1", "curPrice": 0.4, "outcomeIndex": 0, "currentValue": 100},
            {"conditionId": "0xM2", "title": "M2", "curPrice": 0.5, "outcomeIndex": 1, "currentValue": 9000},
            {"conditionId": "0xDONE", "title": "settled", "curPrice": 1, "redeemable": True, "currentValue": 1},
        ],
        "0xb": [{"conditionId": "0xm1", "title": "M1", "curPrice": 0.41, "outcomeIndex": 1, "currentValue": 50}],
    }
    ranked = polymarket_smart.rank_activity(positions)
    assert [(m["condition_id"], m["smart_wallet_count"], m["smart_yes_wallets"], m["smart_no_wallets"]) for m in ranked] == [
        ("0xm1", 2, 1, 1),
        ("0xm2", 1, 0, 1),
    ]


def test_news_source_codes_keep_their_case_and_are_matched_case_insensitively(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 6551 API matches source codes case-sensitively; ``news`` codes are
    capitalised and ``listing`` codes lowercase. Lowercasing every code made
    every ``news`` source filter return nothing."""
    from vendors import opennews

    assert opennews._engine_types_dict({"News": ["Bloomberg", "reuters"]}) == {"news": ["Bloomberg", "reuters"]}
    assert opennews._engine_types_dict("listing:upbit,Bithumb") == {"listing": ["upbit", "Bithumb"]}

    async def types() -> dict[str, Any]:
        return {
            "success": True,
            "data": [
                {"engine_type": "news", "news_type": "Bloomberg"},
                {"engine_type": "news", "news_type": "Reuters"},
                {"engine_type": "listing", "news_type": "upbit"},
            ],
        }

    monkeypatch.setattr(opennews, "list_news_types", types)
    monkeypatch.setattr(opennews, "_source_codes", None)
    resolved = asyncio.run(opennews._resolve_source_codes({"news": ["bloomberg", "REUTERS", "Nonesuch"], "listing": ["upbit"]}))
    assert resolved == {"news": ["Bloomberg", "Reuters", "Nonesuch"], "listing": ["upbit"]}


def test_the_wallet_filter_sends_market_logic_in_the_case_the_api_accepts() -> None:
    import inspect

    from vendors.predexon import client

    source = inspect.getsource(client)
    assert 'str(market_logic or "or").lower()' in source
    assert '.upper(),' not in source.split("market_logic=")[1].split("\n")[0]


@pytest.mark.parametrize(
    ("status", "success", "envelope_status", "code"),
    [
        ("invalid_input", False, "error", "invalid_input"),
        ("no_known_institutional_addresses", True, "empty", "unsupported"),
        ("section_not_found", True, "empty", "not_found"),
        ("entity_not_found", True, "empty", "not_found"),
        ("no_holdings", True, "empty", "no_data"),
    ],
)
def test_a_soft_failure_inside_the_payload_is_an_envelope_outcome(
    status: str, success: bool, envelope_status: str, code: str
) -> None:
    from vendors import opennews

    result = opennews._finish("get_crypto_holdings", [{"status": status, "note": "x"}])

    assert (result["success"], result["status"], result["code"]) == (success, envelope_status, code)


def test_real_rows_are_still_a_complete_answer() -> None:
    from vendors import opennews

    result = opennews._finish("get_crypto_holdings", [{"status": "ok", "holdings": [{"token_symbol": "ETH"}]}])

    assert (result["success"], result["status"]) == (True, "complete")


def test_the_market_card_carries_the_venues_own_order_terms() -> None:
    # Shapes as Gamma returns them: a fee schedule, fees switched off, and a row that states neither.
    with_fee = {"orderMinSize": 5, "feesEnabled": True, "feeSchedule": {"exponent": 1, "rate": 0.05, "takerOnly": True}}
    no_fee = {"orderMinSize": 5, "feesEnabled": False, "feeSchedule": None}
    assert polymarket_book.order_terms(with_fee) == {"min_order_size": 5.0, "fee_rate": 0.05, "fee_exponent": 1.0}
    assert polymarket_book.order_terms(no_fee) == {"min_order_size": 5.0, "fee_rate": 0.0, "fee_exponent": 1.0}
    # Fees off outranks a stale schedule; the same rule the control plane applies.
    stale = {"orderMinSize": 5, "feesEnabled": False, "feeSchedule": {"exponent": 1, "rate": 0.05}}
    assert polymarket_book.order_terms(stale)["fee_rate"] == 0.0
    # Nothing is invented for what Gamma did not state: absent stays absent.
    assert polymarket_book.order_terms({}) == {}
    assert polymarket_book.order_terms({"orderMinSize": 0, "feeSchedule": {"rate": 0.05}}) == {}
    assert polymarket_book.quote_fields({"bestBid": 0.41, "bestAsk": 0.43, **with_fee})["min_order_size"] == 5.0
