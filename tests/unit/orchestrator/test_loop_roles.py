"""Control-flow tests for the orchestrator wake loop."""
from __future__ import annotations

from tests.unit.orchestrator.conftest import *  # noqa: F403
from tests.unit.orchestrator.conftest import (
    _bulk_fetcher,
    _enter_with,
    _exit_wake,
    _settle_with,
)
from orchestrator.loop.state import WakeBudget

from orchestrator.loop.state import MemoryContext

from orchestrator.loop.state import BookContext

# ---------------------------------------------------------------------------
# Prompt cache breakpoints
# ---------------------------------------------------------------------------


def _cached_count(blocks: list[dict]) -> int:
    return sum(1 for block in blocks if block.get("cache"))


def test_every_stage_opens_with_one_shared_cached_prefix(monkeypatch) -> None:
    """Planner, Reasoning and Decision each plant two breakpoints: after the
    shared identity group, byte-identical across the three, and after their
    own doctrine. One cache key covers all three, so the planner's first call
    writes the prefix the later stages read."""
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    run_loop(monkeypatch, llm=llm, tools=tool_stub({}))

    shared: list[str] = []
    keys: set[str] = set()
    for step in ("load_context", "reasoning", "decision"):
        call = next(c for c in llm.calls if c["step"] == step)
        blocks = call["system_blocks"]
        assert _cached_count(blocks) == 2
        assert call["prompt_cache"] is True
        assert str(call["prompt_cache_key"] or "").startswith("orchestrator:")
        assert f":{step}:" not in str(call["prompt_cache_key"])
        keys.add(call["prompt_cache_key"])
        first = next(i for i, b in enumerate(blocks) if b.get("cache"))
        shared.append("\n".join(b["text"] for b in blocks[: first + 1]))
        assert blocks[0]["role"] == "agent_identity"
        last = max(i for i, b in enumerate(blocks) if b.get("cache"))
        prefix = "\n".join(b["text"] for b in blocks[: last + 1])
        assert "Live capital this wake" not in prefix
        assert "Standing orders" not in prefix
        # The schema rides in the cached stage group as text, last before the
        # breakpoint, so the provider honours it (see core.llm).
        assert blocks[last].get("output_contract") is True
    assert len(set(shared)) == 1
    assert len(keys) == 1


def test_planner_contract_and_cached_prefix_are_identical_on_every_step(monkeypatch) -> None:
    """Step 1 asks for the memory verdict and step 2 does not; with a schema
    per step, step 2 could never read what step 1 cached. The contract text is
    one schema for every step, and the replayed turns carry a breakpoint."""
    hormuz = node_ids()["strait of hormuz"]
    llm = ScriptedLLM(
        load_context=[
            seeded(
                {
                    "plan": "look",
                    "calls": [{"tool": "find_markets", "arguments": {"query": "hormuz"}, "scope_node": hormuz}],
                },
                "strait of hormuz",
            ),
            {
                "plan": "look wider",
                "calls": [{"tool": "find_markets", "arguments": {"query": "tanker seizure"}, "scope_node": hormuz}],
            },
            PLAN_NOTHING,
        ],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub(
            {"find_markets": [{"markets": [market("0x1")]}, {"markets": [market("0x2")]}, {"markets": [market("0x3")]}]}
        ),
        config=memory_config(),
        zep=FakeZep(),
        wake_role="research",
    )
    planner = [c for c in llm.calls if c["step"] == "load_context"]
    assert len(planner) >= 3
    prefixes = []
    for call in planner[:2]:
        last = max(i for i, b in enumerate(call["system_blocks"]) if b.get("cache"))
        prefixes.append([b["text"] for b in call["system_blocks"][: last + 1]])
    assert prefixes[0] == prefixes[1]
    contract = next(b for b in planner[0]["system_blocks"] if b.get("role") == "planner_contract")
    assert "seed_node_ids" in contract["text"]
    # The step-1 response_format still requires the seeds where the schema
    # travels as response_format; only the text contract is shared.
    assert "seed_node_ids" in planner[0]["response_format"]["json_schema"]["schema"]["required"]
    # Step 2 is the first to read the scope the seeds opened, so its tail
    # changed and its replayed turn is not marked; step 3's tail repeats, so
    # the history it replays carries a breakpoint the next step can read.
    assert [b.get("role") for b in planner[1]["system_blocks"]][-1] == "memory_scope"
    assert not any(m.get("cache") for m in planner[1]["messages"])
    replayed = planner[2]["messages"][:-1]
    assert replayed and replayed[-1].get("cache") is True
    assert not planner[2]["messages"][-1].get("cache")


def test_forced_decider_is_not_cached(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        budget=WakeBudget(max_llm_calls=4),
    )

    decision = next(c for c in llm.calls if c["step"] == "decision")
    assert _cached_count(decision["system_blocks"]) == 0
    assert decision["prompt_cache"] is False
    assert not decision["prompt_cache_key"]
    assert "wake budget is exhausted" in decision["system"]


