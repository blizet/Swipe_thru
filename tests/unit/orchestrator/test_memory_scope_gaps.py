"""The holes the memory-scope veto used to leave, each now a check of its own.

Every check runs through ``loop.checks``: ``off`` keeps the behaviour these
tests first characterised (the entry is kept), ``shadow`` keeps it too but
records the would-be veto in ``state.shadow_vetoes``, and ``on`` refuses it
with the named veto. Each test isolates its one check — every other grounding
check is off — so a failure names exactly the rule that moved.

``test_control_*`` pins a check that already worked, so a failure here cannot
be confused with a broken harness.
"""
from __future__ import annotations

import pytest

from tests.unit.orchestrator.conftest import *  # noqa: F403
from tests.unit.orchestrator.test_loop_capital import _causal_graph, _scoped_entry_wake
from orchestrator.loop import checks
from orchestrator.loop.vetoes import (
    VETO_AGAINST_MEMORY_DIRECTION,
    VETO_MARKET_NOT_ABOUT_ENTITY,
    VETO_MEMORY_DIRECTION_UNSTATED,
    VETO_MEMORY_EVIDENCE_INVALID,
)


def _path(target: str, fact_ids: list[str], graph: dict | None = None) -> dict:
    return {"scope_node": node_ids(graph)[target], "fact_ids": fact_ids}


def _only(monkeypatch, check: str, mode: str) -> None:
    for name in checks.ALL_CHECKS:
        monkeypatch.setenv(checks.env_name(name), mode if name == check else "off")


def _outcome(state, check: str) -> tuple[str, list[str]]:
    """``(the entry's veto, what the check recorded in shadow)`` for a one-entry wake."""
    [only] = state.decision.entries
    shadow = [r["would_veto"] for r in state.audit.shadow_vetoes.values() if r["check"] == check]
    return only.veto_reason, shadow


def _expected(mode: str, veto: str) -> tuple[str, list[str]]:
    """What a failing entry must produce: ``on`` refuses, ``shadow`` records, ``off`` does neither."""
    return {"on": (veto, []), "shadow": ("", [veto]), "off": ("", [])}[mode]


def test_control_an_untagged_market_for_another_entity_is_refused(monkeypatch) -> None:
    """The lexical/tag check does work in one direction: a market surfaced for the
    seed, whose text never names 'trade deals', cannot be entered as a trade-deals market."""
    graph = _causal_graph()
    row = {**entry("0x1", stake=500.0), "rationale": "deals stall [ev-1]",
           "memory_path": _path("trade deals", ["f-bbbb0002"], graph)}
    state = _scoped_entry_wake(monkeypatch, row, seed="tariff headlines", question="Will X?", graph=graph)
    assert [e.veto_reason for e in state.decision.entries] == [VETO_OUT_OF_MEMORY_SCOPE]


@pytest.mark.parametrize("mode", checks.MODES)
def test_a_market_a_seed_search_surfaced_must_still_be_about_the_entity(monkeypatch, mode) -> None:
    """A search tagged for the seed used to be enough: the market's own text
    need not mention the entity, and a hop-0 entry cites no path to check."""
    _only(monkeypatch, checks.MARKET_ABOUT_ENTITY, mode)
    row = {**entry("0x1", stake=500.0), "memory_path": _path("strait of hormuz", [])}
    state = _scoped_entry_wake(
        monkeypatch, row, seed="strait of hormuz",
        question="Will the French Prime Minister resign before March?",
    )
    assert _outcome(state, checks.MARKET_ABOUT_ENTITY) == _expected(mode, VETO_MARKET_NOT_ABOUT_ENTITY)


def test_a_market_that_names_the_entity_passes_the_check_when_on(monkeypatch) -> None:
    _only(monkeypatch, checks.MARKET_ABOUT_ENTITY, "on")
    row = {**entry("0x1", stake=500.0), "memory_path": _path("strait of hormuz", [])}
    state = _scoped_entry_wake(
        monkeypatch, row, seed="strait of hormuz", question="Will tankers stop crossing the Strait of Hormuz?"
    )
    assert [e.veto_reason for e in state.decision.entries] == [""]


