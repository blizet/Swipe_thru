"""Grounding in the operator's thesis: direction, placeholders, text, switches.

The pure rules in ``loop.grounding`` and the rollout switch in ``loop.checks``,
plus what the scope does with them: which way memory says an entity moves, which
entities may seed a scope, and what INVALIDATES means.
"""
from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.unit.orchestrator.test_memory_scope import _GOLD, _OIL, _TRUMP, _HORMUZ, _CPI, _edge, _memory
from orchestrator.loop import checks, grounding, memory_scope
from orchestrator.loop.memory import belief_suffix


# ---------------------------------------------------------------------------
# Direction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("attributes", "sign"),
    [
        ({"proximity": 0.8}, 1),
        ({"proximity": -0.8}, -1),
        ({"proximity": 0.01, "stance": "blocks"}, -1),  # too weak to read: stance decides
        ({"proximity": -0.9, "stance": "causes"}, -1),  # proximity outranks stance
        ({"stance": "delays"}, -1),
        ({"stance": "pushes below"}, -1),
        ({"stance": "lifts above"}, 1),
        ({"stance": "enables"}, 1),
        ({"stance": "mentions"}, 0),
        ({}, 0),
        (None, 0),
        ({"proximity": "not a number"}, 0),
    ],
)
def test_an_edges_sign_is_its_proximity_else_its_stance(attributes, sign) -> None:
    assert grounding.edge_sign(attributes) == sign


@pytest.mark.parametrize(
    ("signs", "expected"),
    [([], 1), ([1], 1), ([-1], -1), ([-1, -1], 1), ([1, -1, -1, -1], -1), ([1, 0, 1], 0), ([0], 0)],
)
def test_a_path_carries_the_product_of_its_links_and_any_unsigned_link_hides_it(signs, expected) -> None:
    assert grounding.path_sign(signs) == expected


@pytest.mark.parametrize(
    ("sign", "reading", "side"),
    [
        (1, "up", "YES"), (1, "down", "NO"), (-1, "up", "NO"), (-1, "down", "YES"),
        (0, "up", ""), (1, "", ""), (-1, "sideways", ""),
    ],
)
def test_memory_and_the_markets_reading_fix_the_side(sign, reading, side) -> None:
    assert grounding.implied_side(sign, reading) == side


@given(st.sampled_from([1, -1]), st.sampled_from(["up", "down"]))
def test_flipping_the_markets_reading_flips_the_side(sign, reading) -> None:
    flipped = "down" if reading == "up" else "up"
    assert {grounding.implied_side(sign, reading), grounding.implied_side(sign, flipped)} == {"YES", "NO"}


# ---------------------------------------------------------------------------
# Placeholders and market text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["named exchange", "contract's named event", "the market", "Market", "an unnamed asset",
     "specified outcome", "a named person", "x", ""],
)
def test_role_names_are_placeholders(name) -> None:
    assert grounding.is_placeholder_name(name)


@pytest.mark.parametrize(
    "name",
    ["Binance", "Strait of Hormuz", "Federal Reserve", "CPI", "oil price", "Trump's posts", "Bitcoin ETF flows",
     # Real entities the first pattern refused: two-letter acronyms, and names that
     # merely START with a word placeholders use.
     "US", "EU", "UN", "UK", "G7", "AI", "Market Basket", "Named Storm Ida", "Given Imaging", "Certain Teed",
     "Contract Research Org"],
)
def test_real_entities_are_not_placeholders(name) -> None:
    assert not grounding.is_placeholder_name(name)


def test_a_market_is_about_an_entity_only_through_a_specific_word() -> None:
    entity = ["Strait of Hormuz", "Tanker seizures close the strait"]
    assert grounding.market_mentions("Will tankers cross the Strait of Hormuz in March?", entity)
    assert grounding.market_mentions("Will tanker traffic resume?", entity)  # via a fact touching it
    assert not grounding.market_mentions("Will the French Prime Minister resign?", entity)
    # Words that fit every market prove nothing.
    assert not grounding.market_mentions("Will the market resolve yes before the end date?", ["named market event"])


# ---------------------------------------------------------------------------
# What the scope does with direction
# ---------------------------------------------------------------------------


def _signed_memory():
    return _memory(
        [
            _edge(1, _TRUMP, _HORMUZ, "INFLUENCES", "Trump's posts raise Hormuz risk", proximity=0.7),
            _edge(2, _HORMUZ, _OIL, "INFLUENCES", "A closure pushes oil up", stance="pushes above"),
            _edge(3, _OIL, _CPI, "INFLUENCES", "Oil feeds CPI", proximity=-0.4),
        ]
    )


def test_a_scope_node_carries_the_direction_of_its_path() -> None:
    memory = _signed_memory()
    scope = memory_scope.compute_scope(memory, [_TRUMP])
    by_name = {n.name: memory_scope.node_sign(memory, n) for n in scope.nodes.values()}
    assert by_name == {"Trump's posts": 1, "Strait of Hormuz": 1, "oil price": 1, "CPI": -1}