def test_loop_records_stage_durations_in_its_audit(monkeypatch) -> None:
    from orchestrator.loop.record import build_loop_audit, build_run_payload

    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_NOTHING],
            reasoning=["r"],
            decision=[DECISION_SKIP],
        ),
        tools=tool_stub({}),
    )

    durations = state.passes[0].stage_durations_ms
    assert set(durations) == {"load_context", "reasoning", "decision"}
    assert all(value >= 0 for value in durations.values())
    audit = build_loop_audit(state)
    first_pass = audit["records"][0]
    assert first_pass["load_context"]["duration_ms"] is not None
    assert first_pass["reasoning_duration_ms"] is not None
    assert first_pass["decision_duration_ms"] is not None
    assert first_pass["load_context"]["started_at"]
    assert first_pass["load_context"]["completed_at"]

    payload = build_run_payload(state)
    assert payload.run.created_at != payload.run.completed_at
    assert payload.run.wake_duration_ms is not None
    assert payload.run.context_snapshot["stage_duration_total_ms"] is not None
    assert payload.run.context_snapshot["provider_lanes"] == state.trails.provider_lanes
    commit = payload.run.context_snapshot["stage_trace"][-1]
    assert commit["stage"] == "commit"
    assert commit["duration_ms"] is not None


def test_planner_and_reasoner_do_not_share_unused_doctrine() -> None:
    from orchestrator.loop.context import _planner_blocks
    from orchestrator.loop.reasoning import _blocks as reasoner_blocks
    from orchestrator.loop.state import WakeState

    state = WakeState(config=make_config(), wake_role="unified", static_tool_catalog="find_markets", memory=MemoryContext(memory_tool_catalog="search_graph_memories"), book=BookContext(bankroll=Bankroll(starting_capital_usd=10_000)))
    planner_blocks = _planner_blocks(state)
    planner = "\n".join(block["text"] for block in planner_blocks)
    reasoner = "\n".join(block["text"] for block in reasoner_blocks(state))
    assert "context-gathering step" in planner
    assert "context-gathering step" not in reasoner
    assert "reasoning step" in reasoner
    assert "reasoning step" not in planner
    last_cache = next(i for i, block in enumerate(planner_blocks) if block.get("cache"))
    prefix = "\n".join(block["text"] for block in planner_blocks[: last_cache + 1])
    from orchestrator.loop.context import _planner_user_turn

    user = _planner_user_turn(state)
    assert "search_graph_memories" not in prefix
    assert "search_graph_memories" in user
    assert not any(block.get("role") == "memory_catalog" for block in planner_blocks)


def test_no_role_is_instructed_to_use_a_field_its_schema_deletes() -> None:
    """Every role's prompt must only teach acts its own schema can express.

    ``_decision_schema`` deletes ``entries`` for book and
    ``exits``/``adjustments`` for research. A prompt that still teaches the
    deleted half is not merely verbose — it asks for output the schema
    rejects, and the book worker's forced tail used to say "commit now to
    enter or skip" when its ``act`` enum was ["skip"] alone.
    """
    from orchestrator.loop.prompts import _decision_schema, decider_system

    # (needle, the schema field it belongs to) — each is a phrase that only
    # makes sense to a worker holding that field.
    entry_only = (
        'in "max_entry_price"',
        "<pre_entry_checks>",
        "min_order_size",
        "Entries are funded in the order you list them",
        "These drop an entry",
    )
    exit_only = (
        "exit_position_not_held",
        "exit_id_mismatch",
        "These drop a close",
    )

    for role in ("unified", "book", "research"):
        for force_commit in (False, True):
            schema = _decision_schema(force_commit=force_commit, wake_role=role)
            fields = set(schema["properties"])
            acts = set(schema["properties"]["act"]["enum"])
            prompt = decider_system(force_commit=force_commit, wake_role=role)
            where = f"role={role} force_commit={force_commit}"

            if "entries" not in fields:
                for needle in entry_only:
                    assert needle not in prompt, (
                        f"{where}: prompt teaches {needle!r} but _decision_schema "
                        f"deletes 'entries' for this role"
                    )
            if "exits" not in fields:
                for needle in exit_only:
                    assert needle not in prompt, (
                        f"{where}: prompt teaches {needle!r} but _decision_schema "
                        f"deletes 'exits' for this role"
                    )
            if "enter" not in acts:
                assert 'commit now to "enter"' not in prompt, (
                    f"{where}: prompt says to commit to 'enter' but act enum is "
                    f"{sorted(acts)}"
                )
                assert "enter it and set confidence" not in prompt, (
                    f"{where}: prompt says to enter but act enum is {sorted(acts)}"
                )

            # Every key the schema keeps must still be named in the prompt: on
            # the Anthropic path core.llm drops response_format, so this string
            # is the only contract the model gets.
            for field in fields - {"act"}:
                assert f'"{field}"' in prompt, (
                    f"{where}: schema keeps {field!r} but the prompt never names "
                    f"it, so the model cannot learn it may emit it"
                )

    # Reasoning must be scoped the same way, or the pair disagrees: Reasoning
    # writes the only prose Decision commits from, so doctrine it holds that
    # Decision does not is doctrine that can only produce discarded argument.
    from orchestrator.loop.prompts import judgement_doctrine_block, reasoner_system

    for role in ("unified", "book", "research"):
        schema = _decision_schema(force_commit=False, wake_role=role)
        fields = set(schema["properties"])
        reasoning = reasoner_system(role) + judgement_doctrine_block(role)
        if role != "research":
            from orchestrator.loop.prompts import holdings_doctrine_block

            reasoning += holdings_doctrine_block(role)
        if "entries" not in fields:
            for needle in entry_only:
                assert needle not in reasoning, (
                    f"role={role}: Reasoning is shown {needle!r} but Decision's "
                    f"schema for this role has no 'entries' to commit it through"
                )
        if "exits" not in fields:
            for needle in exit_only:
                assert needle not in reasoning, (
                    f"role={role}: Reasoning is shown {needle!r} but Decision's "
                    f"schema for this role has no 'exits' to commit it through"
                )


