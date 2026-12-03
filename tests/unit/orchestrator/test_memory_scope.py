"""The memory scope: which entities a wake may research and trade, walked forward."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from orchestrator.loop import memory_scope
from orchestrator.loop.memory import _RawGraph, snapshot_from_raw
from orchestrator.mcp.memory_tools import GraphTarget

from tests.unit.orchestrator.conftest import make_wake_state

from orchestrator.loop.state import MemoryContext

_USER, _TRUMP, _HORMUZ, _OIL, _CPI, _GOLD, _FED = (
    "dddd0000-0000-4000-8000-000000000000",
    "dddd0001-0000-4000-8000-000000000000",
    "dddd0002-0000-4000-8000-000000000000",
    "dddd0003-0000-4000-8000-000000000000",
    "dddd0004-0000-4000-8000-000000000000",
    "dddd0005-0000-4000-8000-000000000000",
    "dddd0006-0000-4000-8000-000000000000",
)
_TEACH = "eeee0001-0000-4000-8000-000000000000"


def _edge(n, source, target, name, fact, **attributes):
    return {
        "uuid": f"ffff000{n}-0000-4000-8000-000000000000",
        "name": name,
        "attributes": attributes,
        "fact": fact,
        "source": source,
        "target": target,
        "episodes": (_TEACH,),
        "created_at": f"2026-01-01T00:00:0{n}Z",
        "valid_at": None,
        "invalid_at": None,
        "expired_at": None,
    }


def _memory(edges, *, nodes=None):
    nodes = nodes or [
        (_USER, "zu-scope", ("User",)),
        (_TRUMP, "Trump's posts", ("Person",)),
        (_HORMUZ, "Strait of Hormuz", ("Place",)),
        (_OIL, "oil price", ("Observable",)),
        (_CPI, "CPI", ("Observable",)),
        (_GOLD, "gold", ("Asset",)),
        (_FED, "Federal Reserve", ("Institution",)),
    ]
    raw = _RawGraph(
        episodes=({"uuid": _TEACH, "content": "Trump's posts move Hormuz, and Hormuz moves oil.", "created_at": "2026-01-01T00:00:00Z"},),
        edges=tuple(edges),
        nodes=tuple({"uuid": u, "name": n, "labels": labels} for u, n, labels in nodes),
    )
    target = GraphTarget(graph_id="g", zep_user_id="zu-scope", priority=1, source="binding")
    return snapshot_from_raw([(target, (raw, False))], now=datetime(2026, 6, 1, tzinfo=timezone.utc))


def _chain():
    return [
        _edge(1, _TRUMP, _HORMUZ, "INFLUENCES", "Trump's posts raise the risk of a Hormuz closure", stance="raises"),
        _edge(2, _HORMUZ, _OIL, "INFLUENCES", "A Hormuz closure pushes the oil price up"),
        _edge(3, _OIL, _CPI, "INFLUENCES", "Oil feeds through to CPI"),
        _edge(4, _CPI, _FED, "INFLUENCES", "CPI moves the Federal Reserve"),
        _edge(5, _USER, _OIL, "STANCE", "User sizes oil trades at 1% max"),
    ]


def _names(scope):
    return {node.name: node.hop for node in scope.nodes.values()}


def test_a_post_reaches_hormuz_then_oil_then_cpi_and_stops_at_three_hops() -> None:
    memory = _memory(_chain())
    scope = memory_scope.compute_scope(memory, [_TRUMP], max_hops=3)
    assert _names(scope) == {"Trump's posts": 0, "Strait of Hormuz": 1, "oil price": 2, "CPI": 3}
    assert scope.nodes[_CPI].path == ("f-ffff0001", "f-ffff0002", "f-ffff0003")


def test_the_hop_limit_is_the_agents() -> None:
    memory = _memory(_chain())
    assert _names(memory_scope.compute_scope(memory, [_TRUMP], max_hops=1)) == {
        "Trump's posts": 0,
        "Strait of Hormuz": 1,
    }


def test_effects_are_walked_forward_never_back() -> None:
    memory = _memory(_chain())
    assert _names(memory_scope.compute_scope(memory, [_OIL], max_hops=3)) == {
        "oil price": 0,
        "CPI": 1,
        "Federal Reserve": 2,
    }


def test_co_relates_is_walked_both_ways() -> None:
    memory = _memory([_edge(1, _GOLD, _OIL, "CO_RELATES", "Gold and oil move together")])
    assert _names(memory_scope.compute_scope(memory, [_OIL], max_hops=2)) == {"oil price": 0, "gold": 1}


def test_rule_edges_attach_to_an_entity_without_widening_the_scope() -> None:
    memory = _memory(_chain())
    scope = memory_scope.compute_scope(memory, [_HORMUZ], max_hops=1)
    assert "zu-scope" not in _names(scope)
    assert scope.rules[_OIL] == ["f-ffff0005"]


def test_unknown_edge_types_do_not_widen_the_scope_and_are_reported(monkeypatch) -> None:
    memory = _memory([_edge(1, _TRUMP, _HORMUZ, "MADE_PLEDGE_ABOUT", "Trump pledged about Hormuz")])
    scope = memory_scope.compute_scope(memory, [_TRUMP], max_hops=3)
    assert _names(scope) == {"Trump's posts": 0}
    assert scope.unclassified_edge_types == ["MADE_PLEDGE_ABOUT"]
    # An operator can map a legacy type without a deploy.
    monkeypatch.setenv(memory_scope.EDGE_SEMANTICS_ENV, '{"MADE_PLEDGE_ABOUT": "forward"}')
    assert _names(memory_scope.compute_scope(memory, [_TRUMP], max_hops=3)) == {
        "Trump's posts": 0,
        "Strait of Hormuz": 1,
    }


def test_a_weak_link_is_reached_but_not_walked_beyond() -> None:
    edges = _chain()
    edges[1] = _edge(2, _HORMUZ, _OIL, "INFLUENCES", "Hormuz might move oil", confidence=0.1)
    memory = _memory(edges)
    assert _names(memory_scope.compute_scope(memory, [_TRUMP], max_hops=3)) == {
        "Trump's posts": 0,
        "Strait of Hormuz": 1,
        "oil price": 2,
    }


def test_the_operators_own_node_is_never_a_seed_or_a_step() -> None:
    memory = _memory(_chain())
    hub = memory.node_ids[_USER]
    valid, rejected = memory_scope.resolve_seeds(memory, [hub, memory.node_ids[_TRUMP], "n-nope"])
    assert valid == [_TRUMP]
    assert rejected == [hub, "n-nope"]


@pytest.mark.parametrize(
    ("node", "path", "reason"),
    [
        (_OIL, ["f-ffff0001", "f-ffff0002"], ""),
        (_TRUMP, [], ""),
        (_OIL, ["f-ffff0002"], "path_does_not_reach_node"),
        (_OIL, ["f-ffff0001", "f-nothere"], "unknown_fact_id"),
        (_OIL, [], "path_missing"),
        (_GOLD, [], "node_not_in_scope"),
    ],
)
def test_a_cited_path_must_walk_from_a_seed_to_the_entity(node, path, reason) -> None:
    memory = _memory(_chain())
    scope = memory_scope.compute_scope(memory, [_TRUMP], max_hops=3)
    assert memory_scope.validate_path(memory, scope, node, path) == reason


def test_local_search_finds_the_entity_an_event_names_and_nothing_for_an_unrelated_one() -> None:
    memory = _memory(_chain())
    hits = memory_scope.candidate_seeds(memory, ["Trump posts that Hormuz will close"])
    assert hits and hits[0][0] in (_TRUMP, _HORMUZ)
    assert memory_scope.candidate_seeds(memory, ["Apple iPhone Duo sells out on launch day"]) == []


def test_facts_render_direction_and_entity_ids() -> None:
    from orchestrator.loop.memory import fact_line

    memory = _memory(_chain())
    first = memory.facts[0]
    line = fact_line(first, memory)
    assert f"[{memory.node_ids[_TRUMP]}] Trump's posts —INFLUENCES (raises)→ [{memory.node_ids[_HORMUZ]}] Strait of Hormuz" in line
    assert "your operator —STANCE→" in fact_line(memory.facts[-1], memory)


def test_a_held_position_is_rechecked_against_the_memory_as_it_is_now() -> None:
    """A new entry cannot be opened out of scope; a held one can fall out when
    the operator's memory changes under it, or was opened before scopes."""
    memory = _memory(_chain())
    oil = memory.node_ids[_OIL]
    path = {
        "scope_node": oil,
        "fact_ids": ["f-ffff0001", "f-ffff0002"],
        "node_uuid": _OIL,
        "fact_uuids": [memory.facts[0].uuid, memory.facts[1].uuid],
    }
    assert memory_scope.held_path_status(memory, path) == memory_scope.HELD_IN_SCOPE
    assert memory_scope.held_path_status(memory, None) == memory_scope.HELD_SCOPE_UNKNOWN
    # The operator removes "Hormuz moves oil": the second link is gone.
    edited = _memory([e for e in _chain() if not e["uuid"].startswith("ffff0002")])
    assert memory_scope.held_path_status(edited, path) == memory_scope.HELD_PATH_BROKEN
    # A seed-level position needs only its entity to still exist.
    seed = {"scope_node": memory.node_ids[_TRUMP], "fact_ids": [], "node_uuid": _TRUMP}
    assert memory_scope.held_path_status(memory, seed) == memory_scope.HELD_IN_SCOPE
    block = memory_scope.held_scope_block(
        {"sim-1": {"status": memory_scope.HELD_PATH_BROKEN, "title": "Oil above $100?"},
         "sim-2": {"status": memory_scope.HELD_IN_SCOPE, "title": "Hormuz closed?"}}
    )
    assert "Oil above $100?" in block and "Hormuz closed?" not in block
    assert "Add nothing" in block
    assert "held_reviews" in block  # the broken-path position is asked for a hold or exit