def test_an_unsigned_link_hides_the_direction_of_everything_past_it() -> None:
    memory = _memory(
        [
            _edge(1, _TRUMP, _HORMUZ, "INFLUENCES", "Trump's posts raise Hormuz risk"),
            _edge(2, _HORMUZ, _OIL, "INFLUENCES", "A closure pushes oil up", proximity=0.9),
        ]
    )
    scope = memory_scope.compute_scope(memory, [_TRUMP])
    assert {n.name: memory_scope.node_sign(memory, n) for n in scope.nodes.values()} == {
        "Trump's posts": 1, "Strait of Hormuz": 0, "oil price": 0,
    }


def test_the_scope_block_shows_each_entitys_direction_and_the_rules_text() -> None:
    memory = _memory(
        [
            _edge(1, _TRUMP, _HORMUZ, "INFLUENCES", "Trump's posts raise Hormuz risk", proximity=-0.7),
            _edge(2, _HORMUZ, _GOLD, "STANCE", "Size Hormuz trades at 1% max", size_cap_fraction=0.01),
        ]
    )
    scope = memory_scope.compute_scope(memory, [_TRUMP])
    block = memory_scope.scope_block(memory, scope)
    assert "moves AGAINST the event" in block
    assert "Size Hormuz trades at 1% max" in block  # the rule's words, not a bare id
    assert "yes_means_for_node" in block


# ---------------------------------------------------------------------------
# Seeds and INVALIDATES
# ---------------------------------------------------------------------------

_PLACEHOLDER = "dddd0099-0000-4000-8000-000000000000"
_NODES = [
    ("dddd0000-0000-4000-8000-000000000000", "zu-scope", ("User",)),
    (_TRUMP, "Trump's posts", ("Person",)),
    (_HORMUZ, "Strait of Hormuz", ("Place",)),
    (_PLACEHOLDER, "named exchange", ("Organization",)),
]


def _seeded_memory():
    return _memory(
        [
            _edge(1, _TRUMP, _HORMUZ, "INFLUENCES", "Trump's posts raise Hormuz risk"),
            _edge(2, _PLACEHOLDER, _HORMUZ, "INFLUENCES", "A named exchange failing hits Hormuz traders"),
        ],
        nodes=_NODES,
    )


@pytest.mark.parametrize(("mode", "accepted"), [("off", True), ("shadow", True), ("on", False)])
def test_a_placeholder_seed_is_refused_only_when_the_check_is_on(monkeypatch, mode, accepted) -> None:
    monkeypatch.setenv(checks.env_name(checks.PLACEHOLDER_ENTITY), mode)
    memory = _seeded_memory()
    short = memory.node_ids[_PLACEHOLDER]
    valid, rejected = memory_scope.resolve_seeds(memory, [short])
    assert (valid == [_PLACEHOLDER]) is accepted
    assert (rejected == [short]) is (not accepted)


def test_a_real_seed_is_accepted_whatever_the_mode(monkeypatch) -> None:
    monkeypatch.setenv(checks.env_name(checks.PLACEHOLDER_ENTITY), "on")
    memory = _seeded_memory()
    valid, rejected = memory_scope.resolve_seeds(memory, [memory.node_ids[_HORMUZ]])
    assert valid == [_HORMUZ] and rejected == []


def _invalidation_memory():
    return _memory(
        [
            _edge(1, _TRUMP, _HORMUZ, "INFLUENCES", "Trump's posts raise Hormuz risk"),
            _edge(2, _OIL, _HORMUZ, "INVALIDATES", "Oil collapsing invalidates the Hormuz view"),
        ]
    )


@pytest.mark.parametrize(("mode", "reaches_oil"), [("off", True), ("shadow", True), ("on", False)])
def test_an_invalidator_widens_the_scope_only_until_the_check_is_on(monkeypatch, mode, reaches_oil) -> None:
    monkeypatch.setenv(checks.env_name(checks.INVALIDATES_AS_CONTEXT), mode)
    memory = _invalidation_memory()
    # Seeded at the invalidator: forward, it used to put what it falsifies in scope.
    scope = memory_scope.compute_scope(memory, [_OIL])
    assert (_HORMUZ in scope.nodes) is reaches_oil


def test_an_invalidator_becomes_a_rule_on_its_target_when_on(monkeypatch) -> None:
    monkeypatch.setenv(checks.env_name(checks.INVALIDATES_AS_CONTEXT), "on")
    memory = _invalidation_memory()
    scope = memory_scope.compute_scope(memory, [_TRUMP])
    rule_ids = scope.rules.get(_HORMUZ) or []
    assert [memory_scope.scope_index(memory).by_fact_id[r].name for r in rule_ids] == ["INVALIDATES"]


# ---------------------------------------------------------------------------
# The rollout switch
# ---------------------------------------------------------------------------