def test_each_stage_asks_the_bound_model_for_its_own_reasoning_effort(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["thinking"],
        decision=["not json at all", DECISION_SKIP],
    )
    run_loop(monkeypatch, llm=llm, tools=tool_stub({}), config=make_config(model="gpt-6-sol"))
    efforts = {(c["step"], c["reasoning_effort"]) for c in llm.calls}
    # The decision repair keeps the decision's effort.
    assert efforts == {("load_context", "medium"), ("reasoning", "high"), ("decision", "high")}


def test_decision_repair_reuses_the_same_cache_key(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["thinking"],
        decision=["not json at all", DECISION_SKIP],
    )
    run_loop(monkeypatch, llm=llm, tools=tool_stub({}))
    decision_calls = [c for c in llm.calls if c["step"] == "decision"]
    assert len(decision_calls) == 2
    assert decision_calls[0]["prompt_cache_key"]
    assert decision_calls[0]["prompt_cache_key"] == decision_calls[1]["prompt_cache_key"]


def test_cache_key_rotates_when_the_mandate_changes(monkeypatch) -> None:
    llm_a = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    run_loop(
        monkeypatch,
        llm=llm_a,
        tools=tool_stub({}),
        config=make_config(agent_id="ag-cache", user_prompt="mandate alpha"),
    )
    llm_b = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    run_loop(
        monkeypatch,
        llm=llm_b,
        tools=tool_stub({}),
        config=make_config(agent_id="ag-cache", user_prompt="mandate beta"),
    )
    key_a = next(c["prompt_cache_key"] for c in llm_a.calls if c["step"] == "load_context")
    key_b = next(c["prompt_cache_key"] for c in llm_b.calls if c["step"] == "load_context")
    assert key_a != key_b
    assert key_a.startswith("orchestrator:")
    assert key_b.startswith("orchestrator:")


def test_cache_key_is_shared_by_agents_with_identical_static_prefix() -> None:
    from orchestrator.loop.context import _planner_blocks
    from orchestrator.loop.llm import _orchestrator_cache_key
    from orchestrator.loop.state import WakeState

    first = WakeState(
        config=make_config(agent_id="agent-one"),
        wake_role="research",
        static_tool_catalog="find_markets",
    )
    second = WakeState(
        config=make_config(agent_id="agent-two"),
        wake_role="research",
        static_tool_catalog="find_markets",
    )

    first_key = _orchestrator_cache_key(
        first,
        provider="deepseek",
        model="FW-DeepSeek-V4-Pro",
        system_blocks=_planner_blocks(first),
    )
    second_key = _orchestrator_cache_key(
        second,
        provider="deepseek",
        model="FW-DeepSeek-V4-Pro",
        system_blocks=_planner_blocks(second),
    )
    assert first_key
    assert first_key == second_key


# ---------------------------------------------------------------------------
# Reserved book reanalysis slot — wake_role (see docs/ORCHESTRATOR.md)
#
# "unified" (the default, unset by every test above) reproduces today's
# single-worker behavior exactly — that is what the whole rest of this file
# already exercises. These tests cover only what changes for "research" and
# "book".
# ---------------------------------------------------------------------------


def test_research_role_decision_schema_omits_exits_and_adjustments(monkeypatch) -> None:
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["r"],
        decision=[decision_enter(entry("0x1"))],
    )
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        budget=WakeBudget(max_llm_calls=5),
        wake_role="research",
    )
    decision_calls = [c for c in llm.calls if c["step"] == "decision"]
    assert len(decision_calls) == 1
    schema = decision_calls[0]["response_format"]["json_schema"]["schema"]
    assert "entries" in schema["properties"]
    assert "exits" not in schema["properties"]
    assert "adjustments" not in schema["properties"]
    # The wake budget forces the commit on this decision.
    assert set(schema["properties"]["act"]["enum"]) == {"enter", "skip"}