def test_a_booked_memory_path_survives_the_position_round_trip() -> None:
    """Booked inside entry_conditions (no schema change), read back as the
    book's memory_path for the next book wake."""
    from contracts.runtime.position import SimulatedPosition, decision_view, memory_path_condition

    path = {"scope_node": "n-abc123", "fact_ids": ["f-1"], "node_uuid": "u", "fact_uuids": ["x"], "hop": 1}
    position = SimulatedPosition(
        user_id="u", agent_id="a", condition_id="0x1",
        entry_conditions=[{"type": "trigger_wake"}, memory_path_condition(path)],
    )
    restored = SimulatedPosition.from_dict(position.to_dict())
    assert decision_view(restored.to_dict())["memory_path"] == path
    assert decision_view({"condition_id": "0x2"})["memory_path"] is None
    assert memory_path_condition({}) is None


def test_the_scope_block_names_every_entity_its_hop_and_path() -> None:
    memory = _memory(_chain())
    scope = memory_scope.compute_scope(memory, [_TRUMP], max_hops=2)
    block = memory_scope.scope_block(memory, scope)
    assert f"hop 0: [{memory.node_ids[_TRUMP]}] Trump's posts (seed)" in block
    assert f"hop 2: [{memory.node_ids[_OIL]}] oil price via f-ffff0001 → f-ffff0002" in block
    assert "your mandate does not widen" in block