_MECHANICAL = {
    checks.EVIDENCE_EXISTS,
    checks.PLACEHOLDER_ENTITY,
    checks.MEMORY_CITATION,
    checks.EXTERNAL_ANCHOR,
    checks.MARKET_ABOUT_ENTITY,
    checks.MEMORY_DIRECTION,
    checks.MEMORY_HORIZON,
    checks.CLAIM_EVIDENCE,
    checks.MEMORY_SHARE,
}


@pytest.mark.parametrize("name", checks.ALL_CHECKS)
def test_every_check_has_a_default_per_mode_and_reads_its_own_switch(monkeypatch, name) -> None:
    monkeypatch.delenv(checks.env_name(name), raising=False)
    # At the default (low) temperature the mechanical checks, claim support and
    # the memory floor refuse; the rest only shadow.
    assert checks.check_mode(name) == ("on" if name in _MECHANICAL else "shadow")
    for mode in checks.MODES:
        monkeypatch.setenv(checks.env_name(name), mode.upper())
        assert checks.check_mode(name) == mode
        # The environment wins, except that it can never switch a check on for
        # a high agent: high asked memory to refuse nothing.
        assert checks.check_mode(name, temperature="high") == ("shadow" if mode == "on" else mode)
    monkeypatch.setenv(checks.env_name(name), "enforce")  # not a mode: the mode's default
    assert checks.check_mode(name) == ("on" if name in _MECHANICAL else "shadow")


def test_shadow_records_once_per_market_however_often_the_pass_re_runs() -> None:
    from tests.unit.orchestrator.conftest import make_wake_state

    state = make_wake_state()
    entry = type("E", (), {"market_ref": "0xAB", "veto_reason": ""})()
    for _ in range(3):
        checks.record_shadow(state, "x", entry.market_ref, "why")
    assert len(state.audit.shadow_vetoes) == 1


# ---------------------------------------------------------------------------
# What the agent reads of a belief
# ---------------------------------------------------------------------------


def test_a_beliefs_conviction_mechanism_break_and_window_are_shown() -> None:
    line = belief_suffix(
        {
            "proximity": -0.9,
            "confidence": 0.8,
            "mechanism": "delays ratification",
            "invalidation": "if a framework is signed",
            "horizon": "by 2026-12-31",
            "size_cap_fraction": 0.01,
            "precondition": "act only on a signed order",
            "stance": "blocks",  # already in the edge arrow
        }
    )
    for fragment in ("direction: -0.90", "confidence: 0.80", "mechanism: delays ratification",
                     "invalidated if: if a framework is signed", "horizon: by 2026-12-31",
                     "size cap: 0.01", "only if: act only on a signed order"):
        assert fragment in line
    assert "blocks" not in line
    assert belief_suffix({}) == ""


# ---------------------------------------------------------------------------
# Acronym-named entities
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("acronym", ["US", "EU", "UN", "UK", "G7"])
def test_a_market_about_an_acronym_named_entity_matches_it(acronym) -> None:
    """The keyword index drops every word of two characters or fewer, which made
    an entity named 'US' unmatchable from its own name."""
    assert grounding.market_mentions(f"Will the {acronym} strike Iran by June?", [acronym])


def test_a_lowercase_pronoun_is_not_an_acronym() -> None:
    assert not grounding.market_mentions("Will they tell us the answer?", ["US"])
    assert not grounding.market_mentions("Will it rain in June?", ["IT"])  # a stop word, even in capitals


def test_a_two_letter_capital_that_is_a_stop_word_never_matches() -> None:
    assert not grounding.market_mentions("WILL IT RAIN IN JUNE?", ["IT"])


# ---------------------------------------------------------------------------
# One definition of an id
# ---------------------------------------------------------------------------


def test_the_id_patterns_are_defined_once() -> None:
    """The live veto, the emitted-id validator, the citation audit and the
    offline audit read the same patterns, so a change to an id's shape cannot
    make them disagree."""
    from pathlib import Path

    loop = Path(memory_scope.__file__).parent
    for name in ("vetoes.py", "decision.py", "record.py", "context.py"):
        source = (loop / name).read_text(encoding="utf-8")
        assert "re.compile(r\"\bev-" not in source, f"{name} defines its own evidence-id pattern"
        assert "[mf]-[0-9a-f]" not in source, f"{name} defines its own memory-id pattern"
        assert "[mfn]-[0-9a-f]" not in source, f"{name} defines its own cited-id pattern"
    assert grounding.EVIDENCE_ID.findall("see [ev-12] and [EV-3]") == ["ev-12", "EV-3"]
    assert grounding.MEMORY_ID.findall("[m-8c560f] [f-91df3b] [n-78f643]") == ["m-8c560f", "f-91df3b"]
    assert len(grounding.CITED_ID.findall("[ev-1] [m-8c560f] [f-91df3b] [n-78f643]")) == 4
