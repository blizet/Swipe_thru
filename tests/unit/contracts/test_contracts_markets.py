"""Market refs (``contracts.market_ref``): a Polymarket condition id and nothing else."""
from __future__ import annotations

from contracts.market_ref import MARKET_REF_RE, is_market_ref, market_refs_in, normalize_market_ref

POLY = "0x" + "ab" * 32


def test_a_condition_id_normalizes_to_lowercase_whatever_its_casing() -> None:
    assert normalize_market_ref(POLY.upper().replace("0X", "0x")) == POLY
    assert normalize_market_ref(f"  {POLY}  ") == POLY


def test_anything_that_is_not_a_full_condition_id_is_not_a_ref() -> None:
    for text in ("", None, "0x" + "ab" * 31, POLY + "0", "hyperliquid:7173", "jupiter:mfrggzdf", "limitless:some-market"):
        assert normalize_market_ref(text) == ""
        assert not is_market_ref(text)


def test_the_grammar_pulls_ids_out_of_free_text_in_order_without_duplicates() -> None:
    other = "0x" + "cd" * 32
    text = f"compare {POLY.upper()} with {other} and again {POLY}, not hyperliquid:7173"
    assert market_refs_in(text) == [POLY, other]
    assert MARKET_REF_RE.findall("no ids here") == []
