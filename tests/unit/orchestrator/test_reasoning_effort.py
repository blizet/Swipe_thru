"""An agent's own reasoning effort, and the memory searches Reasoning may ask for.

The effort level reaches Reasoning and Decision with a thinking budget on top of
each stage's answer budget; ``default`` leaves today's tuned efforts and caps
alone. Reasoning's ``memory_questions`` run as ``search_memory_graph`` calls
before Decision reads the evidence.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from contracts.agent import model_profiles
from orchestrator.loop.state import ReasoningResult
from tests.unit.orchestrator.conftest import *  # noqa: F403

from orchestrator.loop.state import MemoryContext

# Budgets for the tests only: the shipped table is filled from measurements.
_GPT_BUDGETS = (("low", 4000), ("medium", 8000), ("high", 16000))


@pytest.fixture
def gpt_offers_levels(monkeypatch):
    """gpt-6-sol offers low/medium/high; the other models offer none."""
    binding = replace(model_profiles.AGENT_MODELS["gpt-6-sol"], think_budgets=_GPT_BUDGETS)
    monkeypatch.setitem(model_profiles.AGENT_MODELS, "gpt-6-sol", binding)
    return binding


# ---------------------------------------------------------------------------
# The level and what it resolves to
# ---------------------------------------------------------------------------


def test_only_a_known_level_survives_normalization() -> None:
    from contracts.agent.config import normalize_reasoning_effort

    for level in ("low", "Medium", " HIGH ", "default"):
        assert normalize_reasoning_effort(level) == level.strip().lower()
    for other in (None, "", "max", "minimal", "none", 3, ["high"]):
        assert normalize_reasoning_effort(other) == "default"


def test_a_level_the_model_does_not_offer_runs_as_default(gpt_offers_levels) -> None:
    eff = model_profiles.effective_reasoning_effort
    assert eff("gpt-6-sol", "high") == "high"
    assert eff("GPT-6-SOL", "low") == "low"
    assert eff("grok-4.7", "high") == "default"
    assert eff("DeepSeek-V4.1-Flash", "medium") == "default"
    assert eff("not-a-model", "high") == "default"
    assert eff("gpt-6-sol", None) == "default"


def test_the_shipped_levels_are_the_measured_ones() -> None:
    """2026-11-22 replay: only gpt-6-sol fits the deadline above its default."""
    offered = {m: model_profiles.model_binding_for_model(m).offered_efforts for m in model_profiles.AGENT_MODEL_IDS}
    assert offered == {"grok-4.7": (), "gpt-6-sol": ("low", "medium", "high"), "DeepSeek-V4.1-Flash": ()}
    gpt = model_profiles.model_binding_for_model("gpt-6-sol")
    assert [gpt.think_budget(level) for level in ("low", "medium", "high")] == [2000, 2000, 8000]
    # Grok's hidden reasoning ignores the token cap.
    assert model_profiles.model_binding_for_model("grok-4.7").think_cap_enforced is False


def test_default_keeps_every_tuned_effort_and_sets_no_budget(gpt_offers_levels) -> None:
    for model in model_profiles.AGENT_MODEL_IDS:
        for state in ("load_context", "reasoning", "decision", "decision_repair"):
            assert model_profiles.reasoning_effort_for_state(
                model, state, "default"
            ) == model_profiles.reasoning_effort_for_state(model, state)
            assert model_profiles.thinking_budget_for(model, state, "default") is None


def test_a_level_applies_to_reasoning_and_decision_and_never_to_load_context(gpt_offers_levels) -> None:
    effort = model_profiles.reasoning_effort_for_state
    budget = model_profiles.thinking_budget_for
    assert effort("gpt-6-sol", "load_context", "low") == "medium"  # tuned, untouched
    assert budget("gpt-6-sol", "load_context", "low") is None
    for state in ("reasoning", "decision", "reasoning_repair", "decision_repair"):
        assert effort("gpt-6-sol", state, "low") == "low"
        assert budget("gpt-6-sol", state, "low") == 4000
    assert effort("gpt-6-sol", "shortlist", "low") is None
    assert budget("gpt-6-sol", "guard_judge", "high") is None


def test_the_deploy_schema_lists_each_models_budgets(gpt_offers_levels) -> None:
    from agents.schema import deploy_form_schema

    field = next(f for f in deploy_form_schema()["fields"] if f["key"] == "reasoning_effort")
    assert [o["value"] for o in field["options"]] == ["default", "low", "medium", "high"]
    assert field["think_budgets"]["gpt-6-sol"] == dict(_GPT_BUDGETS)
    assert field["think_budgets"]["grok-4.7"] == {}


# ---------------------------------------------------------------------------
# Control plane -> snapshot -> sandbox
# ---------------------------------------------------------------------------


def test_the_level_reaches_the_wake_config(gpt_offers_levels) -> None:
    from agents.config import AgentConfig as PlaneConfig
    from contracts.runtime.agent_snapshot import config_snapshot_from_mapping
    from worker import _config_to_agent

    plane = PlaneConfig.from_dict(
        {"user_id": "u", "name": "Atlas", "model": "gpt-6-sol", "reasoning_effort": "high"}
    )
    assert plane.reasoning_effort == "high"
    assert plane.to_api_dict()["reasoning_effort"] == "high"

    snapshot = config_snapshot_from_mapping(plane.to_dict())
    assert snapshot["reasoning_effort"] == "high"
    wake = _config_to_agent({**snapshot, "agent_id": "a1"}, user_id="u", agent_id="a1")
    assert wake.reasoning_effort == "high"

    # Missing, or not offered by the model: default, on both sides.
    assert PlaneConfig.from_dict({"user_id": "u", "name": "Atlas"}).reasoning_effort == "default"
    grok = PlaneConfig.from_dict(
        {"user_id": "u", "name": "Atlas", "model": "grok-4.7", "reasoning_effort": "high"}
    )
    assert grok.reasoning_effort == "default"
    assert _config_to_agent({}, user_id="u", agent_id="a1").reasoning_effort == "default"


@pytest.mark.asyncio
async def test_switching_to_a_model_without_the_level_drops_it_to_default(
    gpt_offers_levels, tmp_path, monkeypatch
) -> None:
    import agents.store as store_module
    from agents.config import AgentConfig as PlaneConfig
    from agents.lifecycle import update_agent_config
    from agents.store import AgentRegistry, JsonFileAgentStore

    monkeypatch.setattr(store_module, "_store", JsonFileAgentStore(tmp_path))
    monkeypatch.setattr("agents.lifecycle.sync_agent_routes", lambda _cfg, **kwargs: 0)
    registry = AgentRegistry("u")
    config = PlaneConfig(
        user_id="u",
        name="Atlas",
        user_prompt="US-Iran",
        tool_catalog=["find_markets"],
        graphs=[GraphBinding(graph_id="g-1", priority=1)],
        model="gpt-6-sol",
        reasoning_effort="medium",
    )
    assert config.reasoning_effort == "medium"

    updated, error, _ = await update_agent_config(registry, config, {"reasoning_effort": "high"})
    assert error is None and updated.reasoning_effort == "high"

    updated, error, _ = await update_agent_config(registry, updated, {"model": "grok-4.7"})
    assert error is None and updated.model == "grok-4.7"
    assert updated.reasoning_effort == "default"


# ---------------------------------------------------------------------------
# Inside the wake
# ---------------------------------------------------------------------------


class _MeteredLLM(ScriptedLLM):
    """Reports usage the way core.llm does, so the loop writes its trail rows."""

    def __call__(self, settings, **kwargs):
        text = super().__call__(settings, **kwargs)
        on_usage = kwargs.get("on_usage")
        if callable(on_usage):
            on_usage({"model": settings.model, "input_tokens": 1, "output_tokens": 1})
        return text


def _wake_with(monkeypatch, *, effort: str, reasoning=None):
    llm = _MeteredLLM(
        load_context=[PLAN_FIND, PLAN_NOTHING],
        reasoning=reasoning or ["r"],
        decision=[{"act": "skip", "skip_reason": "nothing", "summary": "nothing"}],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        config=make_config(model="gpt-6-sol", reasoning_effort=effort),
    )
    return state, llm


def test_the_agents_level_sets_effort_and_cap_for_reasoning_and_decision(
    gpt_offers_levels, monkeypatch
) -> None:
    state, llm = _wake_with(monkeypatch, effort="low")
    by_step = {c["step"]: c for c in llm.calls}
    for step in ("reasoning", "decision"):
        call = by_step[step]
        assert call["reasoning_effort"] == "low"
        assert call["reasoning_effort_explicit"] is True
        assert call["reasoning_max_tokens"] == call["max_tokens"] + 4000
    planner = by_step["load_context"]
    assert planner["reasoning_effort"] == "medium"
    assert planner["reasoning_effort_explicit"] is False

    rows = {row["step"]: row for row in state.trails.llm_call_trail}
    assert rows["reasoning"]["effort_source"] == "agent"
    assert rows["reasoning"]["thinking_budget"] == 4000
    assert rows["load_context"]["effort_source"] == "default"
    assert rows["load_context"]["thinking_budget"] == 0


def test_default_sends_exactly_what_it_sent_before(gpt_offers_levels, monkeypatch) -> None:
    _, llm = _wake_with(monkeypatch, effort="default")
    by_step = {c["step"]: c for c in llm.calls}
    assert by_step["reasoning"]["reasoning_effort"] == "high"
    assert by_step["reasoning"]["reasoning_max_tokens"] == 16000
    assert by_step["decision"]["reasoning_max_tokens"] == 16000
    assert not any(c["reasoning_effort_explicit"] for c in llm.calls)


def test_deepseek_thinks_only_when_the_operator_chose_an_effort() -> None:
    from core.llm import _accepted_reasoning_effort

    assert _accepted_reasoning_effort("DeepSeek-V4.1-Flash", "high") is None
    assert _accepted_reasoning_effort("DeepSeek-V4.1-Flash", "high", explicit=True) == "high"
    # Other families are unchanged by the flag.
    assert _accepted_reasoning_effort("gpt-6-sol", "minimal", explicit=True) == "low"
    assert _accepted_reasoning_effort("grok-4.7", "none", explicit=True) == "low"
    assert _accepted_reasoning_effort("DeepSeek-V4.1-Flash", None, explicit=True) is None


# ---------------------------------------------------------------------------
# Memory searches from Reasoning
# ---------------------------------------------------------------------------


def test_reasoning_keeps_at_most_two_non_blank_memory_questions() -> None:
    parsed = ReasoningResult.parse(
        {"narrative": "n", "memory_questions": ["hormuz tanker", " ", "", "iran oil", "third"]}
    )
    assert parsed.memory_questions == ["hormuz tanker", "iran oil"]
    assert parsed.to_dict()["memory_questions"] == ["hormuz tanker", "iran oil"]
    assert ReasoningResult.parse({"narrative": "n"}).memory_questions == []


def test_the_reasoning_contract_offers_memory_questions() -> None:
    from orchestrator.loop import prompts

    assert "memory_questions" in prompts.REASONING_SCHEMA["properties"]
    for role in ("unified", "research", "book"):
        assert "memory_questions" in prompts.reasoner_system(role)


def _memory_wake(monkeypatch, *, reasoning, config=None, zep=None):
    ids = node_ids()
    llm = ScriptedLLM(
        load_context=[
            seeded(
                {
                    "plan": "find the market",
                    "calls": [
                        {
                            "tool": "find_markets",
                            "arguments": {"query": "hormuz tanker"},
                            "scope_node": ids["strait of hormuz"],
                        }
                    ],
                },
                "strait of hormuz",
            ),
            PLAN_NOTHING,
        ],
        reasoning=[reasoning],
        decision=[{"act": "skip", "skip_reason": "nothing", "summary": "nothing"}],
    )
    state = run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        config=config or memory_config(),
        zep=zep if zep is not None else FakeZep(graphs={MEMORY_ZEP_USER: memory_graph()}),
        wake_role="research",
    )
    return state, llm


_ASKS_MEMORY = {
    "narrative": "The seizure may matter; check what the operator tied to Hormuz.",
    "route": "decide",
    "memory_questions": ["strait of hormuz tanker", "iran oil exports", "a third one"],
}


def test_reasoning_memory_questions_run_as_memory_searches_before_decision(monkeypatch) -> None:
    state, llm = _memory_wake(monkeypatch, reasoning=_ASKS_MEMORY)
    searches = [row for row in state.trails.tool_trail if row.get("stage") == "reasoning_memory"]
    assert [row["tool"] for row in searches] == ["search_memory_graph"] * 2
    assert [row["arguments"]["query"] for row in searches] == [
        "strait of hormuz tanker",
        "iran oil exports",
    ]
    # Decision ran after them.
    steps = [c["step"] for c in llm.calls]
    assert steps.index("decision") > steps.index("reasoning")


def test_no_memory_search_runs_for_an_agent_without_memory(monkeypatch) -> None:
    state, _ = _memory_wake(monkeypatch, reasoning=_ASKS_MEMORY, config=make_config())
    assert not [row for row in state.trails.tool_trail if row.get("stage") == "reasoning_memory"]


def test_the_call_builder_respects_the_memory_gate() -> None:
    from types import SimpleNamespace

    from orchestrator.loop.run import reasoning_memory_calls

    asks = ReasoningResult.parse(_ASKS_MEMORY)
    ready = make_wake_state(allowed_tools={"search_memory_graph"}, memory=MemoryContext(memory_enabled=True, memory_graph_empty=False))
    assert len(reasoning_memory_calls(ready, asks)) == 2
    for blocked in (
        make_wake_state(allowed_tools={"search_memory_graph"}, memory=MemoryContext(memory_enabled=False, memory_graph_empty=False)),
        make_wake_state(allowed_tools={"search_memory_graph"}, memory=MemoryContext(memory_enabled=True, memory_graph_empty=True)),
        make_wake_state(allowed_tools=set(), memory=MemoryContext(memory_enabled=True, memory_graph_empty=False)),
    ):
        assert reasoning_memory_calls(blocked, asks) == []
    assert reasoning_memory_calls(ready, ReasoningResult.parse({"narrative": "n"})) == []
