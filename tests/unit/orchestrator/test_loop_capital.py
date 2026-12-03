"""Control-flow tests for the orchestrator wake loop."""
from __future__ import annotations

from tests.unit.orchestrator.conftest import *  # noqa: F403
from tests.unit.orchestrator.conftest import _bulk_fetcher, _enter_with, _exit_wake, _settle_with

# ---------------------------------------------------------------------------
# Vetoes and capital
# ---------------------------------------------------------------------------


def test_veto_market_no_tool_ever_returned(monkeypatch) -> None:
    state = _enter_with(monkeypatch, [entry("0xhallucinated")])
    assert state.decision.entries[0].veto_reason == VETO_UNKNOWN_MARKET
    assert state.final_action == "ignore_event"


def test_veto_market_already_held(monkeypatch) -> None:
    state = _enter_with(
        monkeypatch,
        [entry("0x1")],
        open_positions=[{"condition_id": "0x1", "status": "open"}],
    )
    assert state.decision.entries[0].veto_reason == VETO_OPEN_POSITION


def test_one_veto_does_not_take_down_the_other_leg(monkeypatch) -> None:
    tools = tool_stub({"find_markets": {"markets": [market("0x1"), market("0x2", price=0.6)]}})
    state = _enter_with(
        monkeypatch, [entry("0x1"), entry("0xghost")], tools=tools
    )
    assert state.decision.kept_entries[0].condition_id == "0x1"
    assert state.decision.vetoed_entries[0].veto_reason == VETO_UNKNOWN_MARKET
    assert state.final_action == "enter_position"


def test_entry_exit_conditions_are_parsed_and_kept(monkeypatch) -> None:
    state = _enter_with(
        monkeypatch,
        [
            entry(
                "0x1",
                p=0.55,
                m=0.30,
                confidence=1.0,
                exit_conditions=[
                    {"type": "stop_loss", "threshold": 0.18, "description": "thesis breaks"},
                    {"type": "not_a_real_type", "threshold": 0.5},
                    {"type": "take_profit", "threshold": 2.0},
                    {"type": "stop_loss"},
                ],
            )
        ],
    )
    kept = state.decision.kept_entries[0].exit_conditions
    assert kept == [
        {"type": "stop_loss", "threshold": 0.18, "description": "thesis breaks"},
        # The take-profit is the entry's estimate, whatever the model wrote.
        {"type": "take_profit", "threshold": 0.55, "description": ""},
    ]


def test_an_estimate_under_a_cent_above_the_price_leaves_no_take_profit(monkeypatch) -> None:
    from orchestrator.loop.vetoes import VETO_NO_TARGET_ROOM

    state = _enter_with(monkeypatch, [entry("0x1", p=0.304, m=0.30, confidence=1.0)])
    assert state.decision.entries[0].veto_reason == VETO_NO_TARGET_ROOM


def test_sizing_follows_the_agents_configured_capital_not_a_constant(monkeypatch) -> None:
    config = make_config()
    config.scoring_policy.starting_capital_usd = 1_000.0
    state = _enter_with(
        monkeypatch,
        [entry("0x1", stake=9_000.0)],
        config=config,
        bankroll=Bankroll(starting_capital_usd=1_000.0),
    )
    kept = state.decision.kept_entries[0]
    assert kept.stake_usd <= 1_000.0 * MAX_FRACTION
    assert kept.stake_usd > 0
    at_ten_thousand = _enter_with(monkeypatch, [entry("0x1", stake=9_000.0)])
    assert kept.stake_usd == pytest.approx(
        at_ten_thousand.decision.kept_entries[0].stake_usd / 10.0, abs=0.01
    )


def test_two_entries_in_one_wake_cannot_collectively_overspend(monkeypatch) -> None:
    state = _enter_with(
        monkeypatch,
        [entry("0x1", stake=500.0), entry("0x2", stake=500.0), entry("0x3", stake=500.0)],
        tools=tool_stub(
            {"find_markets": {"markets": [market("0x1"), market("0x2"), market("0x3")]}}
        ),
        bankroll=Bankroll(starting_capital_usd=10_000.0, committed_usd=9_880.0),
    )
    awarded = sum(e.stake_usd or 0.0 for e in state.decision.entries)
    assert awarded <= 120.0