# ---------------------------------------------------------------------------
# Seeded discovery: deep hops keep a share of the searches (plan B2)
# ---------------------------------------------------------------------------


def _wide_memory(*, shallow: int = 9, deep: int = 4, strong_deep: int | None = None):
    """Hormuz moves ``shallow`` direct effects; the first ``deep`` of those
    each move one second-order entity. ``strong_deep`` marks one deep link as
    high confidence."""
    hub = "aaaa0000-0000-4000-8000-000000000000"
    nodes = [(_USER, "zu-scope", ("User",)), (hub, "Strait of Hormuz", ("Place",))]
    edges = []
    serial = 0

    def link(source, target, fact, **attrs):
        nonlocal serial
        serial += 1
        edges.append(
            {
                "uuid": f"ffff{serial:04d}-0000-4000-8000-000000000000",
                "name": "INFLUENCES",
                "attributes": attrs,
                "fact": fact,
                "source": source,
                "target": target,
                "episodes": (_TEACH,),
                "created_at": f"2026-01-01T00:{serial // 60:02d}:{serial % 60:02d}Z",
                "valid_at": None,
                "invalid_at": None,
                "expired_at": None,
            }
        )

    for i in range(shallow):
        node = f"bbbb{i:04d}-0000-4000-8000-000000000000"
        nodes.append((node, f"shallow effect {chr(97 + i)}", ("Observable",)))
        link(hub, node, f"Hormuz moves shallow effect {chr(97 + i)}")
        if i < deep:
            second = f"cccc{i:04d}-0000-4000-8000-000000000000"
            nodes.append((second, f"deep effect {chr(97 + i)}", ("Observable",)))
            confidence = 0.9 if strong_deep == i else 0.4
            link(node, second, f"shallow effect {chr(97 + i)} moves deep effect {chr(97 + i)}", confidence=confidence)
    return _memory(edges, nodes=nodes), hub


