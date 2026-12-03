"""LangSmith gate and redaction — no network, no real client."""
from __future__ import annotations

import asyncio
import sys
import types
from typing import Any

from core.telemetry import (
    _redact,
    langsmith_enabled,
    ls_trace_root,
    record_exception,
    record_llm_invoke,
    record_tool_call,
    set_ls_outputs,
    set_span_attrs,
    traced_span,
    traced_span_async,
)


JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
HEX64 = "a" * 64
PROSE = "The agent held the YES contract at sixty-two cents."


def _install_fake_langsmith(monkeypatch: Any) -> dict[str, Any]:
    current: dict[str, Any] = {"run": None, "calls": [], "runs": []}

    class FakeRun:
        def __init__(self) -> None:
            self.metadata: dict[str, Any] = {}
            self.extra: dict[str, Any] = {"metadata": self.metadata}
            self.inputs = None
            self.outputs = None
            self.error = None
            self.usage_metadata = None
            self.parent_run = None

        def add_metadata(self, md: dict[str, Any]) -> None:
            self.metadata.update(md)

        def end(self, *, outputs: dict[str, Any] | None = None, **_kwargs: Any) -> None:
            self.outputs = dict(outputs or {})

    class FakeTrace:
        def __init__(self, **kwargs: Any) -> None:
            current["calls"].append(kwargs)
            self.run = FakeRun()
            current["runs"].append(self.run)
            self.run.parent_run = current["run"]

        def __enter__(self) -> FakeRun:
            current["run"] = self.run
            return self.run

        def __exit__(self, *_exc: object) -> bool:
            current["run"] = self.run.parent_run
            return False

    fake = types.ModuleType("langsmith")
    helpers = types.ModuleType("langsmith.run_helpers")
    helpers.get_current_run_tree = lambda: current["run"]
    helpers.trace = lambda **kw: FakeTrace(**kw)
    fake.run_helpers = helpers
    monkeypatch.setitem(sys.modules, "langsmith", fake)
    monkeypatch.setitem(sys.modules, "langsmith.run_helpers", helpers)
    return current


def test_langsmith_disabled_without_a_key(monkeypatch: Any) -> None:
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.delenv("LANGCHAIN_API_KEY", raising=False)
    monkeypatch.delenv("CONDUENCE_DISABLE_TELEMETRY", raising=False)
    assert langsmith_enabled() is False


def test_langsmith_disabled_when_telemetry_is_opted_out(monkeypatch: Any) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-test")
    monkeypatch.setenv("CONDUENCE_DISABLE_TELEMETRY", "1")
    _install_fake_langsmith(monkeypatch)
    assert langsmith_enabled() is False


def test_langsmith_enabled_only_with_key_and_import(monkeypatch: Any) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-test")
    monkeypatch.delenv("CONDUENCE_DISABLE_TELEMETRY", raising=False)
    _install_fake_langsmith(monkeypatch)
    assert langsmith_enabled() is True


def test_traced_span_yields_when_langsmith_is_off() -> None:
    def _go() -> bool:
        with traced_span("test.span"):
            return True

    assert _go() is True


def test_traced_span_async_yields_when_langsmith_is_off() -> None:
    async def _go() -> bool:
        async with traced_span_async("test.span"):
            return True

    assert asyncio.run(_go()) is True


def test_traced_span_does_not_raise_when_langsmith_import_fails(monkeypatch: Any) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-test")
    monkeypatch.delenv("CONDUENCE_DISABLE_TELEMETRY", raising=False)

    real_import = __import__

    def _import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "langsmith" or name.startswith("langsmith."):
            raise ImportError("simulated missing langsmith")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _import)
    assert langsmith_enabled() is False
    with traced_span("test.span"):
        pass


def test_redact_scrubs_secret_shaped_substrings_and_leaves_prose() -> None:
    """A known secret-shaped substring never appears in the redacted output."""
    blob = f"token={JWT} Authorization: Bearer abcdef.token {HEX64} {PROSE}"
    out = _redact(blob)
    assert JWT not in out
    assert "Bearer abcdef.token" not in out
    assert HEX64 not in out
    assert PROSE in out
    assert _redact(PROSE) == PROSE