def test_book_role_decision_schema_omits_entries_and_restricts_act(monkeypatch) -> None:
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36))
    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        budget=WakeBudget(max_llm_calls=3),
        open_positions=[held_position(condition_id="0x9")],
        wake_role="book",
    )
    decision_calls = [c for c in llm.calls if c["step"] == "decision"]
    assert len(decision_calls) == 1
    schema = decision_calls[0]["response_format"]["json_schema"]["schema"]
    assert "entries" not in schema["properties"]
    assert "exits" in schema["properties"]
    assert "adjustments" in schema["properties"]
    # No "enter" — a reserved book worker never opens positions. The wake
    # budget makes this the forced decision, so "gather" is gone too.
    assert schema["properties"]["act"]["enum"] == ["skip"]


def test_research_role_sneaked_exit_is_vetoed_not_closed(monkeypatch) -> None:
    """A research worker's schema has no "exits" field, but the parser does
    not consult the schema — so a model that ignores its own instructions
    and emits one anyway must still be caught. The veto layer is the real
    backstop (see VETO_ENTRY_WRONG_ROLE's docstring in vetoes.py)."""
    state = _exit_wake(
        monkeypatch,
        {"act": "skip", "exits": [exit_item()]},
        wake_role="research",
    )
    assert state.decision.exits[0].veto_reason == VETO_EXIT_WRONG_ROLE
    assert state.decision.kept_exits == []


def test_research_role_sneaked_adjustment_is_vetoed_not_applied(monkeypatch) -> None:
    state = _exit_wake(
        monkeypatch,
        {"act": "skip", "adjustments": [adjustment_item()]},
        wake_role="research",
    )
    assert state.decision.adjustments[0].veto_reason == VETO_ADJUST_WRONG_ROLE
    assert state.decision.kept_adjustments == []


def test_book_role_sneaked_entry_is_vetoed_not_opened(monkeypatch) -> None:
    state = _exit_wake(
        monkeypatch,
        {
            "working_state": {"thesis": "t"},
            "act": "enter",
            "entries": [entry("0x1")],
        },
        wake_role="book",
    )
    assert state.decision.entries[0].veto_reason == VETO_ENTRY_WRONG_ROLE
    assert state.decision.kept_entries == []


def test_book_role_can_still_close_alongside_a_sneaked_entry(monkeypatch) -> None:
    """Vetoing the sneaked entry must not swallow a legitimate exit proposed
    on the same pass — the two lists are independent."""
    state = _exit_wake(
        monkeypatch,
        {
            "working_state": {"thesis": "t"},
            "act": "enter",
            "entries": [entry("0x1")],
            "exits": [exit_item()],
        },
        wake_role="book",
    )
    assert state.decision.entries[0].veto_reason == VETO_ENTRY_WRONG_ROLE
    assert state.decision.exits[0].veto_reason == ""
    assert len(state.decision.kept_exits) == 1


def test_research_role_wake_does_not_check_a_resolved_position(monkeypatch) -> None:
    """A paired book wake on the same event checks the book — a research
    wake never does, so one resolution is never handed over twice."""
    state = _settle_with(
        monkeypatch,
        positions=[held_position(condition_id="0x9")],
        mark=0.99,
        closed=True,
        wake_role="research",
    )
    assert state.book.signals is None
    assert len(state.book.positions) == 1


def test_book_role_wake_flags_a_resolved_position(monkeypatch) -> None:
    state = _settle_with(
        monkeypatch,
        positions=[held_position(condition_id="0x9")],
        mark=0.99,
        closed=True,
        wake_role="book",
    )
    assert len(state.book.signals.resolved) == 1
    assert state.book.positions == []


def test_unified_role_wake_still_flags_a_resolved_position(monkeypatch) -> None:
    """Default/unset role — every caller outside the sandbox's dual-queue
    split (local dev, evals, in-process dispatch) keeps doing both jobs in
    one wake, exactly as before this feature existed."""
    state = _settle_with(
        monkeypatch,
        positions=[held_position(condition_id="0x9")],
        mark=0.99,
        closed=True,
    )
    assert len(state.book.signals.resolved) == 1


def test_research_role_reasoning_omits_holdings_doctrine(monkeypatch) -> None:
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36))
    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
        wake_role="research",
    )
    assert "<holdings>" not in llm.systems("reasoning")[0]


def test_book_role_reasoning_includes_holdings_doctrine(monkeypatch) -> None:
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36))
    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
        wake_role="book",
    )
    assert "<holdings>" in llm.systems("reasoning")[0]


def test_research_role_decision_book_is_compact(monkeypatch) -> None:
    """A research worker only needs to know a market is already held (to
    avoid VETO_OPEN_POSITION) — not the full P&L walk, which is the paired
    book worker's job."""
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36))
    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
        wake_role="research",
    )
    decision_user = [c for c in llm.calls if c["step"] == "decision"][0]["user"]
    planner_user = [c for c in llm.calls if c["step"] == "load_context"][0]["user"]
    assert "target/stop:" not in decision_user
    assert "Review every one of them" not in decision_user
    assert "Review every one of them" not in planner_user
    assert "Already held — do not propose" in decision_user
    assert "a market you found this" not in llm.systems("decision")[0]
    assert "a market you found this" not in llm.systems("reasoning")[0]