def test_an_agent_with_no_free_cash_enters_nothing(monkeypatch) -> None:
    state = _enter_with(
        monkeypatch,
        [entry("0x1", stake=200.0)],
        bankroll=Bankroll(starting_capital_usd=10_000.0, committed_usd=10_000.0),
    )
    assert state.decision.kept_entries == []
    assert state.decision.entries[0].veto_reason == VETO_INSUFFICIENT_CAPITAL
    assert state.final_action == "ignore_event"


def test_veto_cluster_exposure_exceeded(monkeypatch) -> None:
    from contracts.agent.scoring_policy import ScoringPolicy

    config = make_config(scoring_policy=ScoringPolicy(max_cluster_exposure_fraction=0.05))
    state = _enter_with(
        monkeypatch,
        [entry("0x1", stake=300.0), entry("0x2", stake=300.0)],
        tools=tool_stub({"find_markets": {"markets": [market("0x1"), market("0x2")]}}),
        config=config,
        bankroll=Bankroll(starting_capital_usd=10_000.0),
    )
    first, second = state.decision.entries
    assert first.kept
    assert second.veto_reason == VETO_CLUSTER_EXPOSURE


# ---------------------------------------------------------------------------
# The book check through the loop
# ---------------------------------------------------------------------------


def test_a_resolved_position_is_flagged_before_the_agent_is_asked_anything(monkeypatch) -> None:
    from orchestrator.loop.record import build_run_payload

    state = _settle_with(monkeypatch, positions=[held_position()], mark=0.99, closed=True)

    resolved = state.book.signals.resolved
    assert [(s.position_id, s.reason, s.exit_price) for s in resolved] == [
        ("sim-1", "market_closed", 1.0)
    ]
    assert state.book.positions == []

    payload = build_run_payload(state)
    assert [
        (op["position_id"], op["kind"], op["reason"])
        for op in payload.execution_intent["operations"]
    ] == [("sim-1", "exit", "market_closed")]


def test_a_resolution_leaves_the_book_but_not_the_bankroll(monkeypatch) -> None:
    """The worker books nothing: the freed stake is the control plane's to release."""
    state = _settle_with(
        monkeypatch,
        positions=[held_position(stake=200.0)],
        mark=0.99,
        closed=True,
        bankroll=Bankroll(starting_capital_usd=10_000.0, committed_usd=200.0, open_positions=1),
    )
    assert state.book.positions == []
    assert state.book.bankroll.committed_usd == 200.0
    assert state.book.bankroll.realized_pnl_usd == 0.0


def test_the_book_check_never_flags_a_position_it_could_not_price(monkeypatch) -> None:
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(
        book_signals, "market_fetcher", lambda state: _bulk_fetcher(per_cid=lambda cid: None)
    )
    llm = ScriptedLLM(load_context=[PLAN_FIND], reasoning=["r"], decision=[DECISION_SKIP])
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        open_positions=[held_position()],
    )
    assert state.book.signals.resolved == []
    assert len(state.book.positions) == 1


def test_a_book_check_failure_does_not_kill_the_wake(monkeypatch) -> None:
    from orchestrator.runtime import book_signals

    def _explode(state):
        raise RuntimeError("mcp is down")

    monkeypatch.setattr(book_signals, "market_fetcher", _explode)
    llm = ScriptedLLM(load_context=[PLAN_FIND], reasoning=["r"], decision=[DECISION_SKIP])
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        open_positions=[held_position()],
    )
    assert state.error is None
    assert state.decision is not None
    assert len(state.book.positions) == 1


def test_the_audit_records_every_pass_and_its_reasoning(monkeypatch) -> None:
    from orchestrator.loop.record import build_loop_audit

    llm = ScriptedLLM(
        load_context=[PLAN_FIND, PLAN_NOTHING],
        reasoning=["FIRST", "SECOND"],
        decision=[DECISION_GATHER, decision_enter(entry())],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
    )
    audit = build_loop_audit(state)

    assert audit["rounds"] == 2
    assert [p["round"] for p in audit["records"]] == [1, 2]
    assert audit["records"][0]["reasoning"] == "FIRST"
    assert audit["records"][0]["decision"]["act"] == ACT_GATHER
    assert audit["records"][1]["decision"]["act"] == ACT_ENTER
    assert audit["final"]["act"] == ACT_ENTER
    assert 6 <= audit["llm_calls"] <= 2 * (2 + MAX_CONTEXT_STEPS)


# ---------------------------------------------------------------------------
# Agent-decided exits
# ---------------------------------------------------------------------------