def test_a_scope_that_fits_is_searched_whole_in_hop_order() -> None:
    memory = _memory(_chain())
    scope = memory_scope.compute_scope(memory, [_TRUMP], max_hops=3)
    picked = memory_scope.seeded_discovery_nodes(memory, scope, ["trump post"], limit=8)
    assert [n.name for n in picked] == ["Trump's posts", "Strait of Hormuz", "oil price", "CPI"]


def test_a_wide_scope_keeps_slots_for_second_order_entities() -> None:
    """Hop order alone gave all eight searches to Hormuz and its direct effects."""
    memory, hub = _wide_memory()
    scope = memory_scope.compute_scope(memory, [hub], max_hops=3)
    assert len(scope.nodes) == 14
    picked = memory_scope.seeded_discovery_nodes(memory, scope, ["tanker seized in hormuz"], limit=8)
    hops = [n.hop for n in picked]
    assert len(picked) == 8
    assert hops.count(2) == memory_scope.SEEDED_DEEP_RESERVE
    assert picked[0].name == "Strait of Hormuz", "the seed is still searched first"


def test_the_strongest_causal_chain_wins_a_deep_slot() -> None:
    memory, hub = _wide_memory(deep=4, strong_deep=3)
    scope = memory_scope.compute_scope(memory, [hub], max_hops=3)
    picked = memory_scope.seeded_discovery_nodes(memory, scope, ["tanker"], limit=8)
    deep = [n.name for n in picked if n.hop == 2]
    assert deep[0] == "deep effect d"


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_a_small_wave_still_searches_the_seed_first(limit) -> None:
    """The deep reserve is at most half the room, so the hop-0 seed always
    gets a slot before any second-order entity."""
    memory, hub = _wide_memory()
    scope = memory_scope.compute_scope(memory, [hub], max_hops=3)
    picked = memory_scope.seeded_discovery_nodes(memory, scope, ["tanker seized in hormuz"], limit=limit)
    assert len(picked) == limit
    assert picked[0].hop == 0 and picked[0].name == "Strait of Hormuz"
    assert sum(1 for n in picked if n.hop >= 2) <= limit // 2


def test_unused_deep_slots_go_back_to_direct_effects() -> None:
    memory, hub = _wide_memory(shallow=10, deep=1)
    scope = memory_scope.compute_scope(memory, [hub], max_hops=3)
    picked = memory_scope.seeded_discovery_nodes(memory, scope, ["tanker"], limit=8)
    assert [n.hop for n in picked].count(2) == 1
    assert len(picked) == 8


def test_an_entity_the_planner_already_searched_takes_no_slot() -> None:
    memory = _memory(_chain())
    scope = memory_scope.compute_scope(memory, [_TRUMP], max_hops=3)
    picked = memory_scope.seeded_discovery_nodes(
        memory, scope, [], limit=8, skip_names={"strait of hormuz"}
    )
    assert "Strait of Hormuz" not in [n.name for n in picked]


# ---------------------------------------------------------------------------
# Seed fallback: entities the event names outright (plan C3)
# ---------------------------------------------------------------------------


def _verdict_state(memory, queries, *, enforced=True):
    from types import SimpleNamespace

    return make_wake_state(config=SimpleNamespace(memory_scope_hops=3), memory=MemoryContext(operator_memory=memory, memory_scope_enforced=enforced, memory_probe=SimpleNamespace(queries=list(queries))))


