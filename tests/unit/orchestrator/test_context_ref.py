"""What each model call saw, which model served it, and how a model is resolved."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from tests.unit.orchestrator.conftest import *  # noqa: F403
from contracts.agent.model_profiles import resolve_agent_model
from orchestrator.agent.config import WakeConfig
from orchestrator.loop import context as loop_context
from orchestrator.loop import llm as loop_llm
from orchestrator.loop.decision import audit_citations
from orchestrator.loop.record import build_loop_audit, build_run_payload
from orchestrator.loop.state import Decision, EvidenceItem, MarketEntry, WakeState


class UsageLLM(ScriptedLLM):
    """ScriptedLLM that also reports usage the way ``core.llm`` does, so the
    loop writes a trail row for every call."""

    def __init__(self, *, served: str = "", **scripts) -> None:
        super().__init__(**scripts)
        self.served = served

    def __call__(self, settings, **kwargs):
        text = super().__call__(settings, **kwargs)
        on_usage = kwargs.get("on_usage")
        if callable(on_usage):
            on_usage(
                {
                    "provider": settings.llm_provider,
                    "model": settings.model,
                    "model_served": self.served or settings.model,
                    "input_tokens": 1_000,
                }
            )
        return text


def _complete_once(
    monkeypatch,
    state,
    *,
    usage: dict | None,
    label: str = "reasoning",
    window_in_prompt: bool = True,
) -> None:
    def fake_reply(_settings, **kwargs):
        # ``usage=None``: a call whose usage callback never fires.
        if usage is not None:
            kwargs["on_usage"]({"provider": "openai", "model": "gpt-6-sol", **usage})
        return "ok"

    monkeypatch.setattr(loop_llm, "generate_reply", fake_reply)
    asyncio.run(
        loop_llm.complete(
            state,
            system_blocks=[{"text": "doctrine", "cache": True}],
            messages=[{"role": "user", "content": "turn"}],
            max_tokens=100,
            label=label,
            window_in_prompt=window_in_prompt,
        )
    )


def _state() -> WakeState:
    return WakeState(
        settings=SimpleNamespace(llm_provider="openai", model="gpt-6-sol"),
        config=make_config(),
        wake_role="research",
    )


def _found_market_run(monkeypatch, decision: dict):
    llm = UsageLLM(load_context=[PLAN_FIND], reasoning=["r"], decision=[decision])
    return run_loop(
        monkeypatch, llm=llm, tools=tool_stub({"find_markets": {"markets": [market("0x1")]}})
    )


# ---------------------------------------------------------------------------
# context_ref: the window each call read
# ---------------------------------------------------------------------------


def test_window_stage_rows_reference_the_window_their_call_read(monkeypatch) -> None:
    state = _found_market_run(monkeypatch, decision_enter(entry("0x1")))
    decision_row = next(r for r in state.trails.llm_call_trail if r["step"] == "decision")
    ref = decision_row["context_ref"]
    assert ref["window_in_prompt"] is True
    assert ref["window_hash"] and ref["inline_count"] >= 1
    # The id lists live once, in the index, not in every row.
    assert "inline_ids" not in ref
    window = state.audit.context_index["windows"][ref["window_hash"]]
    assert len(window["inline_ids"]) == ref["inline_count"]
    assert build_loop_audit(state)["context_index"] == state.audit.context_index


def test_planner_rows_do_not_claim_the_evidence_window(monkeypatch) -> None:
    """The load_context prompt never carries the window, so its rows must not
    say what the window held."""
    state = _found_market_run(monkeypatch, decision_enter(entry("0x1")))
    planner_rows = [r for r in state.trails.llm_call_trail if r["step"].startswith("load_context")]
    assert planner_rows
    assert all(r["context_ref"] == {"window_in_prompt": False} for r in planner_rows)


def test_a_mid_pass_window_rebuild_is_visible_per_call(monkeypatch) -> None:
    """A pass record keeps only its last window; each call keeps its own."""
    state = _state()
    state.window_text, state.audit.window_audit = "window one", {"inline_ids": ["ev-1"]}
    _complete_once(monkeypatch, state, usage={"input_tokens": 10})
    state.window_text, state.audit.window_audit = "window two", {"inline_ids": ["ev-1", "ev-2"]}
    _complete_once(monkeypatch, state, usage={"input_tokens": 10})
    _complete_once(monkeypatch, state, usage={"input_tokens": 10})
    first, second, third = (row["context_ref"] for row in state.trails.llm_call_trail)
    assert first["window_hash"] != second["window_hash"] == third["window_hash"]
    windows = state.audit.context_index["windows"]
    assert len(windows) == 2, "a repeated window is stored once"
    assert windows[first["window_hash"]]["inline_ids"] == ["ev-1"]
    assert windows[second["window_hash"]]["inline_ids"] == ["ev-1", "ev-2"]


def test_recall_requested_belongs_to_the_call_not_to_the_window(monkeypatch) -> None:
    """Two calls can render identical window text (the recalled item was
    already inline) while asking for different things; each keeps its own."""
    state = _state()
    state.window_text = "same window"
    state.audit.window_audit = {"inline_ids": ["ev-1", "ev-3"], "recalled_ids": []}
    _complete_once(monkeypatch, state, usage={"input_tokens": 10})
    state.audit.window_audit = {"inline_ids": ["ev-1", "ev-3"], "recalled_ids": ["ev-3"]}
    _complete_once(monkeypatch, state, usage={"input_tokens": 10})
    first, second = (row["context_ref"] for row in state.trails.llm_call_trail)
    assert first["window_hash"] == second["window_hash"]
    assert (first["recall_requested"], second["recall_requested"]) == ([], ["ev-3"])
    assert "recall_requested" not in state.audit.context_index["windows"][first["window_hash"]]


def test_the_caller_not_the_label_says_whether_the_window_was_in_the_prompt(monkeypatch) -> None:
    state = _state()
    state.window_text, state.audit.window_audit = "window", {"inline_ids": ["ev-1"]}
    _complete_once(monkeypatch, state, usage={}, label="reasoning", window_in_prompt=False)
    _complete_once(monkeypatch, state, usage={}, label="review", window_in_prompt=True)
    without, with_window = (row["context_ref"] for row in state.trails.llm_call_trail)
    assert without == {"window_in_prompt": False}
    assert with_window["window_in_prompt"] is True and with_window["window_hash"]


def test_provenance_is_stamped_even_when_no_usage_is_reported(monkeypatch) -> None:
    state = _state()
    state.round_no = 3
    state.window_text, state.audit.window_audit = "window", {"inline_ids": ["ev-1"]}
    state.evidence.add(EvidenceItem(evidence_id="ev-1", round_no=1, tool="find_markets"))
    _complete_once(monkeypatch, state, usage=None, label="decision_repair")
    assert state.trails.llm_call_trail == []
    stamped = state.audit.last_context_ref["decision"]
    assert (stamped["round"], stamped["label"]) == (3, "decision_repair")
    audit = audit_citations(state, _citing("ev-1"))
    assert audit["producing_call"] == "found"
    assert audit["entries"][0]["inline"] == ["ev-1"]


def test_build_window_hands_its_audit_to_the_state() -> None:
    state = _state()
    _text, audit = loop_context.build_window(state)
    assert state.audit.window_audit is audit


# ---------------------------------------------------------------------------
# Citation audit
# ---------------------------------------------------------------------------


def _audit_state(*, trail_round: int) -> WakeState:
    state = _state()
    state.round_no = 2
    for evidence_id in ("ev-1", "ev-3", "ev-4"):
        state.evidence.add(EvidenceItem(evidence_id=evidence_id, round_no=1, tool="find_markets"))
    state.audit.context_index["windows"]["w2"] = {"inline_ids": ["ev-1"], "indexed_ids": ["ev-3"]}
    state.audit.last_context_ref["decision"] = {
        "round": trail_round,
        "label": "decision",
        # Asked for, but the budget evicted ev-3 and ev-999 never existed.
        "ref": {"window_hash": "w2", "recall_requested": ["ev-3", "ev-999"]},
    }
    return state


def _citing(*ids: str) -> Decision:
    return Decision(
        act="enter",
        entries=[MarketEntry(condition_id="0x1", rationale=" and ".join(ids))],
    )


def test_an_evicted_or_invented_recall_is_not_counted_as_read_in_full() -> None:
    state = _audit_state(trail_round=2)
    audit = audit_citations(state, _citing("ev-1", "ev-3", "ev-4", "ev-999"))
    row = audit["entries"][0]
    assert audit["producing_call"] == "found"
    assert row["inline"] == ["ev-1"]
    assert row["indexed_only"] == ["ev-3"]
    assert row["unseen"] == ["ev-4"]
    assert row["unknown"] == ["ev-999"]


def test_an_earlier_rounds_decision_row_is_never_borrowed() -> None:
    state = _audit_state(trail_round=1)
    audit = audit_citations(state, _citing("ev-1"))
    assert audit["producing_call"] == "missing"
    assert audit["entries"][0]["cited"] == ["ev-1"]
    assert "inline" not in audit["entries"][0]


def test_loop_decision_citations_are_audited_end_to_end(monkeypatch) -> None:
    first = _found_market_run(monkeypatch, decision_enter(entry("0x1")))
    ref = next(r for r in first.trails.llm_call_trail if r["step"] == "decision")["context_ref"]
    seen_id = first.audit.context_index["windows"][ref["window_hash"]]["inline_ids"][0]

    cites = entry("0x1")
    cites["rationale"] = f"the tanker report [{seen_id}] and an imagined ev-99"
    state = _found_market_run(monkeypatch, decision_enter(cites))

    row = state.audit.citation_audit[-1]["entries"][0]
    assert row["inline"] == [seen_id.lower()]
    assert row["unknown"] == ["ev-99"]
    assert build_loop_audit(state)["citation_audit"] == state.audit.citation_audit


# ---------------------------------------------------------------------------
# Model provenance
# ---------------------------------------------------------------------------


def test_model_served_match_accepts_only_a_date_or_version_suffix() -> None:
    match = loop_llm.model_served_matches
    assert match("gpt-6-sol", "gpt-6-sol") is True
    assert match("gpt-6-sol", "GPT-6-SOL-2026-09-22") is True
    assert match("DeepSeek-V4.1-Flash", "DeepSeek-V4.1-Flash-1017") is True
    assert match("gpt-6-sol", "gpt-6-sol-mini") is False
    assert match("grok-4.7", "grok-4") is False
    assert match("gpt-6-sol", "grok-4.7") is False
    assert match("gpt-6-sol", "") is None
    assert match("fw-x", "accounts/fireworks/models/x") is None


def test_a_served_model_mismatch_is_flagged_on_the_calls_row(monkeypatch) -> None:
    """The row flags it; counting lives in core.llm for every caller (see
    tests/unit/llm/test_provider_cache.py), so the loop must not count twice."""
    counted: list[str] = []
    monkeypatch.setattr("core.telemetry.incr", lambda stat, amount=1: counted.append(stat) or 1)
    state = _state()
    _complete_once(monkeypatch, state, usage={"model_served": "gpt-6-sol-mini", "input_tokens": 10})
    _complete_once(
        monkeypatch, state, usage={"model_served": "gpt-6-sol-2026-09-22", "input_tokens": 10}
    )
    _complete_once(monkeypatch, state, usage={"input_tokens": 10})
    assert [row["model_mismatch"] for row in state.trails.llm_call_trail] == [True, False, None]
    assert state.trails.llm_call_trail[0]["model_served"] == "gpt-6-sol-mini"
    assert counted == []


def test_resolve_agent_model_is_the_one_rule() -> None:
    binding, fallback = resolve_agent_model("gpt-5-mini")
    assert binding.model == "gpt-6-sol"
    assert fallback == {"requested": "gpt-5-mini", "used": "gpt-6-sol", "reason": "unknown_model"}
    assert resolve_agent_model("")[1]["reason"] == "missing_model"
    binding, fallback = resolve_agent_model("grok-4.6")
    assert (binding.model, fallback) == ("grok-4.7", {})


def test_wake_config_records_the_fallback() -> None:
    cfg = WakeConfig(user_id="u", agent_id="a", model="gpt-5-mini")
    assert cfg.model == "gpt-6-sol"
    assert cfg.model_requested == "gpt-5-mini"
    assert cfg.model_fallback["reason"] == "unknown_model"
    retired = WakeConfig(user_id="u", agent_id="a", model="grok-4.6")
    assert (retired.model, retired.model_requested, retired.model_fallback) == (
        "grok-4.7",
        "grok-4.6",
        {},
    )


def test_control_plane_config_uses_the_same_rule_and_says_so(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="agents.config"):
        cfg = make_config(model="gpt-5-mini")
    assert cfg.model == "gpt-6-sol"
    assert any("agent model fallback" in r.getMessage() for r in caplog.records)


def test_a_legacy_snapshot_without_a_model_does_not_warn(caplog) -> None:
    """Missing is expected for rows saved before model selection; only an
    unknown deployment warns. Same rule as the control plane."""
    with caplog.at_level(logging.DEBUG, logger="orchestrator.agent.config"):
        WakeConfig(user_id="u", agent_id="a", model="")
        WakeConfig(user_id="u", agent_id="b", model="gpt-5-mini")
    levels = {r.args[0]: r.levelno for r in caplog.records if "agent model fallback" in r.msg}
    assert levels == {"a": logging.DEBUG, "b": logging.WARNING}


def test_a_snapshot_without_a_model_is_recorded_as_missing_not_as_ai_model(monkeypatch) -> None:
    from worker import _config_to_agent

    monkeypatch.setenv("AI_MODEL", "gpt-5-mini")
    cfg = _config_to_agent({}, user_id="u", agent_id="a")
    assert cfg.model == "gpt-6-sol"
    assert cfg.model_fallback["reason"] == "missing_model"
    assert cfg.model_requested == ""


def test_the_run_snapshot_carries_the_model_block(monkeypatch) -> None:
    llm = UsageLLM(load_context=[PLAN_NOTHING], reasoning=["r"], decision=[DECISION_SKIP])
    state = run_loop(monkeypatch, llm=llm, tools=tool_stub({}))
    snapshot = build_run_payload(state).run.context_snapshot
    assert snapshot["model"]["used"] == str(state.config.model)
    assert snapshot["model"]["fallback"] == {}