def test_act_exit_never_opens_the_entries_it_was_sent_with(monkeypatch) -> None:
    state = _exit_wake(
        monkeypatch,
        {
            "working_state": {"thesis": "t"},
            "act": "exit",
            "entries": [entry("0x1")],
            "exits": [exit_item()],
        },
    )
    assert state.decision.act == ACT_SKIP
    assert state.decision.kept_entries == []
    assert len(state.decision.kept_exits) == 1


def test_a_paper_kept_exit_emits_a_priced_exit_operation(monkeypatch) -> None:
    from orchestrator.loop.record import build_reply, build_run_payload

    state = _exit_wake(
        monkeypatch,
        {
            "working_state": {"thesis": "t"},
            "act": "exit",
            "exits": [exit_item()],
        },
    )
    payload = build_run_payload(state)
    [operation] = payload.execution_intent["operations"]
    assert operation["kind"] == "exit"
    assert operation["exit_price"] == 0.36
    assert "close" in build_reply(state).lower()


def test_one_wake_can_close_one_position_and_open_another(monkeypatch) -> None:
    from orchestrator.loop.record import build_run_payload
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36))
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["r"],
        decision=[
            {
                "working_state": {"thesis": "rotate"},
                "act": "enter",
                "entries": [entry("0x1")],
                "exits": [exit_item()],
            }
        ],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        open_positions=[held_position(condition_id="0x9")],
    )
    assert state.decision.kept_entries and state.decision.kept_exits
    assert state.action_summary["entered"] == 1
    assert state.action_summary["exited"] == 1
    assert state.final_action == "enter_position"
    payload = build_run_payload(state)
    assert [op["kind"] for op in payload.execution_intent["operations"]] == ["exit", "enter"]


def test_an_exit_with_no_price_is_never_closed(monkeypatch) -> None:
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(
        book_signals, "market_fetcher", lambda state: _bulk_fetcher(per_cid=lambda cid: None)
    )
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["r"],
        decision=[{"act": "skip", "exits": [exit_item()]}],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
    )
    assert state.decision.exits[0].veto_reason == VETO_EXIT_NO_PRICE
    assert state.decision.kept_exits == []


def test_an_exit_in_a_market_past_its_end_date_is_kept_while_it_still_trades(monkeypatch) -> None:
    """Only a NEW entry is refused past the end date. A held position stays open
    until the provider closes the market, so the agent may still close it."""
    from orchestrator.runtime import book_signals

    row = market("0x9", price=0.33, end_date="2020-01-01T00:00:00Z")
    monkeypatch.setattr(
        book_signals, "market_fetcher", lambda state: _bulk_fetcher(per_cid=lambda cid: row)
    )
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["r"],
        decision=[{"act": "skip", "exits": [exit_item()]}],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
    )
    assert state.book.signals.resolved == []
    assert state.decision.exits[0].veto_reason == ""
    assert len(state.decision.kept_exits) == 1


def test_position_adjustment_is_kept_and_bounded_thresholds_pass(monkeypatch) -> None:
    state = _exit_wake(
        monkeypatch,
        {"act": "skip", "adjustments": [adjustment_item()]},
    )
    assert state.decision.adjustments[0].veto_reason == ""
    kept = state.decision.kept_adjustments[0]
    assert kept.exit_conditions == [
        {"type": "stop_loss", "threshold": 0.20, "description": "widened"},
        # A revision never drops the position's take-profit.
        {"type": "take_profit", "threshold": 0.45, "description": "tp"},
    ]
    assert kept.entry_price == pytest.approx(0.30)
    assert kept.side == "yes"


def test_an_entry_without_both_exit_levels_is_vetoed(monkeypatch) -> None:
    """Take-profit and stop-loss are both required; one without the other never opens."""
    from orchestrator.loop.vetoes import VETO_MISSING_EXIT_LEVELS

    tools = tool_stub(
        {"find_markets": {"markets": [market("0x1", price=0.30), market("0x2", price=0.30)]}}
    )
    state = _enter_with(
        monkeypatch,
        [
            entry("0x1", exit_conditions=[{"type": "take_profit", "threshold": 0.5}]),
            entry("0x2"),
        ],
        tools=tools,
    )
    reasons = {e.condition_id: e.veto_reason for e in state.decision.entries}
    assert reasons == {"0x1": VETO_MISSING_EXIT_LEVELS, "0x2": ""}