def test_book_role_decision_book_is_full(monkeypatch) -> None:
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36))
    llm = ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
        wake_role="book",
    )
    decision_user = [c for c in llm.calls if c["step"] == "decision"][0]["user"]
    assert "target/stop:" in decision_user
    assert "Review every one of them" in decision_user
    # Book cannot hunt a replacement this wake — the unified wording would
    # tell it to close for a market it is not allowed to find.
    assert "a market you found this" not in llm.systems("decision")[0]
    assert "a market you found this" not in llm.systems("reasoning")[0]
    assert "You cannot open a replacement on this" in llm.systems("decision")[0]


def test_book_role_keeps_find_markets_in_allowed_tools(monkeypatch) -> None:
    """Book may look up markets for comparison; it still cannot open them."""
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36))
    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP]),
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
        wake_role="book",
    )
    assert "find_markets" in state.allowed_tools
    assert "- find_markets:" in state.tool_catalog


def test_research_role_keeps_find_markets_in_allowed_tools(monkeypatch) -> None:
    state = _enter_with(monkeypatch, [entry("0x1")], wake_role="research")
    assert "find_markets" in state.allowed_tools


def test_every_role_planner_doctrine_includes_find_markets() -> None:
    """Book uses the same discovery tools as research after bootstrap.

    Opening remains vetoed on Decision; find_markets is comparison context.
    """
    from orchestrator.loop.prompts import planner_system

    for role in ("unified", "research", "book"):
        doctrine = planner_system(role)
        assert "find_markets" in doctrine
        assert "Go broad before going deep" in doctrine
        assert "websearch retrieves source excerpts" in doctrine


def test_book_gather_with_exit_flushes_then_continues(monkeypatch) -> None:
    """A book Decision with a kept exit flushes before wake end; gather proceeds."""
    from orchestrator.loop.record import build_run_payload
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(
        book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36)
    )
    flushes: list[dict] = []

    async def capture(body):
        flushes.append(body)
        return True

    gather_close = {
        "working_state": {"thesis": "forming", "open_questions": ["how liquid?"]},
        "act": "gather",
        "gap": "compare the held Hormuz market to peers",
        "summary": "close then look",
        "exits": [exit_item()],
    }
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["r", "r2"],
        decision=[gather_close, DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
        wake_role="book",
        early_flush=capture,
    )
    assert len(flushes) == 1
    flushed_ids = {
        op.get("position_id") for op in flushes[0]["execution_intent"]["operations"]
    }
    assert "sim-1" in flushed_ids
    assert state.is_early_flushed("sim-1", "0x9")
    assert llm.count("decision") == 2
    assert state.decision.act == ACT_SKIP
    payload = build_run_payload(state)
    final_ids = {
        op.get("position_id")
        for op in (payload.execution_intent or {}).get("operations") or []
    }
    assert "sim-1" not in final_ids


def test_book_early_flush_does_not_repeat_the_same_position(monkeypatch) -> None:
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(
        book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36)
    )
    flushes: list[dict] = []

    async def capture(body):
        flushes.append(body)
        return True

    gather_close = {
        "working_state": {"thesis": "forming"},
        "act": "gather",
        "gap": "still looking",
        "summary": "closed already",
        "exits": [exit_item()],
    }
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=["r", "r2", "r3"],
        decision=[gather_close, gather_close, DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
        wake_role="book",
        early_flush=capture,
    )
    assert len(flushes) == 1
    assert state.is_early_flushed("sim-1")


def test_research_role_never_early_flushes(monkeypatch) -> None:
    flushes: list[dict] = []

    async def capture(body):
        flushes.append(body)
        return True

    state = _enter_with(
        monkeypatch,
        [entry("0x1")],
        wake_role="research",
        early_flush=capture,
    )
    assert flushes == []
    assert not state.timing.early_flushed_position_ids


# ---------------------------------------------------------------------------
# Conviction: the revisable "why", and the exit_plan it must not clobber
# ---------------------------------------------------------------------------


def _adjust_wake(monkeypatch, adjustment: dict, *, mark=0.36):
    """One book wake whose Decision carries exactly this adjustment."""
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(
        book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=mark)
    )
    decision = {
        "working_state": {"thesis": "reviewed"},
        "act": "skip",
        "summary": "revised",
        "skip_reason": "held, revised",
        "adjustments": [adjustment],
    }
    return run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_NOTHING], reasoning=["r"], decision=[decision]
        ),
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9", take_profit=0.45)],
        wake_role="book",
    )


def test_a_conviction_only_adjustment_does_not_wipe_the_exit_plan(monkeypatch) -> None:
    """Omitting exit_conditions means "leave the levels alone", not "clear them".

    The write path used to assign ``position.exit_plan = item.exit_conditions``
    unconditionally while the schema never required the field, so revising a
    thesis silently deleted the position's take-profit.
    """
    from orchestrator.loop.record import build_run_payload

    state = _adjust_wake(
        monkeypatch,
        {
            "position_id": "sim-1",
            "condition_id": "0x9",
            "thesis": "Still right, but it is now a November story.",
            "confidence": 0.55,
        },
    )
    kept = state.decision.kept_adjustments
    assert len(kept) == 1
    assert kept[0].exit_conditions is None

    intent = build_run_payload(state).execution_intent
    op = next(op for op in intent["operations"] if op["kind"] == "adjust")
    assert op["exit_conditions"] is None
    assert op["thesis"] == "Still right, but it is now a November story."
    assert op["confidence"] == 0.55
    assert intent["context"]["run_id"] == state.run_id