def test_only_an_entity_the_event_names_in_full_is_a_fallback_seed() -> None:
    memory = _memory(_chain())
    assert memory_scope.named_seeds(memory, ["Tanker seized in the Strait of Hormuz"]) == [_HORMUZ]
    # "oil" alone does not name "oil price".
    assert memory_scope.named_seeds(memory, ["oil tanker seized"]) == []


def test_a_name_must_appear_as_one_phrase_in_one_text() -> None:
    memory = _memory(_chain())
    # The words are all there, but scattered: that does not name the entity.
    assert memory_scope.named_seeds(memory, ["The strait was quiet while Hormuz shipping resumed"]) == []
    assert memory_scope.named_seeds(memory, ["strait traffic slowed", "Hormuz tanker seized"]) == []
    assert memory_scope.named_seeds(memory, ["quiet day", "Navy patrols the Strait of Hormuz"]) == [_HORMUZ]


def test_a_named_entity_is_found_even_below_the_top_keyword_hits() -> None:
    """A short-document entity can rank below fact-heavy nodes the event only
    mentions in passing; being named outright must not depend on that rank."""
    event = "Tanker seized in the Strait of Hormuz near Bandar port"
    nodes = [(_USER, "zu-scope", ("User",)), (_HORMUZ, "Strait of Hormuz", ("Place",))]
    edges = []

    def link(source, target, fact):
        serial = len(edges) + 1
        edges.append(
            {
                **_edge(1, source, target, "INFLUENCES", fact),
                "uuid": f"ffff{serial:04d}-0000-4000-8000-000000000000",
                "created_at": f"2026-01-01T00:{serial // 60:02d}:{serial % 60:02d}Z",
            }
        )

    for i in range(memory_scope.MAX_SEED_CANDIDATES + 3):
        node = f"9999{i:04d}-0000-4000-8000-000000000000"
        nodes.append((node, f"terminal {chr(97 + i)}", ("Place",)))
        for _ in range(3):
            link(node, _OIL, "Tanker seized in the Strait of Hormuz near Bandar port; port tanker traffic halts")
    nodes.append((_OIL, "oil price", ("Observable",)))
    link(_HORMUZ, _OIL, "Hormuz closure lifts oil")
    memory = _memory(edges, nodes=nodes)
    top = [uuid for uuid, _score in memory_scope.candidate_seeds(memory, [event])]
    assert _HORMUZ not in top, "precondition: the named entity is outside the top hits"
    assert memory_scope.named_seeds(memory, [event]) == [_HORMUZ]


def test_shadow_mode_records_the_fallback_but_still_skips(monkeypatch) -> None:
    from orchestrator.loop.context import _memory_verdict

    monkeypatch.delenv(memory_scope.SEED_FALLBACK_ENV, raising=False)
    memory = _memory(_chain())
    state = _verdict_state(memory, ["Tanker seized in the Strait of Hormuz"])
    verdict = _memory_verdict(state, {"plan": "p", "seed_node_ids": []})
    assert verdict["related"] is False
    assert verdict["seed_source"] == "none"
    fallback = verdict["seed_fallback"]
    assert fallback["mode"] == "shadow"
    assert fallback["named_seed_ids"] == [memory.node_ids[_HORMUZ]]
    assert fallback["scope_nodes_if_used"] == 4  # Hormuz, oil price, CPI, Fed


@pytest.mark.parametrize(
    "reply",
    [
        {"plan": "p", "seed_node_ids": ["n-zzzz"]},  # tried, named only unknown ids
        {"plan": "p"},  # a usable reply that left the field out
    ],
    ids=["only-invalid-ids", "field-missing"],
)
def test_on_mode_seeds_the_wake_when_the_planner_tried_and_missed(monkeypatch, reply) -> None:
    from orchestrator.loop.context import _memory_verdict

    monkeypatch.setenv(memory_scope.SEED_FALLBACK_ENV, "on")
    memory = _memory(_chain())
    state = _verdict_state(memory, ["Tanker seized in the Strait of Hormuz"])
    verdict = _memory_verdict(state, reply)
    assert verdict["related"] is True
    assert verdict["seed_source"] == "auto"
    assert verdict["seed_node_ids"] == [memory.node_ids[_HORMUZ]]
    assert verdict["seed_fallback"]["applied"] is True