def test_an_untradeable_binary_card_is_not_vetoed_as_payoff_not_supported(monkeypatch) -> None:
    """A card the venue marked untradeable is vetoed under the card's own
    reason, and an expired one as market_closed before any venue check runs.

    The wrong behaviour: every ``tradeable=False`` card, including a binary
    market with an empty book and one past its end date, read
    payoff_not_supported, as if it were a scalar market."""
    from orchestrator.loop.vetoes import (
        VETO_MARKET_CLOSED,
        VETO_NO_QUOTE,
        VETO_MARKET_NOT_TRADABLE,
    )

    def untradeable(cid, **fields):
        card = {**market(cid, price=0.40, **fields), "tradeable": False}
        card.pop("yes_ask")
        card.pop("no_ask")
        return card

    cards = [
        {**untradeable("0x1"), "not_tradeable_reason": "no_quote"},
        {**untradeable("0x2", end_date="2020-01-01T00:00:00Z"), "not_tradeable_reason": "no_quote"},
        untradeable("0x3"),
    ]
    state = _enter_with(
        monkeypatch,
        [entry("0x1"), entry("0x2"), entry("0x3")],
        tools=tool_stub({"find_markets": {"markets": cards}}),
    )
    reasons = {e.condition_id: e.veto_reason for e in state.decision.entries}
    assert reasons == {
        "0x1": VETO_NO_QUOTE,
        "0x2": VETO_MARKET_CLOSED,
        "0x3": VETO_MARKET_NOT_TRADABLE,
    }
    assert state.final_action == "ignore_event"


def _causal_graph() -> dict:
    """The conftest graph with its chain typed as causes, as the ontology writes them:
    tariff headlines → trade deals → shipping lanes → strait of hormuz."""
    import copy

    graph = copy.deepcopy(memory_graph())
    for edge in graph["edges"]:
        if edge["uuid_"].startswith(("bbbb0002", "bbbb0003", "bbbb0004")):
            edge["name"] = "INFLUENCES"
    return graph


def _scoped_entry_wake(monkeypatch, row, *, seed, question="Will X?", graph=None):
    graph = graph or memory_graph()
    ids = node_ids(graph)
    llm = ScriptedLLM(
        load_context=[
            seeded(
                {
                    "plan": "find candidate markets",
                    "calls": [
                        {"tool": "find_markets", "arguments": {"query": "hormuz tanker"}, "scope_node": ids[seed]}
                    ],
                },
                seed,
                graph=graph,
            ),
            PLAN_NOTHING,
        ],
        reasoning=["r"],
        decision=[decision_enter(row)],
    )
    return run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1", question=question)]}}),
        config=memory_config(),
        zep=FakeZep(graphs={MEMORY_ZEP_USER: graph}),
        wake_role="research",
    )


def test_an_in_scope_entry_keeps_the_stake_it_would_have_without_memory(monkeypatch) -> None:
    """Inside the scope, memory still never resizes a seed-level entry: the same
    entry commits at the same Kelly-sized stake as with no memory at all."""
    plain = _enter_with(monkeypatch, [entry("0x1", stake=500.0)])
    hormuz = node_ids()["strait of hormuz"]
    pinned = _scoped_entry_wake(
        monkeypatch,
        {
            **entry("0x1", stake=500.0),
            # The tanker-seizure fact touches the strait: an in-scope entry cites memory.
            "rationale": "priced too low versus the base rate [f-bbbb0004]",
            "memory_path": {"scope_node": hormuz, "fact_ids": []},
            # A low temperature needs 80% of the claims to cite memory.
            "claims": [{"text": "seizures threaten the lanes", "type": "fact", "ids": ["f-bbbb0004"]}],
            "yes_means_for_node": "up",
        },
        seed="strait of hormuz",
        # At low the market must be about its scope entity.
        question="Will the strait of hormuz close?",
    )

    assert TEACHING_TARIFFS in pinned.memory.memory_block
    assert pinned.decision.kept_entries
    assert [(e.stake_usd, e.veto_reason) for e in pinned.decision.entries] == [
        (e.stake_usd, e.veto_reason) for e in plain.decision.entries
    ]


@pytest.mark.parametrize(
    ("memory_path", "veto"),
    [
        (None, VETO_OUT_OF_MEMORY_SCOPE),
        ({"scope_node": "bitcoin intraday"}, VETO_OUT_OF_MEMORY_SCOPE),
        ({"scope_node": "n-ffffffff"}, VETO_OUT_OF_MEMORY_SCOPE),
    ],
)
def test_an_entry_outside_the_memory_scope_is_vetoed(monkeypatch, memory_path, veto) -> None:
    """The audit's failure: an agent entered markets its memory never covered.
    An entry without a path, or citing an entity outside this wake's scope, is
    refused whatever its edge."""
    ids = node_ids()
    if memory_path and memory_path["scope_node"] in ids:
        memory_path = {"scope_node": ids[memory_path["scope_node"]]}
    row = {**entry("0x1", stake=500.0), **({"memory_path": memory_path} if memory_path else {})}
    state = _scoped_entry_wake(monkeypatch, row, seed="strait of hormuz")
    assert [e.veto_reason for e in state.decision.entries] == [veto]