def test_an_empty_exit_conditions_list_clears_the_stop_but_not_the_target(monkeypatch) -> None:
    """Dropping the stop stays expressible; the take-profit is fixed at entry."""
    from orchestrator.loop.record import build_run_payload

    state = _adjust_wake(
        monkeypatch,
        {"position_id": "sim-1", "condition_id": "0x9", "exit_conditions": []},
    )
    target = [{"type": "take_profit", "threshold": 0.45, "description": "tp"}]
    assert state.decision.kept_adjustments[0].exit_conditions == target

    op = next(
        op
        for op in build_run_payload(state).execution_intent["operations"]
        if op["kind"] == "adjust"
    )
    assert op["exit_conditions"] == target


@pytest.mark.parametrize(
    "levels",
    [
        [{"type": "take_profit", "threshold": 0.7}],
        [{"type": "stop_loss", "threshold": "low"}],
    ],
)
def test_a_revision_with_no_usable_stop_leaves_the_levels_alone(monkeypatch, levels) -> None:
    """Regression: a take-profit-only revision silently removed the stop-loss."""
    state = _adjust_wake(
        monkeypatch,
        {"position_id": "sim-1", "condition_id": "0x9", "exit_conditions": levels},
    )
    assert state.decision.kept_adjustments[0].exit_conditions is None


# ---------------------------------------------------------------------------
# Book triage: the first Reasoning pass decides where the gathering round goes
# ---------------------------------------------------------------------------


def _triage_reasoning(*rows: dict) -> dict:
    return {
        "narrative": "sorted the book",
        "route": "decide",
        "book_triage": list(rows),
    }


def _gather_request(state):
    """The request Load Context consumed, wherever the round record put it."""
    return next(
        (dict(p.context_request) for p in state.passes if p.context_request), {}
    )


def _triage_wake(monkeypatch, reasoning: dict, *, positions=None):
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(
        book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36)
    )
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING],
        reasoning=[reasoning, "second pass"],
        decision=[DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({}),
        open_positions=positions
        or [
            held_position(position_id="sim-1", condition_id="0x9"),
            held_position(position_id="sim-2", condition_id="0x8"),
            held_position(position_id="sim-3", condition_id="0x7"),
        ],
        wake_role="book",
    )
    return state, llm


def test_book_triage_gathers_only_for_the_positions_it_marked_investigate(
    monkeypatch,
) -> None:
    """The point of sorting: one gather round, spent where it changes an answer."""
    state, _ = _triage_wake(
        monkeypatch,
        _triage_reasoning(
            {"position_id": "sim-1", "condition_id": "0x9", "attention": "act_now",
             "why": "stop breached"},
            {"position_id": "sim-2", "condition_id": "0x8", "attention": "investigate",
             "why": "resolution wording may not cover this",
             "needs": ["resolution wording", "current liquidity"]},
            {"position_id": "sim-3", "condition_id": "0x7", "attention": "hold",
             "why": "untouched, thesis intact"},
        ),
    )

    request = _gather_request(state)
    assert request, "an investigate row must produce a gather request"
    assert request["origin"] == "book_triage"
    assert request["focus_market_ids"] == ["0x8"]
    # A held position the agent already judged fine must not cost a tool call.
    assert request["exclude_market_ids"] == ["0x7"]
    # The per-position ask is what a single flat description could never carry.
    targets = {t["value"]: t["why"] for t in request["targets"]}
    assert targets == {"0x8": "resolution wording, current liquidity"}


def test_book_triage_pins_act_now_and_investigate_onto_the_decision_board(
    monkeypatch,
) -> None:
    """Decision only ever sees what Reasoning forwards."""
    state, _ = _triage_wake(
        monkeypatch,
        _triage_reasoning(
            {"position_id": "sim-1", "condition_id": "0x9", "attention": "act_now"},
            {"position_id": "sim-3", "condition_id": "0x7", "attention": "hold"},
        ),
    )
    assert state.markets.focus_market_ids == ["0x9"]
    assert state.passes[0].book_triage[0]["attention"] == "act_now"


def test_a_book_triage_of_all_holds_never_spends_a_gather_round(monkeypatch) -> None:
    state, llm = _triage_wake(
        monkeypatch,
        _triage_reasoning(
            {"position_id": "sim-1", "condition_id": "0x9", "attention": "hold"},
            {"position_id": "sim-2", "condition_id": "0x8", "attention": "hold"},
        ),
    )
    assert state.reasoning_requests == 0
    assert llm.count("load_context") == 0