@pytest.mark.parametrize(
    ("reply", "blocked_by"),
    [
        ({"plan": "p", "seed_node_ids": []}, "planner_said_unrelated"),
        ({"plan": "p", "memory_related": False}, "planner_said_unrelated"),
        ({}, "unusable_reply"),
        ({"plan": "", "seed_node_ids": ["n-zzzz"]}, "unusable_reply"),
    ],
    ids=["explicit-empty-list", "memory-related-false", "no-json", "empty-plan"],
)
def test_on_mode_never_overrides_an_explicit_unrelated_or_an_unusable_reply(
    monkeypatch, reply, blocked_by
) -> None:
    """Both were meant to fail closed; the fallback records, it does not seed."""
    from orchestrator.loop.context import _memory_verdict

    monkeypatch.setenv(memory_scope.SEED_FALLBACK_ENV, "on")
    memory = _memory(_chain())
    state = _verdict_state(memory, ["Tanker seized in the Strait of Hormuz"])
    verdict = _memory_verdict(state, reply)
    assert verdict["related"] is False
    assert verdict["seed_source"] == "none"
    assert verdict["seed_node_ids"] == []
    fallback = verdict["seed_fallback"]
    assert fallback["named_seed_ids"] == [memory.node_ids[_HORMUZ]]
    assert fallback["applied"] is False
    assert fallback["blocked_by"] == blocked_by


def test_opening_the_scope_reuses_the_one_the_fallback_already_walked(monkeypatch) -> None:
    from orchestrator.loop.context import _memory_verdict, _open_memory_scope

    monkeypatch.setenv(memory_scope.SEED_FALLBACK_ENV, "on")
    memory = _memory(_chain())
    state = _verdict_state(memory, ["Tanker seized in the Strait of Hormuz"])
    walks: list[list[str]] = []
    real = memory_scope.compute_scope

    def counting(memory_, seeds, **kwargs):
        walks.append(list(seeds))
        return real(memory_, seeds, **kwargs)

    monkeypatch.setattr(memory_scope, "compute_scope", counting)
    state.memory.memory_verdict = _memory_verdict(state, {"plan": "p"})
    state.memory.memory_scope = state.memory.memory_scope_block = None
    _open_memory_scope(state)
    assert walks == [[_HORMUZ]]
    assert state.memory.memory_scope.seed_source == "auto"
    assert set(_names(state.memory.memory_scope)) == {"Strait of Hormuz", "oil price", "CPI", "Federal Reserve"}


def test_planner_seeds_win_and_off_mode_looks_for_nothing(monkeypatch) -> None:
    from orchestrator.loop.context import _memory_verdict

    memory = _memory(_chain())
    state = _verdict_state(memory, ["Tanker seized in the Strait of Hormuz"])
    monkeypatch.setenv(memory_scope.SEED_FALLBACK_ENV, "on")
    verdict = _memory_verdict(state, {"plan": "p", "seed_node_ids": [memory.node_ids[_TRUMP]]})
    assert verdict["seed_source"] == "planner"
    assert "named_seed_ids" not in verdict["seed_fallback"]
    monkeypatch.setenv(memory_scope.SEED_FALLBACK_ENV, "off")
    verdict = _memory_verdict(state, {"plan": "p", "seed_node_ids": []})
    assert verdict["related"] is False
    assert verdict["seed_fallback"] == {"mode": "off"}


def test_seeded_discovery_runs_the_tiered_searches_and_records_them() -> None:
    from types import SimpleNamespace

    from orchestrator.loop.context import _scoped_discovery
    from orchestrator.loop.state import PassRecord

    memory, hub = _wide_memory()
    scope = memory_scope.compute_scope(memory, [hub], max_hops=3)
    state = make_wake_state(memory=MemoryContext(memory_scope=scope, operator_memory=memory, memory_probe=SimpleNamespace(queries=["tanker seized in hormuz"])))
    calls = _scoped_discovery(state, PassRecord(round_no=1), [], seed=True)
    assert [c["scope_node"] for c in calls] == scope.seeded
    assert len(calls) == memory_scope.SEEDED_DISCOVERY_CAP
    assert scope.to_audit()["seeded"] == scope.seeded
    assert sum(1 for sid in scope.seeded if scope.by_short_id(sid).hop == 2) == memory_scope.SEEDED_DEEP_RESERVE