def test_with_the_switch_off_memory_does_not_veto(monkeypatch) -> None:
    monkeypatch.setenv("ORCHESTRATOR_MEMORY_SCOPE_ENFORCE", "off")
    state = _scoped_entry_wake(monkeypatch, entry("0x1", stake=500.0), seed="strait of hormuz")
    assert state.decision.kept_entries


@pytest.mark.parametrize(
    ("target", "path", "rationale", "factor", "veto"),
    [
        # hop 1: the direct effect, full size.
        ("trade deals", ["f-bbbb0002"], "deals stall [ev-1]", 1.0, ""),
        # hop 2: sized at 75%, and only with evidence the link moved.
        ("shipping lanes", ["f-bbbb0002", "f-bbbb0003"], "lanes rerouted [ev-1]", 0.75, ""),
        ("shipping lanes", ["f-bbbb0002", "f-bbbb0003"], "lanes will reroute", 0.75, VETO_MEMORY_PATH_INVALID),
        # hop 3: half size.
        ("strait of hormuz", ["f-bbbb0002", "f-bbbb0003", "f-bbbb0004"], "strait closed [ev-1]", 0.5, ""),
        # A path that does not walk the chain is refused.
        ("shipping lanes", ["f-bbbb0003"], "lanes rerouted [ev-1]", 0.75, VETO_MEMORY_PATH_INVALID),
    ],
)
def test_second_and_third_order_effects_are_in_scope_at_reduced_size(
    monkeypatch, target, path, rationale, factor, veto
) -> None:
    """Memory says tariff headlines move trade deals, which move shipping lanes,
    which move the strait. A tariff event therefore puts all three in scope —
    each a hop further, and sized down for the inference it takes."""
    graph = _causal_graph()
    ids = node_ids(graph)
    plain = _enter_with(monkeypatch, [entry("0x1", stake=500.0)])
    row = {
        **entry("0x1", stake=500.0),
        "rationale": f"{rationale} [{path[-1]}]",
        "memory_path": {"scope_node": ids[target], "fact_ids": path},
        "claims": [{"text": rationale, "type": "inference", "ids": [path[-1]]}],
    }
    state = _scoped_entry_wake(
        monkeypatch, row, seed="tariff headlines", question=f"Will {target} change?", graph=graph
    )

    assert {n.name: n.hop for n in state.memory.memory_scope.nodes.values()} == {
        "tariff headlines": 0,
        "trade deals": 1,
        "shipping lanes": 2,
        "strait of hormuz": 3,
    }
    [committed] = state.decision.entries
    assert committed.veto_reason == veto
    if not veto:
        assert committed.stake_usd == round(plain.decision.entries[0].stake_usd * factor, 2)


def test_effects_run_forward_only(monkeypatch) -> None:
    """A cause→effect link is walked from cause to effect, never back: seeding
    the strait puts nothing upstream of it in scope."""
    graph = _causal_graph()
    state = _scoped_entry_wake(
        monkeypatch, entry("0x1", stake=500.0), seed="strait of hormuz", graph=graph
    )
    assert [n.name for n in state.memory.memory_scope.nodes.values()] == ["strait of hormuz"]


# ---------------------------------------------------------------------------
# The book-wide total-exposure ceiling (ScoringPolicy.max_total_exposure_fraction)
# ---------------------------------------------------------------------------


def _sized(committed, *, fraction=None, proposed=3_000.0, equity=10_000.0, pass_committed=True):
    """One high-edge entry sized with Kelly and the per-entry cap lifted, so the
    exposure ceiling is the only thing that can bind."""
    from types import SimpleNamespace

    from contracts.agent.scoring_policy import ScoringPolicy
    from orchestrator.loop.decision import clamp_stake
    from orchestrator.loop.state import MarketEntry

    extra = {} if fraction is None else {"max_total_exposure_fraction": fraction}
    policy = ScoringPolicy(kelly_fraction=1.0, max_stake_fraction=1.0, **extra)
    probe = MarketEntry(
        condition_id="0x1", side="YES", estimated_probability=0.9, market_probability=0.5,
        confidence=0.95, stake_usd=proposed, proposed_stake_usd=proposed,
    )
    clamp_stake(
        probe, SimpleNamespace(scoring_policy=policy),
        equity_usd=equity, available_usd=equity - committed,
        committed_usd=committed if pass_committed else None,
    )
    return probe