def test_an_explicit_context_request_wins_over_the_triage(monkeypatch) -> None:
    """The reasoner's own words are the more specific statement."""
    state, _ = _triage_wake(
        monkeypatch,
        {
            "narrative": "sorted, but I want something else",
            "route": "request_context",
            "book_triage": [
                {"position_id": "sim-2", "condition_id": "0x8",
                 "attention": "investigate", "needs": ["liquidity"]}
            ],
            "context_request": {
                "purpose": "resolve_fact",
                "description": "the specific thing I actually want",
                "focus_market_ids": ["0x9"],
            },
        },
    )
    request = _gather_request(state)
    assert request["description"] == "the specific thing I actually want"
    assert request["origin"] != "book_triage"


def test_an_unrecognised_attention_reads_as_hold_not_act_now(monkeypatch) -> None:
    """Never infer "close this" from a word we failed to parse."""
    from orchestrator.loop.state import BookTriageRow

    row = BookTriageRow.parse(
        {"position_id": "sim-1", "condition_id": "0x9", "attention": "URGENT!!"}
    )
    assert row is not None
    assert row.attention == "hold"


def test_a_triage_row_naming_no_position_is_dropped() -> None:
    from orchestrator.loop.state import BookTriageRow

    assert BookTriageRow.parse({"attention": "act_now", "why": "something"}) is None


# ---------------------------------------------------------------------------
# A wake that never reached Reasoning has to say so
# ---------------------------------------------------------------------------


def _stages(state) -> list[str]:
    from orchestrator.loop.record import build_run_payload

    return [
        row["stage"]
        for row in build_run_payload(state).run.context_snapshot["stage_trace"]
    ]


def test_an_empty_book_wake_says_why_instead_of_opening_on_commit(monkeypatch) -> None:
    """The reported bug: a book wake with nothing open rendered as bare "commit".

    ``_empty_book_skip`` returns before the first ``PassRecord`` exists, so the
    trace had no row but the terminal one — and a wake that never looked read
    exactly like one that reviewed the whole book and held.
    """
    from orchestrator.loop.record import build_run_payload

    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP]
        ),
        tools=tool_stub({}),
        open_positions=[],
        wake_role="book",
    )
    assert state.llm_calls == 0
    assert _stages(state) == ["book_review", "commit"]

    row = build_run_payload(state).run.context_snapshot["stage_trace"][0]
    assert row["status"] == "skipped"
    assert row["results"]["reason_code"] == "book_review_nothing_open"
    assert row["results"]["reached_reasoning"] is False


def test_a_rejected_wake_names_the_rejection_in_its_trace(monkeypatch) -> None:
    from orchestrator.loop.record import build_run_payload

    config = make_config()
    config.status = "Testing"
    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP]
        ),
        tools=tool_stub({}),
        config=config,
        open_positions=[],
        wake_role="book",
    )
    assert _stages(state) == ["validate", "commit"]

    row = build_run_payload(state).run.context_snapshot["stage_trace"][0]
    assert row["status"] == "error"
    assert "not Active" in row["error"]


def test_a_book_wake_that_did_reason_keeps_its_ordinary_trace(monkeypatch) -> None:
    """The guard must not add a row to a wake that actually ran."""
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(
        book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=0.36)
    )
    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(
            load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP]
        ),
        tools=tool_stub({}),
        open_positions=[held_position(condition_id="0x9")],
        wake_role="book",
    )
    assert _stages(state) == ["load_context", "reasoning", "decision", "commit"]


def test_book_wake_flushes_a_paper_resolution_exactly_once(monkeypatch) -> None:
    """A resolution reaches the CP on the early flush — and is not sent a second
    time in the wake-end run report."""
    from orchestrator.loop.record import build_run_payload

    flushed: list[dict] = []
    state = _settle_with(
        monkeypatch,
        positions=[held_position(condition_id="0x9")],
        mark=0.99,
        closed=True,
        wake_role="book",
        early_flush=lambda body: flushed.append(body) or True,
    )
    assert [
        (op["condition_id"], op["reason"])
        for body in flushed
        for op in body["execution_intent"]["operations"]
    ] == [("0x9", "market_closed")]
    payload = build_run_payload(state)
    assert payload.execution_intent is None


def test_live_book_wake_sends_resolution_and_stop_as_priced_exit_ops(monkeypatch) -> None:
    """Live signals leave on the execution intent: a resolved market and a stop hit
    become exits carrying the YES price they were found at."""
    from orchestrator.runtime import book_signals
    from orchestrator.trading.intent_builder import build_execution_intent

    stopped = held_position(position_id="sim-2", condition_id="0x2")
    stopped["exit_plan"] = [{"type": "stop_loss", "threshold": 0.25}]
    rows = {"0x9": market("0x9", price=1.0, closed=True), "0x2": market("0x2", price=0.20)}
    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(per_cid=rows.get))
    flushed: list[dict] = []
    state = run_loop(
        monkeypatch,
        llm=ScriptedLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP]),
        tools=tool_stub({}),
        config=make_config(trading_mode="live"),
        open_positions=[held_position(condition_id="0x9"), stopped],
        wake_role="book",
        early_flush=lambda body: flushed.append(body) or True,
    )
    intent = build_execution_intent(state)
    exits = {
        op["condition_id"]: (op["reason"], op["exit_price"])
        for op in intent["operations"]
        if op["kind"] == "exit"
    }
    assert exits == {"0x9": ("market_closed", 1.0), "0x2": ("stop_loss", 0.20)}
    assert flushed == []


