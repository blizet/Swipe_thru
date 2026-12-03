"""The memory boundary: per-agent memory temperature, anchored research, claims,
a sealed snapshot and abstention. Each is a rule the runtime enforces, not a
request to the model, so each is asserted on what the wake does when the model
ignores it.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from orchestrator.loop import checks, executor, memory_scope, record
from orchestrator.loop.memory_scope import MemoryScope, ScopeNode
from orchestrator.loop.state import _parse_claims
from tests.unit.orchestrator.conftest import *  # noqa: F403

from orchestrator.loop.state import MemoryContext

from orchestrator.loop.state import WakeAudit

from orchestrator.loop.state import WakeTrails

# ---------------------------------------------------------------------------
# Memory temperature: how far an agent may go outside its memory
# ---------------------------------------------------------------------------


def test_the_temperature_is_a_known_level_and_never_a_looser_one() -> None:
    from contracts.agent.config import memory_grounded_floor, normalize_memory_temperature

    assert normalize_memory_temperature(" High ") == "high"
    assert normalize_memory_temperature("MEDIUM") == "medium"
    # The two older knowledge modes, and anything unknown, are low.
    for junk in (None, "", "bounded", "closed_world", "open", 5, ["high"]):
        assert normalize_memory_temperature(junk) == "low"
    assert [memory_grounded_floor(t) for t in ("low", "medium", "high", "junk")] == [0.8, 0.4, 0.0, 0.8]


def test_the_temperature_survives_the_control_plane_and_the_worker_config() -> None:
    from agents.config import AgentConfig as PlaneConfig
    from orchestrator.agent.config import WakeConfig as WorkerConfig

    plane = PlaneConfig.from_dict({"user_id": "u", "name": "Atlas", "memory_temperature": "High"})
    assert plane.memory_temperature == "high"
    assert plane.to_dict()["memory_temperature"] == "high"
    assert PlaneConfig.from_dict({"user_id": "u", "name": "Atlas"}).memory_temperature == "low"
    # An agent saved under the old setting runs at low.
    legacy = PlaneConfig.from_dict({"user_id": "u", "name": "Atlas", "knowledge_mode": "closed_world"})
    assert legacy.memory_temperature == "low"

    # The snapshot the dispatcher sends is what the worker's config is built from.
    snapshot = plane.to_dict()
    worker_cfg = WorkerConfig(
        **{k: snapshot[k] for k in ("agent_id", "user_id", "name", "memory_temperature") if k in snapshot}
    )
    assert worker_cfg.memory_temperature == "high"
    assert WorkerConfig(agent_id="a1", user_id="u", name="a", memory_temperature="open").memory_temperature == "low"
    assert WorkerConfig(agent_id="a1", user_id="u", name="a").memory_temperature == "low"


def test_each_temperature_refuses_less_than_the_one_below_it(monkeypatch) -> None:
    for name in checks.ALL_CHECKS:
        monkeypatch.delenv(checks.env_name(name), raising=False)
    refusing = {
        level: {name for name in checks.ALL_CHECKS if checks.check_mode(name, temperature=level) == "on"}
        for level in ("low", "medium", "high")
    }
    # Low keeps every refusal the old closed_world mode had, and adds the floor.
    assert refusing["low"] == {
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
    assert refusing["medium"] == {checks.EVIDENCE_EXISTS, checks.PLACEHOLDER_ENTITY, checks.MEMORY_SHARE}
    # High: memory refuses nothing; every check only records.
    assert refusing["high"] == set()
    # An unknown level is low, never an unchecked one.
    assert checks.check_mode(checks.MEMORY_CITATION, temperature="open") == "on"


def test_a_wake_reads_its_own_agents_temperature(monkeypatch) -> None:
    monkeypatch.delenv(checks.env_name(checks.MEMORY_CITATION), raising=False)
    low = make_wake_state(config=SimpleNamespace(memory_temperature="low"))
    high = make_wake_state(config=SimpleNamespace(memory_temperature="high"))
    assert checks.mode_for(low, checks.MEMORY_CITATION) == "on"
    assert checks.mode_for(high, checks.MEMORY_CITATION) == "shadow"
    assert checks.mode_for(make_wake_state(config=None), checks.MEMORY_CITATION) == "on"
    assert (checks.memory_floor(low), checks.memory_floor(high), checks.memory_floor(make_wake_state(config=None))) == (0.8, 0.0, 0.8)


# ---------------------------------------------------------------------------
# External research must name a scope entity
# ---------------------------------------------------------------------------


def _scope() -> MemoryScope:
    return MemoryScope(
        seeds=["u1"],
        nodes={
            "u1": ScopeNode("u1", "n-1", "Strait of Hormuz", 0, ()),
            "u2": ScopeNode("u2", "n-2", "oil price", 1, ("f-1",)),
        },
    )


def test_a_question_is_anchored_by_a_specific_word_of_a_scope_entity() -> None:
    scope = _scope()
    assert memory_scope.anchoring_node(scope, "tanker seized near the strait of hormuz").short_id == "n-1"
    assert memory_scope.anchoring_node(scope, "oil price forecast").short_id == "n-2"
    assert memory_scope.anchoring_node(scope, "bitcoin etf inflows") is None
    # "price" and "market" tie a question to any entity, so to none.
    assert memory_scope.anchoring_node(scope, "market price") is None
    assert memory_scope.anchoring_node(None, "oil") is None
    assert memory_scope.anchoring_node(MemoryScope(), "oil") is None


def test_a_batch_keeps_its_anchored_questions_and_reports_the_rest() -> None:
    args, dropped, kept = memory_scope.anchor_external(
        _scope(), {"queries": ["bitcoin etf flows", "hormuz tanker"]}
    )
    assert (args["queries"], dropped, kept) == (["hormuz tanker"], ["bitcoin etf flows"], 1)
    _args, dropped, kept = memory_scope.anchor_external(_scope(), {"queries": ["bitcoin", "gold"]})
    assert (dropped, kept) == (["bitcoin", "gold"], 0)


def test_a_news_call_with_no_words_of_its_own_names_no_entity() -> None:
    _args, dropped, kept = memory_scope.anchor_external(_scope(), {"limit": 10})
    assert kept == 0 and dropped
    _args, dropped, kept = memory_scope.anchor_external(_scope(), {"query": "hormuz", "coins": ["BTC"]})
    assert kept == 1 and not dropped


def _wake_state(*, mode="low", enforced=True):
    return make_wake_state(config=SimpleNamespace(memory_temperature=mode), memory=MemoryContext(memory_scope_enforced=enforced, memory_scope=_scope()), audit=WakeAudit(shadow_vetoes={}, external_dropped=[]))


def test_the_executor_refuses_research_that_names_no_scope_entity(monkeypatch) -> None:
    monkeypatch.delenv(checks.env_name(checks.EXTERNAL_ANCHOR), raising=False)
    state = _wake_state()
    args, refusal = executor._anchor_external(state, "websearch", {"queries": ["bitcoin etf flows"]})
    assert refusal and "Strait of Hormuz" in refusal and "bitcoin etf flows" in refusal
    assert state.audit.external_dropped == [{"tool": "websearch", "dropped": ["bitcoin etf flows"], "kept": 0}]

    ok_args, ok = executor._anchor_external(_wake_state(), "websearch", {"queries": ["hormuz tanker"]})
    assert ok == "" and ok_args == {"queries": ["hormuz tanker"]}


def test_a_partly_anchored_batch_runs_with_its_anchored_questions(monkeypatch) -> None:
    monkeypatch.delenv(checks.env_name(checks.EXTERNAL_ANCHOR), raising=False)
    state = _wake_state()
    args, refusal = executor._anchor_external(state, "websearch", {"queries": ["gold", "hormuz tanker"]})
    assert refusal == "" and args["queries"] == ["hormuz tanker"]
    assert state.audit.external_dropped[0]["dropped"] == ["gold"]


def test_shadow_records_the_refusal_and_off_skips_the_rule(monkeypatch) -> None:
    monkeypatch.setenv(checks.env_name(checks.EXTERNAL_ANCHOR), "shadow")
    state = _wake_state()
    args, refusal = executor._anchor_external(state, "websearch", {"queries": ["gold"]})
    assert refusal == "" and args == {"queries": ["gold"]}
    assert list(state.audit.shadow_vetoes) == ["external_anchor:websearch:external_not_anchored"]
    assert state.audit.external_dropped == []

    monkeypatch.setenv(checks.env_name(checks.EXTERNAL_ANCHOR), "off")
    state = _wake_state()
    assert executor._anchor_external(state, "websearch", {"queries": ["gold"]}) == ({"queries": ["gold"]}, "")
    assert state.audit.shadow_vetoes == {}


def test_only_enforced_wakes_and_only_open_world_tools_are_held(monkeypatch) -> None:
    monkeypatch.delenv(checks.env_name(checks.EXTERNAL_ANCHOR), raising=False)
    book = _wake_state(enforced=False)
    assert executor._anchor_external(book, "websearch", {"queries": ["gold"]}) == ({"queries": ["gold"]}, "")
    # Discovery is scoped by its own rule (``scope_node``), not this one.
    state = _wake_state()
    assert executor._anchor_external(state, "find_markets", {"query": "gold"}) == ({"query": "gold"}, "")


# ---------------------------------------------------------------------------
# Claims: every statement cites what the wake held
# ---------------------------------------------------------------------------


def test_claims_are_parsed_strictly() -> None:
    claims = _parse_claims(
        [
            {"text": "Tankers were seized", "type": "fact", "ids": ["[F-BBBB0004]", "ev-1"]},
            {"text": "so the strait may close", "type": "inference", "ids": ["f-bbbb0004"]},
            {"text": "no type given", "ids": []},
            {"text": "", "type": "fact", "ids": ["f-1"]},
            "not a row",
        ]
    )
    assert [(c["type"], c["ids"]) for c in claims] == [
        ("fact", ["f-bbbb0004", "ev-1"]),
        ("inference", ["f-bbbb0004"]),
        ("fact", []),  # an unlabelled claim is held to the higher bar
    ]
    assert _parse_claims(None) == [] and _parse_claims({"text": "x"}) == []


_QUESTION = "Will tanker seizures close the strait?"


def _hormuz_wake(monkeypatch, *, mode, **fields):
    ids = node_ids()
    row = {
        **entry("0x1", stake=500.0),
        "rationale": "tanker seizure threatens the lanes [f-bbbb0004]",
        "memory_path": {"scope_node": ids["strait of hormuz"], "fact_ids": []},
        # Memory gives a seed a direction, so closed_world needs the entry to say what YES means.
        "yes_means_for_node": "up",
        **fields,
    }
    llm = ScriptedLLM(
        load_context=[
            seeded(
                {
                    "plan": "find the market",
                    "calls": [
                        {"tool": "find_markets", "arguments": {"query": "hormuz tanker"}, "scope_node": ids["strait of hormuz"]}
                    ],
                },
                "strait of hormuz",
            ),
            PLAN_NOTHING,
        ],
        reasoning=["r"],
        decision=[decision_enter(row)],
    )
    return run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1", question=_QUESTION)]}}),
        config=memory_config(memory_temperature=mode),
        zep=FakeZep(graphs={MEMORY_ZEP_USER: memory_graph()}),
        wake_role="research",
    )


@pytest.fixture(autouse=True)
def _default_modes(monkeypatch):
    for name in checks.ALL_CHECKS:
        monkeypatch.delenv(checks.env_name(name), raising=False)


_MEMORY_CLAIM = {"text": "Tanker seizures close shipping lanes", "type": "fact", "ids": ["f-bbbb0004"]}
_EVIDENCE_CLAIM = {"text": "the market prices it low", "type": "fact", "ids": ["ev-1"]}
_UNCITED_CLAIM = {"text": "traders are distracted", "type": "inference", "ids": []}


def test_low_refuses_an_entry_that_states_no_claims(monkeypatch) -> None:
    state = _hormuz_wake(monkeypatch, mode="low")
    [committed] = state.decision.entries
    assert committed.veto_reason == "claim_unsupported"


def test_low_accepts_claims_that_cite_memory_the_entry_rests_on(monkeypatch) -> None:
    state = _hormuz_wake(
        monkeypatch,
        mode="low",
        claims=[
            _MEMORY_CLAIM,
            {"text": "so this market is likelier than it prices", "type": "inference", "ids": ["f-bbbb0004"]},
        ],
    )
    [committed] = state.decision.entries
    assert committed.veto_reason == ""
    assert committed.memory_grounding == {
        "temperature": "low",
        "in_memory": True,
        "outside_reason": "",
        "claims": 2,
        "market_quotes": 0,
        "memory_claims": 2,
        "share": 1.0,
        "floor": 0.8,
        "meets_floor": True,
    }


def test_low_refuses_a_claim_citing_evidence_that_does_not_exist(monkeypatch) -> None:
    state = _hormuz_wake(
        monkeypatch,
        mode="low",
        claims=[{"text": "A leaked memo says it closes", "type": "fact", "ids": ["ev-99"]}],
    )
    [committed] = state.decision.entries
    assert committed.veto_reason == "claim_unsupported"


def _count_market_evidence(monkeypatch) -> None:
    # The only evidence these wakes hold comes from find_markets. Counted as a
    # belief here, so the floor's arithmetic can be read; the quote rule has
    # its own test below.
    monkeypatch.setattr(memory_scope, "MARKET_DATA_TOOLS", frozenset())


def test_low_refuses_an_entry_whose_claims_are_under_80_percent_memory(monkeypatch) -> None:
    _count_market_evidence(monkeypatch)
    # Four claims, three citing memory: 75%. Every claim cites something held,
    # so the only refusal is the floor.
    state = _hormuz_wake(
        monkeypatch, mode="low", claims=[_MEMORY_CLAIM, _MEMORY_CLAIM, _MEMORY_CLAIM, _EVIDENCE_CLAIM]
    )
    [committed] = state.decision.entries
    assert committed.veto_reason == "below_memory_floor"
    assert committed.memory_grounding["share"] == 0.75
    state = _hormuz_wake(
        monkeypatch,
        mode="low",
        claims=[_MEMORY_CLAIM, _MEMORY_CLAIM, _MEMORY_CLAIM, _MEMORY_CLAIM, _EVIDENCE_CLAIM],
    )
    assert state.decision.kept_entries  # 80% exactly meets it


def test_a_claim_that_only_quotes_the_market_is_not_counted(monkeypatch) -> None:
    # "YES trades at 0.30 [ev-1]", from find_markets, states a price, not a belief.
    state = _hormuz_wake(monkeypatch, mode="low", claims=[_MEMORY_CLAIM, _MEMORY_CLAIM, _EVIDENCE_CLAIM])
    [committed] = state.decision.entries
    assert committed.veto_reason == ""
    grounding = committed.memory_grounding
    assert (grounding["claims"], grounding["market_quotes"], grounding["share"]) == (2, 1, 1.0)


def test_naming_a_scope_entity_the_market_is_not_about_earns_no_memory(monkeypatch) -> None:
    # A medium entry names the strait, but its market is about ETF inflows: the
    # strait's path facts it cites do not count, so it is under 40%.
    path_fact = {"text": "seizures disrupt the lanes", "type": "fact", "ids": ["f-bbbb0004"]}
    state = _outside_scope_named_wake(monkeypatch, claims=[path_fact, path_fact])
    [committed] = state.decision.entries
    assert committed.memory_grounding["outside_reason"] == "out_of_memory_scope"
    assert committed.memory_grounding["memory_claims"] == 0
    assert committed.veto_reason == "below_memory_floor"


def _by_query(markets_by_word):
    """find_markets that answers by the query's words, so the loop's own search
    for a scope entity does not surface a market that entity is not about."""

    async def call(name, arguments=None, **kwargs):
        query = str((arguments or {}).get("query") or "").lower()
        found = [m for word, rows in markets_by_word.items() if word in query for m in rows]
        return {"tool": name, "success": True, "data": {"markets": found}, "error": None}

    return call


def _outside_scope_named_wake(monkeypatch, *, claims):
    ids = node_ids()
    row = {
        **entry("0x2", stake=500.0),
        "rationale": "inflows [f-bbbb0004]",
        "memory_path": {"scope_node": ids["strait of hormuz"], "fact_ids": []},
        "claims": claims,
    }
    llm = ScriptedLLM(
        load_context=[
            seeded(
                {
                    "plan": "find the market",
                    "calls": [{"tool": "find_markets", "arguments": {"query": "etf inflows"}}],
                },
                "strait of hormuz",
            ),
            PLAN_NOTHING,
        ],
        reasoning=["r"],
        decision=[decision_enter(row)],
    )
    return run_loop(
        monkeypatch,
        llm=llm,
        tools=_by_query({"etf": [market("0x2", question="Will ETF inflows top $1B?")]}),
        config=memory_config(memory_temperature="medium"),
        zep=FakeZep(graphs={MEMORY_ZEP_USER: memory_graph()}),
        wake_role="research",
    )


def test_an_entry_outside_memory_is_sized_as_proposed_with_no_hop_discount(monkeypatch) -> None:
    inside = _hormuz_wake(monkeypatch, mode="high", claims=[_MEMORY_CLAIM])
    outside = _hormuz_wake(monkeypatch, mode="high", memory_path={}, claims=[_MEMORY_CLAIM])
    [kept_in], [kept_out] = inside.decision.entries, outside.decision.entries
    assert not kept_in.outside_memory and kept_out.outside_memory
    assert kept_out.stake_usd == kept_in.stake_usd
    assert kept_out.stake_clamp_reason != "outside_memory"


def _scaled(stake, *, outside=False, hop=3, floor=1.0):
    from types import SimpleNamespace

    from orchestrator.loop import decision

    row = SimpleNamespace(
        stake_usd=stake, outside_memory=outside, memory_hop=hop, stake_clamped_from=None, stake_clamp_reason="",
        venue_minimum_stake_usd=floor,
    )
    decision._scale_for_memory_hop(row)
    return row


def test_a_memory_scale_never_cuts_a_viable_stake_below_the_venue_minimum() -> None:
    # $1.83 at the deepest hop would halve to $0.92, which the veto would drop as
    # below_venue_minimum; the discount stops at the entry's own venue minimum
    # (here $1.00, what the market's terms gave for this entry).
    row = _scaled(1.83)
    assert row.stake_usd == 1.0 and row.stake_clamp_reason == "memory_hop" and row.stake_clamped_from == 1.83
    assert _scaled(1.0).stake_usd == 1.0
    # Above the floor the scale is unchanged, and below the minimum it is left to the veto.
    assert _scaled(5.0).stake_usd == 2.5
    assert _scaled(0.8).stake_usd == 0.4
    # The floor is the entry's own, not a constant: a market that needs $2.35 holds the discount there.
    assert _scaled(4.0, floor=2.35).stake_usd == 2.35
    # An entry whose minimum is unknown is vetoed later; the discount does not invent a floor for it.
    assert _scaled(1.83, floor=None).stake_usd == 0.92


def test_an_outside_memory_stake_is_never_scaled() -> None:
    for stake in (0.8, 1.0, 1.83, 5.0):
        row = _scaled(stake, outside=True, hop=3)
        assert row.stake_usd == stake and row.stake_clamped_from is None and row.stake_clamp_reason == ""


def test_above_low_the_decision_schema_does_not_demand_a_memory_path() -> None:
    from orchestrator.loop import prompts

    def path_schema(confined):
        schema = prompts.decision_response_format(force_commit=True, memory_confined=confined)
        return schema["json_schema"]["schema"]["properties"]["entries"]["items"]["properties"]["memory_path"]

    assert path_schema(True)["required"] == ["scope_node"]
    assert "required" not in path_schema(False)
    assert "flagged outside memory" in path_schema(False)["description"]


def test_a_placeholder_seed_is_refused_only_where_the_temperature_refuses(monkeypatch) -> None:
    monkeypatch.delenv(checks.env_name(checks.PLACEHOLDER_ENTITY), raising=False)
    memory = SimpleNamespace(node_name=lambda uuid: "named exchange")
    assert memory_scope.placeholder_rejected(memory, "u1")
    assert memory_scope.placeholder_rejected(memory, "u1", temperature="medium")
    assert not memory_scope.placeholder_rejected(memory, "u1", temperature="high")


def test_a_medium_guard_sees_memory_facts_outside_the_scope() -> None:
    from orchestrator.loop import guard

    node = SimpleNamespace(uuid="u1", short_id="n-1", name="Strait", hop=0)
    facts = [
        SimpleNamespace(id="f-in01", uuid="a", source="u1", target="u2", text="seizures close the strait", name="x"),
        SimpleNamespace(id="f-out1", uuid="b", source="u3", target="u4", text="OPEC quotas cap output", name="y"),
    ]
    memory = SimpleNamespace(active=True, ids={"f-in01", "f-out1"}, node_ids={}, facts=facts)

    def sheet(level):
        state = make_wake_state(evidence=None, config=SimpleNamespace(memory_temperature=level), memory=MemoryContext(memory_scope=SimpleNamespace(nodes=[node], ordered=lambda: [node]), operator_memory=memory), trails=WakeTrails(id_registry={}))
        return guard.BoundarySheet.from_state(state).text

    assert "f-out1" not in sheet("low")
    assert "f-in01" in sheet("medium") and "f-out1" in sheet("medium")


def test_medium_keeps_what_low_refuses_down_to_40_percent(monkeypatch) -> None:
    _count_market_evidence(monkeypatch)
    state = _hormuz_wake(monkeypatch, mode="medium", claims=[_MEMORY_CLAIM, _EVIDENCE_CLAIM])
    assert state.decision.kept_entries
    assert state.decision.entries[0].memory_grounding["share"] == 0.5
    state = _hormuz_wake(
        monkeypatch, mode="medium", claims=[_MEMORY_CLAIM, _EVIDENCE_CLAIM, _UNCITED_CLAIM]
    )
    [committed] = state.decision.entries
    assert committed.veto_reason == "below_memory_floor"  # 1 of 3 is 33%
    # An uncited claim is recorded, not refused, above low.
    assert "claim_evidence:0x1:claim_unsupported" in state.audit.shadow_vetoes


def test_high_never_refuses_for_memory_and_flags_the_share(monkeypatch) -> None:
    state = _hormuz_wake(monkeypatch, mode="high")
    [committed] = state.decision.entries
    assert committed.veto_reason == ""
    assert committed.memory_grounding["in_memory"] is True
    assert (committed.memory_grounding["share"], committed.memory_grounding["floor"]) == (0.0, 0.0)
    assert "claim_evidence:0x1:claim_unsupported" in state.audit.shadow_vetoes


def test_above_low_an_entry_outside_the_scope_is_flagged_not_refused(monkeypatch) -> None:
    state = _hormuz_wake(monkeypatch, mode="low", memory_path={}, claims=[_MEMORY_CLAIM])
    assert state.decision.entries[0].veto_reason == "out_of_memory_scope"
    for level in ("medium", "high"):
        state = _hormuz_wake(monkeypatch, mode=level, memory_path={}, claims=[_MEMORY_CLAIM])
        [committed] = state.decision.entries
        assert committed.veto_reason == "", level
        assert committed.memory_grounding["in_memory"] is False
        assert committed.memory_grounding["outside_reason"] == "out_of_memory_scope"


def test_a_number_the_cited_evidence_lacks_is_recorded_not_refused(monkeypatch) -> None:
    state = _hormuz_wake(
        monkeypatch,
        mode="low",
        claims=[
            {"text": "Brent rose 87 percent on the seizure", "type": "fact", "ids": ["f-bbbb0004", "ev-1"]},
        ],
    )
    assert state.decision.kept_entries
    assert "claim_support:0x1:claim_number_unsupported" in state.audit.shadow_vetoes


# ---------------------------------------------------------------------------
# An event nothing in memory is about
# ---------------------------------------------------------------------------


def _outside_memory_wake(monkeypatch, *, mode, **fields):
    row = {**entry("0x2", stake=500.0), "rationale": "inflows are accelerating [ev-1]", **fields}
    llm = ScriptedLLM(
        load_context=[
            {
                "plan": "nothing in memory is about this; research it anyway",
                "calls": [{"tool": "find_markets", "arguments": {"query": "bitcoin etf inflows"}}],
                "seed_node_ids": [],
                "memory_ids": [],
            },
            PLAN_NOTHING,
        ],
        reasoning=["r"],
        decision=[decision_enter(row)],
    )
    return run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x2", question="Will ETF inflows top $1B?")]}}),
        config=memory_config(memory_temperature=mode),
        zep=FakeZep(graphs={MEMORY_ZEP_USER: memory_graph()}),
        wake_role="research",
    )


def test_low_skips_an_event_memory_is_not_about_before_research(monkeypatch) -> None:
    state = _outside_memory_wake(monkeypatch, mode="low", claims=[_MEMORY_CLAIM])
    assert state.memory.memory_unrelated and not state.memory.memory_outside
    assert state.decision.skip_reason == "memory_unrelated"
    assert [c["reason"] for c in state.passes[0].skipped_calls] == ["memory_unrelated"]


def test_medium_researches_an_event_outside_memory_and_flags_the_trade(monkeypatch) -> None:
    state = _outside_memory_wake(monkeypatch, mode="medium", claims=[_MEMORY_CLAIM, _EVIDENCE_CLAIM])
    assert state.memory.memory_outside and not state.memory.memory_unrelated
    # The discovery call ran untagged: nothing was dropped for scope.
    assert state.memory.memory_outside_calls == 1
    assert not [c for c in state.passes[0].skipped_calls if c["reason"] == "out_of_memory_scope"]
    [committed] = state.decision.entries
    assert committed.veto_reason == ""
    assert committed.memory_grounding["in_memory"] is False
    assert committed.memory_grounding["outside_reason"] == "event_outside_memory"
    audit = record.operator_memory_audit(state)
    assert (audit["outside_memory"], audit["temperature"], audit["floor"]) == (True, "medium", 0.4)
    assert audit["grounding"][0]["in_memory"] is False
    assert record.abstention(state) == {}


def test_medium_asks_no_memory_share_of_an_event_memory_is_not_about(monkeypatch) -> None:
    # Nothing in memory is about the event, so no claim could honestly cite it.
    state = _outside_memory_wake(monkeypatch, mode="medium", claims=[_EVIDENCE_CLAIM])
    [committed] = state.decision.entries
    assert committed.veto_reason == ""
    assert (committed.memory_grounding["floor"], committed.memory_grounding["share"]) == (0.0, 0.0)


def test_only_memory_about_the_trade_counts_toward_the_floor(monkeypatch) -> None:
    # f-bbbb0001 (tariff headlines) is in memory but says nothing about tankers
    # or the strait: citing it does not ground an entry on this market.
    unrelated = {"text": "headlines are unreliable", "type": "fact", "ids": ["f-bbbb0001"]}
    state = _hormuz_wake(monkeypatch, mode="medium", memory_path={}, claims=[unrelated, unrelated])
    [committed] = state.decision.entries
    assert committed.veto_reason == "below_memory_floor"
    assert committed.memory_grounding["memory_claims"] == 0
    # The same claims citing the tanker-seizure fact the market is about do count.
    state = _hormuz_wake(monkeypatch, mode="medium", memory_path={}, claims=[_MEMORY_CLAIM, unrelated])
    assert state.decision.entries[0].memory_grounding["memory_claims"] == 1
    assert state.decision.kept_entries


def test_an_entry_refused_before_the_memory_checks_is_still_flagged(monkeypatch) -> None:
    state = _hormuz_wake(monkeypatch, mode="low", memory_path={}, claims=[_MEMORY_CLAIM])
    [committed] = state.decision.entries
    assert committed.veto_reason == "out_of_memory_scope"
    assert committed.memory_grounding["in_memory"] is False
    assert record.operator_memory_audit(state)["grounding"][0]["veto_reason"] == "out_of_memory_scope"


@pytest.mark.parametrize("zep", [FakeZep(fail=True), FakeZep()], ids=["unloadable", "empty"])
def test_above_low_unusable_memory_never_skips_the_wake(monkeypatch, zep) -> None:
    for level in ("medium", "high"):
        llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
        state = run_loop(
            monkeypatch,
            llm=llm,
            tools=tool_stub({}),
            config=memory_config(memory_temperature=level),
            zep=zep,
            wake_role="research",
        )
        assert state.decision.skip_reason not in {"memory_unavailable", "memory_empty"}, level
        assert state.memory.memory_outside and llm.calls, level
    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    state = run_loop(
        monkeypatch, llm=llm, tools=tool_stub({}), config=memory_config(), zep=zep, wake_role="research"
    )
    assert state.decision.skip_reason in {"memory_unavailable", "memory_empty", "memory_unrelated"}


def test_high_trades_an_event_outside_memory_with_no_memory_at_all(monkeypatch) -> None:
    state = _outside_memory_wake(monkeypatch, mode="high", claims=[_EVIDENCE_CLAIM])
    [committed] = state.decision.entries
    assert committed.veto_reason == ""
    assert committed.memory_grounding["in_memory"] is False
    assert committed.memory_grounding["share"] == 0.0
    brief = record.build_reply(state)
    assert "outside memory (0% of claims cite memory)" in brief


def test_a_position_opened_outside_memory_is_booked_and_held_as_such() -> None:
    from contracts.runtime.position import decision_view, memory_path_condition
    from orchestrator.trading.intent_builder import _booked_memory_path

    outside = SimpleNamespace(
        memory_grounding={"in_memory": False, "outside_reason": "event_outside_memory", "temperature": "high"},
        memory_path={"scope_node": "n-made-up"},
    )
    booked = _booked_memory_path(outside)
    assert booked == {"outside_memory": True, "outside_reason": "event_outside_memory", "temperature": "high"}
    row = {"entry_conditions": [memory_path_condition(booked)]}
    assert decision_view(row)["memory_path"]["outside_memory"] is True
    assert memory_scope.held_path_status(None, booked) == memory_scope.HELD_OUTSIDE_MEMORY
    # The book wake is not told to leave it alone, as it is for a broken path.
    assert memory_scope.held_scope_block({"p1": {"status": memory_scope.HELD_OUTSIDE_MEMORY, "title": "t"}}) == ""
    inside = SimpleNamespace(memory_grounding={"in_memory": True}, memory_path={"scope_node": "n-1"})
    assert _booked_memory_path(inside) == {"scope_node": "n-1"}


def test_a_medium_steer_corrects_the_fact_not_the_scope() -> None:
    from orchestrator.loop import guard

    rows = [{"kind": guard.OUTSIDE_KNOWLEDGE_FACT, "span": "Brent hit 147"}]
    low = guard.steer_note(rows, ["Strait of Hormuz"])
    medium = guard.steer_note(rows, ["Strait of Hormuz"], temperature="medium")
    assert "Reason only about the entities in your memory scope" in low
    assert "Reason only about" not in medium and "outside your memory scope" in medium


def test_every_stage_is_told_its_temperature() -> None:
    from orchestrator.loop import prompts

    low = prompts.memory_temperature_text("low", floor=0.8)
    medium = prompts.memory_temperature_text("medium", floor=0.4, outside=True)
    high = prompts.memory_temperature_text("high", floor=0.0)
    assert "80%" in low and "below_memory_floor" in low
    assert "40%" in medium and "no Memory scope" in medium
    assert "never refuses you" in high and "%" not in high


# ---------------------------------------------------------------------------
# Abstention is a recorded outcome
# ---------------------------------------------------------------------------


def test_an_event_memory_is_not_about_is_recorded_as_insufficient_memory(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[{"plan": "nothing in memory", "calls": [], "seed_node_ids": [], "memory_ids": []}, PLAN_NOTHING],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch, llm=llm, tools=tool_stub({}), config=memory_config(), zep=FakeZep(), wake_role="research"
    )
    assert record.abstention(state) == {"status": "insufficient_memory", "reason": "no_memory_seed"}
    assert record.build_loop_audit(state)["abstention"]["status"] == "insufficient_memory"


def test_a_wake_whose_every_entry_the_gate_refused_is_recorded_as_abstained(monkeypatch) -> None:
    state = _hormuz_wake(monkeypatch, mode="low")
    assert record.abstention(state) == {"status": "abstained_by_gate", "reason": "claim_unsupported", "vetoed": 1}


def test_a_wake_that_commits_records_no_abstention(monkeypatch) -> None:
    state = _hormuz_wake(monkeypatch, mode="low", claims=[_MEMORY_CLAIM])
    assert record.abstention(state) == {}


# ---------------------------------------------------------------------------
# Memory search is sealed to the wake's snapshot
# ---------------------------------------------------------------------------


def _search(monkeypatch, memory):
    from orchestrator.mcp import memory_tools

    hit_nodes = [SimpleNamespace(uuid_="n-known"), SimpleNamespace(uuid_="n-new")]
    hit_edges = [SimpleNamespace(uuid_="e-known"), SimpleNamespace(uuid_="e-new")]
    monkeypatch.setattr("graph.graph_retrieval.search_focused_graph", lambda zep, uid, q: (hit_nodes, hit_edges))
    monkeypatch.setattr("graph.graph_retrieval.serialize_focused_nodes", lambda xs: [x.uuid_ for x in xs])
    monkeypatch.setattr("graph.graph_retrieval.serialize_focused_edges", lambda xs: [x.uuid_ for x in xs])
    monkeypatch.setattr(
        "graph.graph_retrieval.memory_search_payload", lambda q, n, e: {"nodes": n, "edges": e}
    )
    monkeypatch.setattr("graph.graph_retrieval.format_focused_context", lambda n, e: "live")
    monkeypatch.setattr(memory_tools, "_pinned_search_block", lambda *a, **k: "pinned")
    target = SimpleNamespace(zep_user_id="zu", graph_id="g", label="g")
    return memory_tools._search_graph(zep=None, target=target, query="q", depth=1, memory=memory)


def test_a_search_hit_outside_the_snapshot_is_dropped_and_counted(monkeypatch) -> None:
    memory = SimpleNamespace(
        active=True,
        has_graph=lambda uid: True,
        facts=[SimpleNamespace(uuid="e-known")],
        nodes={"n-known": ("name", ())},
    )
    out = _search(monkeypatch, memory)
    assert out["outside_snapshot"] == 2
    assert out["memory_search"] == {"nodes": ["n-known"], "edges": ["e-known"]}
    assert (out["node_count"], out["edge_count"]) == (1, 1)


def test_without_a_loaded_snapshot_the_search_is_not_filtered(monkeypatch) -> None:
    memory = SimpleNamespace(active=True, has_graph=lambda uid: False, facts=[], nodes={})
    out = _search(monkeypatch, memory)
    assert out["outside_snapshot"] == 0
    assert out["memory_search"]["edges"] == ["e-known", "e-new"]
