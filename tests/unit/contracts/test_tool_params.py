"""Argument validation shared by the MCP server, the control plane and the worker."""
from __future__ import annotations

import pytest

from contracts.tool_params import validate_arguments

CID = "0x" + "ab" * 32
WALLET = "0x" + "cd" * 20


def test_numeric_strings_are_coerced_and_clamped_to_the_documented_range() -> None:
    clean, problem = validate_arguments("find_markets", {"query": "iran", "limit": "900"})
    assert (problem, clean) == (None, {"query": "iran", "limit": 50})
    clean, _ = validate_arguments("find_markets", {"query": "iran", "limit": -3})
    assert clean["limit"] == 1


def test_a_non_numeric_limit_is_refused_in_plain_words() -> None:
    _args, problem = validate_arguments("find_markets", {"query": "iran", "limit": "lots"})
    assert problem is not None and "whole number" in problem
    assert "invalid literal" not in problem


def test_enums_are_case_insensitive_and_normalized() -> None:
    clean, problem = validate_arguments("get_news_by_signal", {"signal": "Long"})
    assert (problem, clean) == (None, {"signal": "long"})
    _args, problem = validate_arguments("get_news_by_signal", {"signal": "bullish"})
    assert problem is not None and "long" in problem


def test_an_unknown_parameter_is_rejected_and_the_valid_ones_are_named() -> None:
    _args, problem = validate_arguments("find_markets", {"query": "iran", "venues": ["polymarket"]})
    assert problem == "unknown parameter 'venues' for find_markets; valid: query, limit"


def test_hidden_aliases_the_function_accepts_are_rejected_too() -> None:
    for tool, alias in (("search_news_advanced", "keyword"), ("get_twitter_tweet_by_id", "tw_id"), ("websearch", "q")):
        _args, problem = validate_arguments(tool, {alias: "x"})
        assert problem is not None and f"unknown parameter '{alias}'" in problem


def test_a_required_parameter_and_a_one_of_group_are_enforced() -> None:
    _args, missing = validate_arguments("get_smart_money_context", {})
    assert missing is not None and "condition_id" in missing
    _args, none_of = validate_arguments("get_market_snapshot", {})
    assert none_of is not None and "one of" in none_of
    clean, problem = validate_arguments("get_market_snapshot", {"slug": "some-market"})
    assert (problem, clean) == (None, {"slug": "some-market"})


def test_id_and_date_formats_are_checked() -> None:
    _args, short_id = validate_arguments("get_market_snapshot", {"condition_id": "0xabc"})
    assert short_id is not None and "64 hex" in short_id
    _args, bad_address = validate_arguments("get_wallet_overview", {"address": "not-an-address"})
    assert bad_address is not None and "40 hex" in bad_address
    _args, bad_date = validate_arguments(
        "get_crypto_holding_changes", {"address": WALLET, "start_date": "13/11/2026"}
    )
    assert bad_date is not None and "YYYY-MM-DD" in bad_date
    clean, problem = validate_arguments("get_market_snapshot", {"condition_id": CID.upper().replace("0X", "0x")})
    assert problem is None and clean["condition_id"].startswith("0x")


def test_engine_types_keep_source_case_and_normalize_engine_names() -> None:
    clean, problem = validate_arguments(
        "search_news_advanced", {"engine_types": {"News": ["Bloomberg", "reuters"]}}
    )
    assert (problem, clean) == (None, {"engine_types": {"news": ["Bloomberg", "reuters"]}})
    clean, problem = validate_arguments("search_news_advanced", {"engine_types": "listing:upbit,bithumb"})
    assert (problem, clean["engine_types"]) == (None, {"listing": ["upbit", "bithumb"]})


def test_a_tool_without_a_spec_passes_through_unchanged() -> None:
    assert validate_arguments("search_memory_graph", {"query": "x", "depth": "2"}) == (
        {"query": "x", "depth": "2"},
        None,
    )


def test_a_caller_that_grounds_ids_itself_can_skip_the_id_patterns_but_not_the_rest() -> None:
    _clean, strict = validate_arguments("get_market_snapshot", {"condition_id": "0x1"})
    skipped, lenient = validate_arguments("get_market_snapshot", {"condition_id": "0x1"}, check_ids=False)
    assert strict is not None and "0x followed by 64 hex" in strict
    assert (lenient, skipped) == (None, {"condition_id": "0x1"})
    _args, unknown = validate_arguments("get_market_snapshot", {"condition_id": "0x1", "venues": []}, check_ids=False)
    assert unknown is not None and "unknown parameter 'venues'" in unknown


@pytest.mark.parametrize("bad", ["rm -rf", "1d; drop", "2d"])
def test_an_unrecognised_window_is_refused(bad: str) -> None:
    _args, problem = validate_arguments("get_smart_money_context", {"condition_id": CID, "window": bad})
    assert problem is not None