@pytest.mark.parametrize("mode", checks.MODES)
def test_a_hop_two_entry_must_cite_evidence_this_wake_has(monkeypatch, mode) -> None:
    """From hop 2 the rationale must carry an [ev-N]; any ev-N used to satisfy the regex."""
    _only(monkeypatch, checks.EVIDENCE_EXISTS, mode)
    graph = _causal_graph()
    row = {**entry("0x1", stake=500.0), "rationale": "lanes rerouted [ev-999]",
           "memory_path": _path("shipping lanes", ["f-bbbb0002", "f-bbbb0003"], graph)}
    state = _scoped_entry_wake(
        monkeypatch, row, seed="tariff headlines", question="Will shipping lanes change?", graph=graph
    )
    assert "ev-999" not in str(state.audit.context_index)  # never an evidence id this wake
    assert _outcome(state, checks.EVIDENCE_EXISTS) == _expected(mode, VETO_MEMORY_EVIDENCE_INVALID)


def test_real_evidence_passes_the_check_when_on(monkeypatch) -> None:
    _only(monkeypatch, checks.EVIDENCE_EXISTS, "on")
    graph = _causal_graph()
    row = {**entry("0x1", stake=500.0), "rationale": "lanes rerouted [ev-1]",
           "memory_path": _path("shipping lanes", ["f-bbbb0002", "f-bbbb0003"], graph)}
    state = _scoped_entry_wake(
        monkeypatch, row, seed="tariff headlines", question="Will shipping lanes change?", graph=graph
    )
    assert [e.veto_reason for e in state.decision.entries] == [""]


def _blocking_graph() -> dict:
    """Memory: tariff headlines BLOCK trade deals (proximity -0.9)."""
    graph = _causal_graph()
    for edge in graph["edges"]:
        if edge["uuid_"].startswith("bbbb0002"):
            edge["attributes"] = {"stance": "blocks", "proximity": -0.9, "confidence": 0.9}
    return graph


def _deal_entry(graph: dict, side: str, yes_means: str | None) -> dict:
    # Each side gets a real Kelly edge (YES is priced 0.30, NO 0.70), so only a
    # memory veto could refuse it.
    p, m = (0.55, 0.30) if side == "YES" else (0.85, 0.70)
    row = {**entry("0x1", side=side, p=p, m=m, stake=500.0), "rationale": "deals stall [ev-1]",
           "memory_path": _path("trade deals", ["f-bbbb0002"], graph)}
    if yes_means is not None:
        row["yes_means_for_node"] = yes_means
    return row


@pytest.mark.parametrize("mode", checks.MODES)
def test_betting_against_the_direction_memory_gives_is_a_memory_check(monkeypatch, mode) -> None:
    """'Will a trade deal be signed?' — YES means trade deals go up. Memory says
    the event pushes them down, so memory supports NO; a YES bet contradicts it."""
    _only(monkeypatch, checks.MEMORY_DIRECTION, mode)
    graph = _blocking_graph()
    state = _scoped_entry_wake(
        monkeypatch, _deal_entry(graph, "YES", "up"), seed="tariff headlines",
        question="Will a trade deal be signed?", graph=graph,
    )
    assert _outcome(state, checks.MEMORY_DIRECTION) == _expected(mode, VETO_AGAINST_MEMORY_DIRECTION)


def test_the_side_memory_supports_is_kept_when_on(monkeypatch) -> None:
    _only(monkeypatch, checks.MEMORY_DIRECTION, "on")
    graph = _blocking_graph()
    state = _scoped_entry_wake(
        monkeypatch, _deal_entry(graph, "NO", "up"), seed="tariff headlines",
        question="Will a trade deal be signed?", graph=graph,
    )
    assert [e.veto_reason for e in state.decision.entries] == [""]


@pytest.mark.parametrize("mode", checks.MODES)
def test_an_entry_that_does_not_say_what_yes_means_is_a_memory_check(monkeypatch, mode) -> None:
    _only(monkeypatch, checks.MEMORY_DIRECTION, mode)
    graph = _blocking_graph()
    state = _scoped_entry_wake(
        monkeypatch, _deal_entry(graph, "NO", None), seed="tariff headlines",
        question="Will a trade deal be signed?", graph=graph,
    )
    assert _outcome(state, checks.MEMORY_DIRECTION) == _expected(mode, VETO_MEMORY_DIRECTION_UNSTATED)


def test_an_unsigned_path_is_never_refused_for_direction(monkeypatch) -> None:
    """No proximity and no stance on the link: memory states no direction, so
    there is nothing to contradict."""
    _only(monkeypatch, checks.MEMORY_DIRECTION, "on")
    graph = _causal_graph()
    state = _scoped_entry_wake(
        monkeypatch, _deal_entry(graph, "YES", None), seed="tariff headlines",
        question="Will a trade deal be signed?", graph=graph,
    )
    assert [e.veto_reason for e in state.decision.entries] == [""]