def test_an_agent_exit_of_a_stopped_position_duplicated_its_exit_operation() -> None:
    """A live stop and the agent's own exit on one position built two exit
    operations with the same id, and ``OrderIntentV1.validate`` refused the
    whole intent. The stop now wins and the agent's exit is dropped."""
    from orchestrator.loop.state import Decision, PositionExit, WakeState
    from orchestrator.runtime.book_signals import BookSignals, ExitSignal
    from orchestrator.trading.intent_builder import build_execution_intent

    state = WakeState(config=make_config(trading_mode="live"), run_id="run-1", decision=Decision(
            exits=[
                PositionExit(
                    position_id="sim-2",
                    condition_id="0x2",
                    reason="thesis_invalidated",
                    exit_price=0.20,
                )
            ]
        ), book=BookContext(positions=[held_position(position_id="sim-2", condition_id="0x2")], signals=BookSignals(
            stopped=[ExitSignal("sim-2", "0x2", "stop_loss", 0.20)]
        )))

    intent = build_execution_intent(state)

    exits = [op for op in intent["operations"] if op["kind"] == "exit"]
    assert [(op["position_id"], op["reason"]) for op in exits] == [("sim-2", "stop_loss")]



def test_history_breakpoint_only_when_the_system_tail_repeats(monkeypatch) -> None:
    """Live, a breakpoint on Reasoning's replayed round-1 turn sat behind a new
    evidence window: ~75% of each round-2 prompt written, none read. The mark
    goes on only when the blocks after the system breakpoints repeat, as the
    planner's per-wake probe does."""
    import asyncio as _asyncio

    from orchestrator.loop import llm as loop_llm_mod
    from orchestrator.loop.state import WakeState

    sent: list[list[dict]] = []

    def fake_reply(_settings, **kwargs):
        sent.append([dict(m) for m in kwargs["messages"]])
        return "ok"

    monkeypatch.setattr(loop_llm_mod, "generate_reply", fake_reply)
    state = WakeState(
        settings=SimpleNamespace(llm_provider="openai", model="gpt-6-sol"),
        config=make_config(),
        wake_role="research",
    )
    head = [{"text": "identity", "cache": True}, {"text": "doctrine", "cache": True}]

    def call(tail: str, label: str) -> list[dict]:
        _asyncio.run(
            loop_llm_mod.complete(
                state,
                system_blocks=[*head, {"text": tail, "cache": False}],
                messages=[{"role": "user", "content": f"turn for {tail}"}],
                max_tokens=100,
                label=label,
            )
        )
        return sent[-1]

    call("probe for this wake", "load_context")
    planner_step_2 = call("probe for this wake", "load_context")
    assert planner_step_2[-2].get("cache") is True

    call("evidence window, round 1", "reasoning")
    round_2 = call("evidence window, round 2", "reasoning")
    assert len(round_2) > 1, "the lane still replays its earlier turn"
    assert not any(m.get("cache") for m in round_2)


def test_pinned_memory_rides_in_the_shared_cached_prefix_of_every_stage(monkeypatch) -> None:
    """Every stage carries the memory as the last block of its shared cached
    group. Leading the evidence window, after the breakpoint, it was never
    read back from cache. The per-wake probe and live capital stay after every
    breakpoint, and the window no longer repeats the memory."""
    llm = ScriptedLLM(
        load_context=[seeded(PLAN_NOTHING, "strait of hormuz")],
        reasoning=["r"],
        decision=[DECISION_SKIP],
    )
    state = run_loop(
        monkeypatch, llm=llm, tools=tool_stub({}), config=memory_config(), zep=FakeZep()
    )
    block = state.memory.memory_block
    assert block

    for step in ("load_context", "reasoning", "decision"):
        call = next(c for c in llm.calls if c["step"] == step)
        blocks = call["system_blocks"]
        cached = [i for i, b in enumerate(blocks) if b.get("cache")]
        assert blocks[cached[0]]["text"] == block, step
        assert blocks[cached[0]]["role"] == "operator_memory", step
        tail = blocks[cached[-1] + 1:]
        # The agent's memory temperature leads the per-wake tail, then the probe.
        assert tail[0]["role"] == "memory_temperature", step
        assert tail[1]["role"] == "memory_probe", step
        if step != "load_context":
            # Once the planner named its seeds, every later stage reads the scope.
            assert tail[2]["role"] == "memory_scope", step
        prefix = "\n".join(b["text"] for b in blocks[: cached[-1] + 1])
        assert "Live capital this wake" not in prefix, step
        assert "Memory related to this event" not in prefix, step
        window = next((b for b in blocks if b.get("role") == "evidence_window"), None)
        if window is not None:
            assert block not in window["text"], step