def test_the_default_total_exposure_ceiling_is_half_of_equity() -> None:
    from contracts.agent.scoring_policy import DEFAULT_MAX_TOTAL_EXPOSURE_FRACTION, ScoringPolicy

    assert DEFAULT_MAX_TOTAL_EXPOSURE_FRACTION == 0.5
    assert ScoringPolicy().max_total_exposure_fraction == 0.5
    # A stored agent that predates the field loads with the default.
    assert ScoringPolicy.from_dict({}).max_total_exposure_fraction == 0.5
    assert ScoringPolicy.from_dict({"max_total_exposure_fraction": 0.8}).max_total_exposure_fraction == 0.8
    assert ScoringPolicy().to_dict()["max_total_exposure_fraction"] == 0.5


def test_the_total_exposure_ceiling_is_validated() -> None:
    from contracts.agent.scoring_policy import ScoringPolicy

    assert ScoringPolicy(max_total_exposure_fraction=1.0).validate() is None
    for bad in (0.0, -0.1, 1.5):
        assert "max_total_exposure_fraction" in (ScoringPolicy(max_total_exposure_fraction=bad).validate() or "")


def test_a_stake_is_clamped_to_the_room_under_the_exposure_ceiling() -> None:
    sized = _sized(committed=4_000.0)  # ceiling 5,000, room 1,000
    assert sized.stake_usd == 1_000.0
    assert sized.stake_clamp_reason == "exposure_cap"
    assert sized.stake_clamped_from == 3_000.0


def test_no_room_under_the_exposure_ceiling_sizes_to_zero_with_its_own_reason() -> None:
    sized = _sized(committed=5_000.0)
    assert sized.stake_usd == 0.0
    assert sized.stake_clamp_reason == "exposure_cap"


def test_the_ceiling_only_applies_when_committed_capital_is_passed() -> None:
    sized = _sized(committed=4_000.0, pass_committed=False)
    assert sized.stake_clamp_reason != "exposure_cap"
    assert sized.stake_usd == 3_000.0


def test_a_full_ceiling_lets_free_cash_decide() -> None:
    sized = _sized(committed=4_000.0, fraction=1.0, proposed=9_000.0)
    assert sized.stake_clamp_reason == "capital"
    assert sized.stake_usd == 6_000.0


def test_entries_in_one_wake_share_the_exposure_room() -> None:
    from orchestrator.loop.decision import size_entries
    from orchestrator.loop.state import MarketEntry
    from types import SimpleNamespace

    from contracts.agent.scoring_policy import ScoringPolicy

    def _entry(cid):
        return MarketEntry(
            condition_id=cid, side="YES", estimated_probability=0.9, market_probability=0.5,
            confidence=0.95, stake_usd=3_000.0, proposed_stake_usd=3_000.0,
            venue_minimum_stake_usd=2.5,  # 5 shares at 0.50, from the market's own terms
        )

    first, second = _entry("0x1"), _entry("0x2")
    policy = ScoringPolicy(kelly_fraction=1.0, max_stake_fraction=1.0)
    size_entries([first, second], SimpleNamespace(scoring_policy=policy), bankroll=Bankroll(starting_capital_usd=10_000.0))
    assert first.stake_usd == 3_000.0 and not first.stake_clamp_reason
    assert second.stake_usd == 2_000.0 and second.stake_clamp_reason == "exposure_cap"


def test_veto_total_exposure_cap_reached(monkeypatch) -> None:
    from orchestrator.loop.vetoes import VETO_TOTAL_EXPOSURE

    config = make_config()
    config.scoring_policy.kelly_fraction = 1.0
    config.scoring_policy.max_stake_fraction = 1.0
    state = _enter_with(
        monkeypatch,
        [entry("0x1", stake=300.0)],
        config=config,
        bankroll=Bankroll(starting_capital_usd=10_000.0, committed_usd=6_000.0),
    )
    only = state.decision.entries[0]
    # Not "no sizeable edge": the room was the problem, and the model is told so.
    assert only.veto_reason == VETO_TOTAL_EXPOSURE
    assert state.final_action == "ignore_event"