def test_wake_root_exports_redacted_inputs_outputs_and_agent_thread(monkeypatch: Any) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-test")
    monkeypatch.delenv("CONDUENCE_DISABLE_TELEMETRY", raising=False)
    fake = _install_fake_langsmith(monkeypatch)

    async def _go() -> None:
        async with ls_trace_root(
            name="orchestrator.wake:agent-1",
            metadata={"thread_id": "agent-1", "agent_id": "agent-1"},
            inputs={"wake": {"agent_id": "agent-1", "token": JWT}},
            tags=["agent:agent-1"],
        ) as run:
            set_ls_outputs(run, {"wake": {"status": "completed", "token": JWT}})

    asyncio.run(_go())
    call = fake["calls"][0]
    assert call["metadata"]["thread_id"] == "agent-1"
    assert call["tags"] == ["agent:agent-1"]
    assert JWT not in str(call["inputs"])
    assert JWT not in str(fake["runs"][0].outputs)
    assert fake["runs"][0].outputs["wake"]["status"] == "completed"


def test_llm_trace_uses_canonical_model_and_cost_metadata(monkeypatch: Any) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-test")
    monkeypatch.delenv("CONDUENCE_DISABLE_TELEMETRY", raising=False)
    fake = _install_fake_langsmith(monkeypatch)

    async def _go() -> None:
        async with ls_trace_root(metadata={"thread_id": "agent-1"}):
            with traced_span("gen_ai.chat"):
                record_llm_invoke(
                    provider="openai",
                    model="gpt-5.6-terra",
                    messages=[{"role": "user", "content": "hello"}],
                    output="done",
                    input_tokens=100,
                    output_tokens=20,
                )

    asyncio.run(_go())
    llm_run = fake["runs"][-1]
    assert llm_run.metadata["ls_provider"] == "openai"
    assert llm_run.metadata["ls_model_name"] == "gpt-5.6-terra"
    assert llm_run.usage_metadata["total_cost"] > 0


def test_record_helpers_do_not_raise_without_an_active_run(monkeypatch: Any) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-test")
    monkeypatch.delenv("CONDUENCE_DISABLE_TELEMETRY", raising=False)
    _install_fake_langsmith(monkeypatch)
    assert set_span_attrs({"conduence.wake.success": False}) is None
    assert record_exception(RuntimeError("boom")) is None
    assert record_llm_invoke(
        provider="openai",
        model="gpt-5-mini",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        output="ok",
        input_tokens=1,
        output_tokens=1,
    ) is None
    assert record_tool_call(
        tool="websearch", success=False, duration_ms=12.0, arguments={"q": "x"}
    ) is None


def test_record_newsliquid_latency_ms_noops_without_otel(monkeypatch: Any) -> None:
    from core import telemetry as tel
    from core.telemetry import record_newsliquid_latency_ms

    monkeypatch.setattr(tel, "_ENABLED", False)
    monkeypatch.setattr(tel, "_histogram_sink", None)
    assert (
        record_newsliquid_latency_ms(
            "conduence.newsliquid.event_to_wake_start_ms",
            12_345,
            source="newsliquid",
            wake_role="research",
            service="conduence-orchestrator-sandbox",
            event_time_valid=True,
        )
        is None
    )


def test_record_newsliquid_latency_ms_sends_literal_value_and_approved_dims(
    monkeypatch: Any,
) -> None:
    from core import telemetry as tel
    from core.telemetry import record_newsliquid_latency_ms

    recorded: list[tuple[str, int, dict[str, Any]]] = []
    monkeypatch.setattr(tel, "_histogram_sink", lambda *row: recorded.append(row))
    record_newsliquid_latency_ms(
        "conduence.newsliquid.event_to_wake_start_ms",
        12_345,
        source="newsliquid",
        wake_role="research",
        service="conduence-orchestrator-sandbox",
        event_time_valid=True,
    )
    assert recorded == [
        (
            "conduence.newsliquid.event_to_wake_start_ms",
            12_345,
            {
                "source": "newsliquid",
                "wake_role": "research",
                "service": "conduence-orchestrator-sandbox",
                "event_time_valid": True,
            },
        )
    ]
    assert set(recorded[0][2]) == {
        "source",
        "wake_role",
        "service",
        "event_time_valid",
    }
