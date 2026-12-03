"""Request shape, gating, usage mapping, and fallback for prompt cache."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from core.config import Settings, _apply_ssm_env, _fetch_ssm_env
from core.llm import (
    LLMCallCeilingExceeded,
    LLMCallStalled,
    _anthropic_messages,
    _anthropic_system_arg,
    _classify_failure,
    _has_explicit_breakpoints,
    _llm_stall_timeout_s,
    _openai_base_kwargs,
    _openai_cache_usage,
    _static_prefix_hash,
    _strip_openai_cache_fields,
    _flag_served_model,
    ToolCall,
    generate_reply,
    generate_tool_step,
    stream_reply,
)
from core.telemetry import estimate_llm_cost_usd


def _settings(*, provider: str = "openai", model: str = "gpt-5.6") -> Settings:
    return Settings(
        zep_api_key="",
        llm_provider=provider,
        model=model,
        azure_api_key="test-key",
        azure_endpoint="https://test.openai.azure.com",
    )


def _usage(*, prompt=100, completion=20, cached=0, write=0):
    return SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        prompt_tokens_details=SimpleNamespace(
            cached_tokens=cached,
            cache_write_tokens=write,
        ),
    )


def _completion(text: str = "ok", usage=None, response_id: str = ""):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=text),
                finish_reason="stop",
            )
        ],
        usage=usage if usage is not None else _usage(),
        id=response_id,
    )


def _as_stream(completion):
    """The chunks Foundry streams for one completion: Azure's empty
    prompt-filter chunk first, then the message, then usage on its own."""
    choice = completion.choices[0]
    message = choice.message
    calls = [
        SimpleNamespace(
            index=i,
            id=call.id,
            function=SimpleNamespace(name=call.function.name, arguments=call.function.arguments),
        )
        for i, call in enumerate(getattr(message, "tool_calls", None) or [])
    ]
    yield SimpleNamespace(id="", choices=[], usage=None)
    yield SimpleNamespace(
        id=completion.id,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=message.content, tool_calls=calls or None),
                finish_reason=choice.finish_reason,
            )
        ],
        usage=None,
    )
    yield SimpleNamespace(id=completion.id, choices=[], usage=completion.usage)


def _streaming(create):
    """Every model call streams; serve a fake's whole completion as chunks."""

    def stream(**kwargs):
        result = create(**kwargs)
        if kwargs.get("stream") and hasattr(result, "choices"):
            return _as_stream(result)
        return result

    return stream


def _patch_foundry(monkeypatch, create) -> None:
    monkeypatch.setattr(
        "core.llm._foundry_client",
        lambda _settings: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=_streaming(create)))
        ),
    )


def _status_error(status: int, headers: dict[str, str] | None = None):
    import httpx
    import openai

    request = httpx.Request("POST", "https://test.openai.azure.com/openai/v1")
    response = httpx.Response(status, headers=headers or {}, request=request)
    return openai.APIStatusError("provider error", response=response, body=None)


def test_gpt56_prompt_cache_false_disables_with_explicit_empty_mode() -> None:
    kwargs = _openai_base_kwargs(
        _settings(),
        "persona",
        [{"role": "user", "content": "hi"}],
        reasoning_effort=None,
        response_format=None,
        prompt_cache=False,
        prompt_cache_key="unused",
        system_blocks=[{"text": "persona", "cache": True}],
    )
    assert kwargs["prompt_cache_options"] == {"mode": "explicit"}
    assert "prompt_cache_key" not in kwargs
    assert "prompt_cache_breakpoint" not in str(kwargs["messages"])


def test_gpt56_prompt_cache_true_sends_breakpoints_and_key() -> None:
    kwargs = _openai_base_kwargs(
        _settings(),
        "persona",
        [
            {"role": "assistant", "content": "prior", "cache": True},
            {"role": "user", "content": "graph plus new text"},
        ],
        reasoning_effort=None,
        response_format=None,
        prompt_cache=True,
        prompt_cache_key="brainstorm:sess-1",
        system_blocks=[{"text": "persona", "cache": True}],
    )
    assert kwargs["prompt_cache_options"] == {"mode": "explicit"}
    assert kwargs["prompt_cache_key"] == "brainstorm:sess-1"
    system = kwargs["messages"][0]
    assert system["role"] == "system"
    assert system["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert kwargs["messages"][1]["content"][0]["prompt_cache_breakpoint"] == {
        "mode": "explicit"
    }
    assert isinstance(kwargs["messages"][2]["content"], str)
    assert "graph plus new text" in kwargs["messages"][2]["content"]


_SCHEMA_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "Plan",
        "schema": {"type": "object", "properties": {"plan": {"type": "string"}}, "required": ["plan"]},
    },
}


def test_a_schema_with_breakpoints_travels_as_text_with_json_object() -> None:
    """gpt-6-sol cached any request carrying a json_schema whole — every token
    written, nothing read back on the next call — and honoured the very same
    breakpoints under json_object. The caller's contract block stays in place."""
    from core.llm import output_contract_block

    contract = {**output_contract_block(_SCHEMA_FORMAT), "cache": True}
    kwargs = _openai_base_kwargs(
        _settings(model="gpt-6-sol"),
        "",
        [{"role": "user", "content": "hi"}],
        reasoning_effort=None,
        response_format=_SCHEMA_FORMAT,
        prompt_cache=True,
        prompt_cache_key="orchestrator:k",
        system_blocks=[{"text": "identity", "cache": True}, {"text": "doctrine"}, contract],
    )
    assert kwargs["response_format"] == {"type": "json_object"}
    parts = kwargs["messages"][0]["content"]
    assert [p["text"] for p in parts][:2] == ["identity", "doctrine"]
    assert parts[2]["text"].startswith("Output contract:") and '"plan"' in parts[2]["text"]
    assert parts[2]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert len(parts) == 3


def test_a_schema_without_a_caller_contract_is_appended_after_the_breakpoints() -> None:
    kwargs = _openai_base_kwargs(
        _settings(model="gpt-6-sol"),
        "",
        [{"role": "user", "content": "hi"}],
        reasoning_effort=None,
        response_format=_SCHEMA_FORMAT,
        prompt_cache=True,
        prompt_cache_key="brainstorm:s",
        system_blocks=[{"text": "persona", "cache": True}],
    )
    assert kwargs["response_format"] == {"type": "json_object"}
    parts = kwargs["messages"][0]["content"]
    assert parts[0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert parts[1]["text"].startswith("Output contract:")
    assert "prompt_cache_breakpoint" not in parts[1]


def test_a_strict_schema_keeps_strict_mode() -> None:
    strict = {"type": "json_schema", "json_schema": {**_SCHEMA_FORMAT["json_schema"], "strict": True}}
    kwargs = _openai_base_kwargs(
        _settings(model="gpt-6-sol"),
        "",
        [{"role": "user", "content": "hi"}],
        reasoning_effort=None,
        response_format=strict,
        prompt_cache=True,
        prompt_cache_key="k",
        system_blocks=[{"text": "persona", "cache": True}],
    )
    assert kwargs["response_format"] == strict
    assert "Output contract" not in str(kwargs["messages"])


def test_without_breakpoints_the_schema_stays_and_the_contract_block_is_dropped(monkeypatch) -> None:
    """A provider with no explicit breakpoints, or an uncached call, sees the
    exact request it always did: the schema in response_format, no contract
    text, and the breakpoint a dropped contract carried moved to its neighbour."""
    from core.llm import output_contract_block

    seen: list[dict] = []
    _patch_foundry(monkeypatch, lambda **kw: (seen.append(kw), _completion())[1])
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    blocks = [{"text": "doctrine"}, {**output_contract_block(_SCHEMA_FORMAT), "cache": True}]
    for model, cache in (("FW-DeepSeek-V4-Pro", True), ("gpt-6-sol", False)):
        seen.clear()
        generate_reply(
            _settings(provider="deepseek" if model.startswith("FW") else "openai", model=model),
            messages=[{"role": "user", "content": "hi"}],
            system_blocks=blocks,
            append_utc=False,
            response_format=_SCHEMA_FORMAT,
            prompt_cache=cache,
            prompt_cache_key="k" if cache else None,
        )
        assert seen[0]["response_format"] == _SCHEMA_FORMAT, model
        assert "Output contract" not in str(seen[0]["messages"]), model
    from core.llm import _without_output_contracts

    assert _without_output_contracts(blocks) == [{"text": "doctrine", "cache": True}]


def test_usage_reports_the_cache_mode_the_request_finally_used(monkeypatch) -> None:
    usage_seen: list[dict] = []
    _patch_foundry(monkeypatch, lambda **_kw: _completion())
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    generate_reply(
        _settings(model="gpt-6-sol"),
        messages=[{"role": "user", "content": "hi"}],
        system_blocks=[{"text": "persona", "cache": True}],
        append_utc=False,
        response_format=_SCHEMA_FORMAT,
        prompt_cache=True,
        prompt_cache_key="k",
        on_usage=usage_seen.append,
    )
    assert usage_seen[-1]["prompt_cache_mode"] == "explicit"
    assert usage_seen[-1]["response_format_mode"] == "json_object"


def test_usage_reports_the_model_the_provider_served(monkeypatch) -> None:
    """The request names the deployment; the stream says what actually ran.
    Azure's first chunk (prompt filter only) carries no model name, so the
    first non-empty one wins."""
    usage_seen: list[dict] = []

    def create(**_kw):
        def chunks():
            yield SimpleNamespace(id="", model="", choices=[], usage=None)
            yield SimpleNamespace(
                id="r-1",
                model="gpt-6-sol-2026-09-01",
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="ok", tool_calls=None),
                        finish_reason="stop",
                    )
                ],
                usage=None,
            )
            yield SimpleNamespace(id="r-1", model="ignored-later", choices=[], usage=_usage())

        return chunks()

    _patch_foundry(monkeypatch, create)
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    generate_reply(
        _settings(model="gpt-6-sol"),
        messages=[{"role": "user", "content": "hi"}],
        append_utc=False,
        on_usage=usage_seen.append,
    )
    assert usage_seen[-1]["model"] == "gpt-6-sol"
    assert usage_seen[-1]["model_served"] == "gpt-6-sol-2026-09-01"


def test_usage_model_served_is_empty_when_the_stream_names_none(monkeypatch) -> None:
    usage_seen: list[dict] = []
    _patch_foundry(monkeypatch, lambda **_kw: _completion())
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    generate_reply(
        _settings(model="gpt-6-sol"),
        messages=[{"role": "user", "content": "hi"}],
        append_utc=False,
        on_usage=usage_seen.append,
    )
    assert usage_seen[-1]["model_served"] == ""


def test_pre_gpt56_omits_explicit_cache_fields() -> None:
    kwargs = _openai_base_kwargs(
        _settings(model="gpt-4o"),
        "persona",
        [{"role": "user", "content": "hi"}],
        reasoning_effort=None,
        response_format=None,
        prompt_cache=True,
        prompt_cache_key="brainstorm:sess-1",
        system_blocks=[{"text": "persona", "cache": True}],
    )
    assert "prompt_cache_options" not in kwargs
    assert "prompt_cache_key" not in kwargs
    assert kwargs["messages"][0] == {"role": "system", "content": "persona"}


def test_fireworks_deepseek_sends_cache_affinity_without_gpt_breakpoints() -> None:
    kwargs = _openai_base_kwargs(
        _settings(provider="deepseek", model="FW-DeepSeek-V4-Pro"),
        "persona",
        [{"role": "user", "content": "hi"}],
        reasoning_effort=None,
        response_format=None,
        prompt_cache=True,
        prompt_cache_key="orchestrator:lane-1",
        system_blocks=[{"text": "persona", "cache": True}],
    )
    assert kwargs["prompt_cache_key"] == "orchestrator:lane-1"
    assert kwargs["extra_headers"] == {"x-session-affinity": "orchestrator:lane-1"}
    assert "prompt_cache_options" not in kwargs
    assert "prompt_cache_breakpoint" not in str(kwargs["messages"])


def test_anthropic_marks_system_and_historical_assistant() -> None:
    system = _anthropic_system_arg(
        "persona",
        [{"text": "persona", "cache": True}],
    )
    assert system[0]["cache_control"] == {"type": "ephemeral"}
    messages = _anthropic_messages(
        [
            {"role": "assistant", "content": "prior", "cache": True},
            {"role": "user", "content": "utc + graph + hi"},
        ]
    )
    assert messages[0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert messages[1]["content"] == "utc + graph + hi"


def test_static_prefix_hash_covers_blocks_through_the_breakpoint() -> None:
    short = _static_prefix_hash(
        [
            {"text": "doctrine", "cache": False},
            {"text": "identity-a", "cache": True},
            {"text": "bankroll", "cache": False},
        ]
    )
    rotated = _static_prefix_hash(
        [
            {"text": "doctrine", "cache": False},
            {"text": "identity-b", "cache": True},
            {"text": "bankroll", "cache": False},
        ]
    )
    doctrine_change = _static_prefix_hash(
        [
            {"text": "doctrine-v2", "cache": False},
            {"text": "identity-a", "cache": True},
            {"text": "bankroll", "cache": False},
        ]
    )
    assert short
    assert short != rotated
    assert short != doctrine_change


def test_openai_cache_write_tokens_map_to_creation(monkeypatch) -> None:
    captured: dict[str, object] = {}
    usage_events: list[dict[str, object]] = []

    def complete(**_kwargs):
        return _completion(usage=_usage(cached=40, write=10))

    _patch_foundry(monkeypatch, complete)

    def record(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", record
    )
    text = generate_reply(
        _settings(),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hi"}],
        system_blocks=[{"text": "persona", "cache": True}],
        append_utc=False,
        prompt_cache=True,
        prompt_cache_key="brainstorm:sess-1",
        on_usage=usage_events.append,
    )
    assert text == "ok"
    assert captured["cache_read_tokens"] == 40
    assert captured["cache_creation_tokens"] == 10
    assert len(usage_events) == 1
    assert {
        key: usage_events[0][key]
        for key in (
            "provider",
            "model",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
        )
    } == {
        "provider": "openai",
        "model": "gpt-5.6",
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_tokens": 40,
        "cache_creation_tokens": 10,
    }
    assert usage_events[0]["duration_ms"] >= 0


def test_openai_rejects_cache_fields_then_retries(monkeypatch) -> None:
    calls: list[dict] = []

    def complete(**kwargs):
        calls.append(kwargs)
        extras = kwargs.get("extra_body") or {}
        if "prompt_cache_options" in extras or "prompt_cache_key" in kwargs:
            raise RuntimeError("prompt_cache_options is not supported")
        return _completion()

    _patch_foundry(monkeypatch, complete)
    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", lambda **_k: None
    )
    generate_reply(
        _settings(),
        system_prompt="persona",
        messages=[{"role": "assistant", "content": "prior", "cache": True}],
        system_blocks=[{"text": "persona", "cache": True}],
        append_utc=False,
        prompt_cache=True,
        prompt_cache_key="brainstorm:sess-1",
    )
    assert len(calls) == 2
    assert "prompt_cache_options" in (calls[0].get("extra_body") or {})
    assert "prompt_cache_options" not in (calls[1].get("extra_body") or {})
    assert "prompt_cache_key" not in calls[1]
    assert "prompt_cache_breakpoint" not in str(calls[1]["messages"])


def test_a_refused_cache_field_was_resent_on_every_call(monkeypatch) -> None:
    """A deployment that refuses a field pays one extra request per client,
    not one on every call."""
    calls: list[dict] = []

    def complete(**kwargs):
        calls.append(kwargs)
        extras = kwargs.get("extra_body") or {}
        if "prompt_cache_options" in extras or "prompt_cache_key" in kwargs:
            raise RuntimeError("prompt_cache_options is not supported")
        return _completion()

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_streaming(complete)))
    )
    monkeypatch.setattr("core.llm._foundry_client", lambda _settings: client)
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    for _ in range(2):
        generate_reply(
            _settings(),
            system_prompt="persona",
            messages=[{"role": "assistant", "content": "prior", "cache": True}],
            system_blocks=[{"text": "persona", "cache": True}],
            append_utc=False,
            prompt_cache=True,
            prompt_cache_key="brainstorm:sess-1",
        )
    assert len(calls) == 3


def test_stream_openai_forwards_cache_usage(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def complete(**kwargs):
        assert kwargs.get("stream") is True

        def events():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="hel"))],
                usage=None,
            )
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="lo"))],
                usage=None,
            )
            yield SimpleNamespace(choices=[], usage=_usage(cached=8, write=2))

        return events()

    _patch_foundry(monkeypatch, complete)

    def record(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", record
    )
    text = "".join(
        stream_reply(
            _settings(),
            system_prompt="persona",
            messages=[{"role": "user", "content": "hi"}],
            system_blocks=[{"text": "persona", "cache": True}],
            append_utc=False,
            prompt_cache=True,
            prompt_cache_key="brainstorm:sess-1",
        )
    )
    assert text == "hello"
    assert captured["cache_read_tokens"] == 8
    assert captured["cache_creation_tokens"] == 2


def test_openai_cache_usage_reads_dict_or_object() -> None:
    assert _openai_cache_usage(
        {"prompt_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 4}}
    ) == (3, 4)
    assert _openai_cache_usage(_usage(cached=5, write=6)) == (5, 6)
    assert _openai_cache_usage(
        {"prompt_cache_hit_tokens": 7, "cache_write_tokens": 8}
    ) == (7, 8)
    assert _openai_cache_usage(None) == (0, 0)


def test_has_explicit_breakpoints_on_system_or_message() -> None:
    assert _has_explicit_breakpoints([{"cache": True}], [])
    assert _has_explicit_breakpoints([], [{"cache": True}])
    assert not _has_explicit_breakpoints([{"cache": False}], [{"role": "user"}])


def test_anthropic_cost_treats_cache_as_separate_classes() -> None:
    # 100 uncached + 200 read + 50 write + 10 out at sonnet rates.
    cost = estimate_llm_cost_usd(
        provider="anthropic",
        model="claude-sonnet-4-6",
        input_tokens=100,
        output_tokens=10,
        cache_read_tokens=200,
        cache_creation_tokens=50,
    )
    expected = (
        (100 / 1_000_000.0) * 3.0
        + (200 / 1_000_000.0) * 3.0 * 0.10
        + (50 / 1_000_000.0) * 3.0 * 1.25
        + (10 / 1_000_000.0) * 15.0
    )
    assert cost == round(expected, 8)


def test_record_llm_invoke_tracks_cache_gap_and_window(monkeypatch) -> None:
    from core import telemetry

    seen: list[dict] = []
    monkeypatch.setattr(telemetry, "set_span_attrs", lambda attrs: seen.append(dict(attrs)))
    telemetry._CACHE_LAST_SEEN.clear()
    meta = {
        "prompt_cache_key": "brainstorm:sess-gap",
        "history_window": "sliding",
        "dropped_history_messages": 4,
        "content_block_count": 12,
    }
    telemetry.record_llm_invoke(
        provider="anthropic",
        model="claude-sonnet-4-6",
        input_tokens=10,
        output_tokens=2,
        cache_read_tokens=5,
        context_meta=meta,
    )
    telemetry.record_llm_invoke(
        provider="anthropic",
        model="claude-sonnet-4-6",
        input_tokens=10,
        output_tokens=2,
        cache_read_tokens=5,
        context_meta=meta,
    )
    assert seen[0]["conduence.llm.prompt_cache_key"] == "brainstorm:sess-gap"
    assert seen[0]["conduence.llm.history_window"] == "sliding"
    assert seen[0]["conduence.llm.dropped_history_messages"] == 4
    assert seen[0]["conduence.llm.content_block_count"] == 12
    assert "conduence.llm.cache_gap_s" not in seen[0]
    assert seen[1]["conduence.llm.cache_gap_s"] >= 0


def test_openai_cost_does_not_double_count_cached_input() -> None:
    # prompt_tokens=100 includes 40 cached + 10 write.
    cost = estimate_llm_cost_usd(
        provider="openai",
        model="gpt-5.2",
        input_tokens=100,
        output_tokens=20,
        cache_read_tokens=40,
        cache_creation_tokens=10,
    )
    uncached = 50
    expected = (
        (uncached / 1_000_000.0) * 1.25
        + (40 / 1_000_000.0) * 1.25 * 0.10
        + (10 / 1_000_000.0) * 1.25 * 1.25
        + (20 / 1_000_000.0) * 10.0
    )
    assert cost == round(expected, 8)
    naive = (100 / 1_000_000.0) * 1.25 + (20 / 1_000_000.0) * 10.0
    assert cost != round(naive, 8)


def test_qwen_model_uses_azure_foundry_client(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def complete(**kwargs):
        seen["model"] = kwargs.get("model")
        return _completion()

    _patch_foundry(monkeypatch, complete)
    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", lambda **_k: None
    )
    text = generate_reply(
        _settings(provider="alibaba", model="qwen3-32b"),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hi"}],
        append_utc=False,
    )
    assert text == "ok"
    assert seen["model"] == "qwen3-32b"


def test_deepseek_model_uses_azure_foundry_client(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def complete(**kwargs):
        seen.update(kwargs)
        return _completion()

    _patch_foundry(monkeypatch, complete)
    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", lambda **_k: None
    )
    text = generate_reply(
        _settings(provider="deepseek", model="DeepSeek-V4-Pro"),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hi"}],
        append_utc=False,
        max_tokens=64,
        reasoning_effort="low",
        context_meta={"loop_step": "load_context"},
    )
    assert text == "ok"
    assert seen["model"] == "DeepSeek-V4-Pro"
    assert "max_completion_tokens" in seen
    assert "max_tokens" not in seen
    assert "reasoning_effort" not in seen


@pytest.mark.parametrize(
    ("model", "asked", "sent"),
    [
        ("grok-4.7", "low", "low"),
        ("grok-4.7", "high", "high"),
        # grok refuses "none".
        ("grok-4.7", "none", "low"),
        # gpt-6 refuses "minimal".
        ("gpt-6-sol", "minimal", "low"),
        ("gpt-6-sol", "high", "high"),
        # Any effort switches DeepSeek's thinking on, so none is forwarded.
        ("DeepSeek-V4.1-Flash", "high", None),
        ("qwen3-32b", "low", None),
    ],
)
def test_reasoning_effort_is_sent_as_a_value_the_family_accepts(model, asked, sent) -> None:
    kwargs = _openai_base_kwargs(
        _settings(model=model),
        "persona",
        [{"role": "user", "content": "hi"}],
        reasoning_effort=asked,
        response_format=None,
        prompt_cache=False,
    )
    assert kwargs.get("reasoning_effort") == sent


@pytest.mark.parametrize(
    ("model", "completion", "reasoning", "billed"),
    [
        # xAI reports reasoning only in completion_tokens_details.
        ("grok-4.7", 215, 1132, 215 + 1132),
        # OpenAI already counts it inside completion_tokens.
        ("gpt-6-sol", 745, 512, 745),
    ],
)
def test_hidden_reasoning_is_billed_once_as_output(
    monkeypatch, model, completion, reasoning, billed
) -> None:
    usage = _usage(completion=completion)
    usage.completion_tokens_details = SimpleNamespace(reasoning_tokens=reasoning)
    captured: dict[str, object] = {}
    _patch_foundry(monkeypatch, lambda **_kwargs: _completion(usage=usage))
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)

    generate_reply(
        _settings(model=model),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hi"}],
        append_utc=False,
        on_usage=captured.update,
    )

    assert captured["output_tokens"] == billed
    assert captured["reasoning_tokens"] == reasoning


def test_foundry_response_id_reaches_the_usage_callback(monkeypatch) -> None:
    captured: dict[str, object] = {}

    _patch_foundry(monkeypatch, lambda **_kwargs: _completion(response_id="chatcmpl-42"))
    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", lambda **_k: None
    )

    generate_reply(
        _settings(),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hi"}],
        append_utc=False,
        on_usage=captured.update,
    )

    assert captured["response_id"] == "chatcmpl-42"


def test_fireworks_deepseek_forwards_cache_affinity_to_foundry(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def complete(**kwargs):
        seen.update(kwargs)
        return _completion()

    _patch_foundry(monkeypatch, complete)
    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", lambda **_k: None
    )
    generate_reply(
        _settings(provider="deepseek", model="FW-DeepSeek-V4-Pro"),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hi"}],
        system_blocks=[{"text": "persona", "cache": True}],
        append_utc=False,
        prompt_cache=True,
        prompt_cache_key="orchestrator:lane-1",
    )
    assert seen["model"] == "FW-DeepSeek-V4-Pro"
    assert seen["prompt_cache_key"] == "orchestrator:lane-1"
    assert seen["extra_headers"] == {"x-session-affinity": "orchestrator:lane-1"}
    assert "prompt_cache_options" not in (seen.get("extra_body") or {})


def test_fireworks_cache_affinity_rejection_retries_without_cache_fields(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def complete(**kwargs):
        calls.append(dict(kwargs))
        if kwargs.get("extra_headers"):
            raise RuntimeError("x-session-affinity is not supported")
        return _completion()

    _patch_foundry(monkeypatch, complete)
    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", lambda **_k: None
    )
    generate_reply(
        _settings(provider="deepseek", model="FW-DeepSeek-V4-Pro"),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hi"}],
        system_blocks=[{"text": "persona", "cache": True}],
        append_utc=False,
        prompt_cache=True,
        prompt_cache_key="orchestrator:lane-1",
    )
    assert len(calls) == 2
    assert calls[0]["extra_headers"] == {"x-session-affinity": "orchestrator:lane-1"}
    assert "extra_headers" not in calls[1]
    assert "prompt_cache_key" not in calls[1]


def test_llm_stall_timeout_uses_the_model_family_and_its_own_env(monkeypatch) -> None:
    for name in (
        "LLM_GROK_STALL_TIMEOUT_S",
        "LLM_GPT_STALL_TIMEOUT_S",
        "LLM_DEEPSEEK_STALL_TIMEOUT_S",
        "LLM_STALL_TIMEOUT_S",
    ):
        monkeypatch.delenv(name, raising=False)

    assert _llm_stall_timeout_s("grok-4.6") == 90.0
    assert _llm_stall_timeout_s("FW-DeepSeek-V4-Pro") == 120.0
    assert _llm_stall_timeout_s("DeepSeek-V4.1-Flash") == 120.0
    assert _llm_stall_timeout_s("gpt-6-sol") == 180.0
    assert _llm_stall_timeout_s("qwen3-32b") == 180.0

    monkeypatch.setenv("LLM_GROK_STALL_TIMEOUT_S", "240")
    monkeypatch.setenv("LLM_STALL_TIMEOUT_S", "30")
    assert _llm_stall_timeout_s("grok-4.6") == 240.0
    # The generic override covers only models with no family row.
    assert _llm_stall_timeout_s("gpt-6-sol") == 180.0
    assert _llm_stall_timeout_s("qwen3-32b") == 30.0


def test_foundry_client_does_not_retry_timeouts(monkeypatch) -> None:
    """A hung completion must fail once at the configured budget, not × retries."""
    import core.llm as llm

    monkeypatch.setattr(llm, "_foundry_clients", {})
    captured: dict[str, object] = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("openai.OpenAI", _FakeOpenAI)
    llm._foundry_client(
        _settings(model="gpt-6-sol")
    )
    assert captured["max_retries"] == 0


def test_gpt5_foundry_sends_max_completion_tokens(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def complete(**kwargs):
        seen.update(kwargs)
        return _completion()

    _patch_foundry(monkeypatch, complete)
    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", lambda **_k: None
    )
    generate_reply(
        _settings(model="gpt-5-mini"),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hi"}],
        append_utc=False,
        max_tokens=64,
    )
    assert "max_completion_tokens" in seen
    assert "max_tokens" not in seen


def test_gpt6_is_never_sent_the_pre_gpt5_request_shape(monkeypatch) -> None:
    # gpt-6-sol rejected max_tokens with a 400, so every Shape and Brainstorm
    # reply failed once AI_MODEL pointed at it; it also rejects the "minimal"
    # effort those modes ask for.
    seen: dict[str, object] = {}

    def complete(**kwargs):
        seen.update(kwargs)
        return _completion()

    _patch_foundry(monkeypatch, complete)
    monkeypatch.setattr(
        "core.telemetry.record_llm_invoke", lambda **_k: None
    )
    generate_reply(
        _settings(model="gpt-6-sol"),
        system_prompt="persona",
        messages=[{"role": "user", "content": "hi"}],
        append_utc=False,
        max_tokens=64,
        reasoning_effort="minimal",
    )
    assert "max_tokens" not in seen
    assert seen["max_completion_tokens"] == 64
    assert seen["reasoning_effort"] == "low"
    assert seen["extra_body"] == {"prompt_cache_options": {"mode": "explicit"}}


def test_tool_step_sends_its_tools_and_returns_the_calls_with_bad_json_as_empty(
    monkeypatch,
) -> None:
    seen: dict[str, object] = {}
    tools = [{"type": "function", "function": {"name": "query_graph"}}]

    def complete(**kwargs):
        seen.update(kwargs)

        # Streamed calls arrive in fragments: the id and name once, the
        # arguments split across chunks, two calls interleaved.
        def part(index: int, arguments: str, call_id: str = "", name: str = ""):
            return SimpleNamespace(
                index=index,
                id=call_id,
                function=SimpleNamespace(name=name, arguments=arguments),
            )

        def chunk(parts, finish_reason=None, usage=None):
            delta = SimpleNamespace(content=None, tool_calls=parts)
            return SimpleNamespace(
                id="",
                choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)],
                usage=usage,
            )

        def chunks():
            yield chunk([part(0, '{"query": ', "c1", "query_graph")])
            yield chunk([part(0, '"fed"}'), part(1, "{not", "c2", "query_graph")])
            yield chunk([part(1, " json")], finish_reason="tool_calls")
            yield SimpleNamespace(id="", choices=[], usage=_usage())

        return chunks()

    _patch_foundry(monkeypatch, complete)
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    step = generate_tool_step(
        _settings(),
        system_prompt="persona",
        messages=[{"role": "user", "content": "what did I say about the fed?"}],
        tools=tools,
    )

    assert (seen["tools"], seen["tool_choice"]) == (tools, "auto")
    assert step.text == ""
    assert step.tool_calls == (
        ToolCall("c1", "query_graph", {"query": "fed"}, '{"query": "fed"}'),
        ToolCall("c2", "query_graph", {}, "{not json"),
    )


def test_a_tool_step_refused_for_reasoning_effort_failed_and_stripped_it_from_later_calls(
    monkeypatch,
) -> None:
    """gpt-6-sol takes function tools only with reasoning_effort "none". The
    refusal was read as a plain reasoning_effort refusal: the tool step failed,
    and every later call on that model lost its effort."""
    calls: list[dict] = []
    refusal = (
        "Error code: 400 - {'error': {'message': \"Function tools with "
        "reasoning_effort are not supported for gpt-6-sol in /v1/chat/completions. "
        "To use function tools, use /v1/responses or set reasoning_effort to "
        "'none'.\", 'param': 'reasoning_effort'}}"
    )

    def complete(**kwargs):
        calls.append(kwargs)
        if "tools" in kwargs and kwargs.get("reasoning_effort") != "none":
            raise RuntimeError(refusal)
        return _completion()

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_streaming(complete)))
    )
    monkeypatch.setattr("core.llm._foundry_client", lambda _settings: client)
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    settings = _settings(model="gpt-6-sol")
    ask = [{"role": "user", "content": "hi"}]

    def tool_step():
        return generate_tool_step(
            settings,
            system_prompt="shape",
            messages=ask,
            tools=[{"type": "function", "function": {"name": "query_graph"}}],
            reasoning_effort="minimal",
        )

    assert tool_step().text == "ok"
    generate_reply(
        settings, system_prompt="persona", messages=ask, append_utc=False, reasoning_effort="minimal"
    )
    tool_step()

    assert [call.get("reasoning_effort") for call in calls] == ["low", "none", "low", "none"]


def test_a_tool_result_keeps_its_call_id_through_the_cache_fallback() -> None:
    asked = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "query_graph", "arguments": "{}"}}
        ],
    }
    answered = {"role": "tool", "tool_call_id": "c1", "content": "Fed: cuts"}
    kwargs = _openai_base_kwargs(
        _settings(),
        "persona",
        [{"role": "user", "content": "hi"}, asked, answered],
        reasoning_effort=None,
        response_format=None,
        prompt_cache=True,
        prompt_cache_key="shape:1",
        system_blocks=[{"text": "persona", "cache": True}],
    )
    built = kwargs["messages"][-2:]
    _strip_openai_cache_fields(kwargs)

    assert built == [asked, answered]
    assert kwargs["messages"][-2:] == [asked, answered]


def test_catalog_maps_ids_to_provider_groups() -> None:
    from core.model_catalog import (
        default_model_for_provider,
        is_available_model,
        is_known_model,
        provider_group_for_model,
    )

    assert is_known_model("gpt-5-mini")
    assert is_known_model("gpt-5.4-pro")
    assert is_known_model("qwen--qwen38-27b")
    assert is_known_model("FW-DeepSeek-V4-Pro")
    assert is_known_model("DeepSeek-V4-Pro")
    assert not is_known_model("claude-sonnet-4-6")
    assert is_available_model("gpt-5-mini")
    assert is_available_model("gpt-5.6-terra")
    assert is_available_model("gpt-5.6-luna")
    assert is_available_model("qwen--qwen38-27b")
    # Azure disabled the Fireworks deployment; V4-Pro was never deployed.
    assert not is_available_model("FW-DeepSeek-V4-Pro")
    assert not is_available_model("DeepSeek-V4-Pro")
    assert is_available_model("DeepSeek-V4.1-Flash")
    assert is_available_model("grok-4.7")
    assert not is_available_model("gpt-5.4")
    assert provider_group_for_model("gpt-5.6-sol") == "openai"
    assert provider_group_for_model("qwen3-32b") == "alibaba"
    assert provider_group_for_model("FW-DeepSeek-V4-Pro") == "deepseek"
    assert provider_group_for_model("DeepSeek-V4-Pro") == "deepseek"
    assert provider_group_for_model("DeepSeek-V4-Flash") == "deepseek"
    assert default_model_for_provider("openai") == "gpt-5-mini"
    assert default_model_for_provider("anthropic") == "gpt-5-mini"
    assert default_model_for_provider("alibaba") == "qwen--qwen38-27b"
    assert default_model_for_provider("deepseek") == "DeepSeek-V4.1-Flash"
    assert default_model_for_provider("grok") == "grok-4.7"


def test_catalog_rejects_unknown_model_ids() -> None:
    from core.model_catalog import is_known_model, provider_group_for_model

    assert not is_known_model("gemini-2.0-flash")
    assert not is_known_model("")
    with pytest.raises(ValueError, match="gemini-2.0-flash"):
        provider_group_for_model("gemini-2.0-flash")
    with pytest.raises(ValueError, match="claude-opus-5"):
        provider_group_for_model("claude-opus-5")



def test_a_block_after_the_breakpoint_does_not_move_the_prefix_hash() -> None:
    """This is what lets the evidence window become cacheable.

    ``_static_prefix_hash`` hashes only THROUGH the last cache-marked block, so
    appending the (constantly changing) evidence window after the breakpoint
    leaves the sticky provider key untouched while still giving the provider a
    longer prefix to match against. Reasoning and Decision read 7% and 9% of
    their input from cache against the planner's 30% precisely because the
    window sat in the user turn, where no prefix match could ever reach it.
    """
    from core.llm import _static_prefix_hash

    doctrine = [
        {"text": "doctrine", "cache": False},
        {"text": "identity", "cache": True},
    ]
    baseline = _static_prefix_hash(doctrine)
    assert baseline

    for window in ("evidence A", "a completely different evidence window"):
        with_window = [*doctrine, {"text": window, "cache": False}]
        assert _static_prefix_hash(with_window) == baseline

    # Sanity: changing something INSIDE the cached prefix must still move it.
    moved = [{"text": "doctrine", "cache": False}, {"text": "other", "cache": True}]
    assert _static_prefix_hash(moved) != baseline


def test_fetch_ssm_env_is_inert_when_parameter_unset(monkeypatch) -> None:
    monkeypatch.delenv("SSM_ENV_PARAMETER", raising=False)
    assert _fetch_ssm_env() == {}


def test_fetch_ssm_env_parses_the_parameter_json(monkeypatch) -> None:
    monkeypatch.setenv("SSM_ENV_PARAMETER", "/conduence/development/env")
    fake_client = SimpleNamespace(
        get_parameter=lambda Name, WithDecryption: {
            "Parameter": {"Value": '{"FOO": "bar", "COUNT": 1}'}
        }
    )
    assert _fetch_ssm_env(client=fake_client) == {"FOO": "bar", "COUNT": "1"}


def test_fetch_ssm_env_degrades_to_empty_on_denied_or_malformed(monkeypatch) -> None:
    monkeypatch.setenv("SSM_ENV_PARAMETER", "/conduence/development/env")

    class DeniedClient:
        def get_parameter(self, **_kwargs):
            raise RuntimeError("AccessDeniedException")

    assert _fetch_ssm_env(client=DeniedClient()) == {}

    not_an_object = SimpleNamespace(
        get_parameter=lambda Name, WithDecryption: {"Parameter": {"Value": "[1, 2]"}}
    )
    assert _fetch_ssm_env(client=not_an_object) == {}


def test_apply_ssm_env_never_overrides_an_already_set_variable(monkeypatch) -> None:
    monkeypatch.setenv("ALREADY_SET", "eb-native-wins")
    monkeypatch.delenv("ONLY_IN_SSM", raising=False)
    _apply_ssm_env({"ALREADY_SET": "ssm-value", "ONLY_IN_SSM": "ssm-value"})
    assert os.environ["ALREADY_SET"] == "eb-native-wins"
    assert os.environ["ONLY_IN_SSM"] == "ssm-value"


def test_a_rate_limited_call_was_never_retried(monkeypatch) -> None:
    """Nothing retried a 429 and Retry-After was never read, so one throttled
    call failed its stage. It now waits the server's Retry-After and retries
    once, and reports the retry so the wake budget counts it."""
    import httpx
    import openai

    import core.llm as llm

    attempts: list[float] = []
    slept: list[float] = []
    usage_seen: list[dict] = []

    def create(**kwargs):
        attempts.append(kwargs["timeout"])
        if len(attempts) == 1:
            request = httpx.Request("POST", "https://test.openai.azure.com/openai/v1")
            raise openai.RateLimitError(
                "rate limited",
                response=httpx.Response(429, headers={"retry-after": "2"}, request=request),
                body=None,
            )
        return _completion("ok")

    _patch_foundry(monkeypatch, create)
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    monkeypatch.setattr(llm, "_retry_sleep", slept.append)
    monkeypatch.setattr(llm, "_monotonic", lambda: 1_000.0)

    text = generate_reply(
        _settings(model="gpt-6-sol"),
        messages=[{"role": "user", "content": "hi"}],
        append_utc=False,
        on_usage=usage_seen.append,
    )

    assert text == "ok"
    assert len(attempts) == 2
    assert slept == [2.0]
    assert usage_seen[-1]["retries"] == 1
    assert usage_seen[-1]["retry_errors"] == ["RateLimitError"]


def test_a_server_error_is_retried_only_while_the_wake_has_time_left(monkeypatch) -> None:
    """A 5xx is the provider's failure, so it is resent -- but only while the
    wake has time for another attempt; with too little left it fails at once."""
    import openai

    import core.llm as llm

    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    monkeypatch.setattr(llm, "_retry_sleep", lambda _s: None)
    monkeypatch.setattr(llm, "_monotonic", lambda: 1_000.0)

    def run(seconds_left: float) -> tuple[int, str]:
        attempts: list[int] = []

        def create(**_kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise _status_error(503)
            return _completion("ok")

        _patch_foundry(monkeypatch, create)
        call = lambda: generate_reply(  # noqa: E731
            _settings(model="gpt-6-sol"),
            messages=[{"role": "user", "content": "hi"}],
            append_utc=False,
            context_meta={"wake_seconds_left": seconds_left, "max_retries": 1},
        )
        if seconds_left < 10.0:
            with pytest.raises(openai.APIStatusError):
                call()
            return len(attempts), "failed"
        text = call()
        return len(attempts), text

    assert run(60.0) == (2, "ok")
    assert run(5.0) == (1, "failed")


def test_an_active_call_was_killed_by_a_fixed_request_timeout(monkeypatch) -> None:
    """A fixed 120s total timeout cut grok-4.6 calls that were still working.
    A call now ends only after the provider goes silent for the stall budget,
    so a stream that keeps delivering runs on -- up to the ceiling backstop."""
    import core.llm as llm

    clock = [1_000.0]
    sent: list[object] = []
    monkeypatch.setattr(llm, "_monotonic", lambda: clock[0])
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    monkeypatch.delenv("LLM_GROK_STALL_TIMEOUT_S", raising=False)
    monkeypatch.delenv("LLM_CALL_CEILING_TIMEOUT_S", raising=False)

    def create(**kwargs):
        sent.append(kwargs["timeout"])

        def chunks():
            for word in ("one ", "two ", "three ", "four ", "five"):
                clock[0] += 60.0  # a minute between chunks: five minutes in all
                delta = SimpleNamespace(content=word)
                yield SimpleNamespace(
                    id="",
                    choices=[SimpleNamespace(delta=delta, finish_reason=None)],
                    usage=None,
                )

        return chunks()

    _patch_foundry(monkeypatch, create)
    grok = _settings(provider="grok", model="grok-4.6")
    ask = [{"role": "user", "content": "hi"}]

    assert generate_reply(grok, messages=ask, append_utc=False) == "one two three four five"
    assert sent[0].read == 90.0

    monkeypatch.setenv("LLM_CALL_CEILING_TIMEOUT_S", "200")
    usage_seen: list[dict] = []
    with pytest.raises(LLMCallCeilingExceeded):
        generate_reply(grok, messages=ask, append_utc=False, on_usage=usage_seen.append)
    assert usage_seen[-1]["failure_kind"] == "deadline"


def test_a_stalled_call_was_retried_and_doubled_the_wait(monkeypatch) -> None:
    """Silence for the whole stall budget -- before headers or mid-stream --
    fails the call once. Resending it doubled the wait: 120s + 120s on every
    grok-4.6 wake."""
    import httpx
    import openai

    import core.llm as llm

    request = httpx.Request("POST", "https://test.openai.azure.com/openai/v1")
    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    monkeypatch.setattr(llm, "_retry_sleep", lambda _s: None)
    monkeypatch.setattr(llm, "_monotonic", lambda: 1_000.0)

    def silent_before_headers():
        exc = openai.APITimeoutError(request=request)
        exc.__cause__ = httpx.ReadTimeout("timed out", request=request)
        raise exc

    def silent_mid_stream():
        def chunks():
            delta = SimpleNamespace(content="partial")
            yield SimpleNamespace(
                id="", choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None
            )
            raise httpx.ReadTimeout("timed out", request=request)

        return chunks()

    for silent in (silent_before_headers, silent_mid_stream):
        attempts: list[int] = []
        usage_seen: list[dict] = []

        def create(**_kwargs):
            attempts.append(1)
            return silent()

        _patch_foundry(monkeypatch, create)
        with pytest.raises(LLMCallStalled):
            generate_reply(
                _settings(model="gpt-6-sol"),
                messages=[{"role": "user", "content": "hi"}],
                append_utc=False,
                context_meta={"wake_seconds_left": 600.0, "max_retries": 1},
                on_usage=usage_seen.append,
            )
        assert (len(attempts), usage_seen[-1]["failure_kind"]) == (1, "stall"), silent.__name__


def test_only_rate_limits_server_errors_and_pre_response_drops_are_retried() -> None:
    import httpx
    import openai

    request = httpx.Request("POST", "https://test.openai.azure.com/openai/v1")

    def caused(outer, inner):
        outer.__cause__ = inner
        return outer

    cases = [
        (_status_error(400), "request"),
        (_status_error(404), "request"),
        (_status_error(408), "request"),
        (_status_error(409), "request"),
        (_status_error(429, {"retry-after": "2"}), "request"),
        (_status_error(429, {"retry-after": "60"}), "request"),
        (_status_error(500), "request"),
        (_status_error(503, {"retry-after": "3"}), "request"),
        (
            caused(
                openai.APIConnectionError(request=request),
                httpx.RemoteProtocolError("Server disconnected without sending a response."),
            ),
            "request",
        ),
        (
            caused(
                openai.APITimeoutError(request=request),
                httpx.ConnectTimeout("timed out", request=request),
            ),
            "request",
        ),
        (
            caused(
                openai.APITimeoutError(request=request),
                httpx.ReadTimeout("timed out", request=request),
            ),
            "request",
        ),
        (httpx.ReadTimeout("timed out", request=request), "stream"),
        (httpx.RemoteProtocolError("peer closed connection"), "stream"),
    ]

    assert [_classify_failure(exc, phase=phase) for exc, phase in cases] == [
        ("client_4xx", 400, None),
        ("client_4xx", 404, None),
        ("client_4xx", 408, None),
        ("client_4xx", 409, None),
        ("rate_limited", 429, 2.0),
        ("rate_limited", 429, None),
        ("server_5xx", 500, 1.0),
        ("server_5xx", 503, 3.0),
        ("connection", None, 1.0),
        ("connection", None, 1.0),
        ("stall", None, None),
        ("stall", None, None),
        ("stream_dropped", None, None),
    ]


def test_a_retry_before_a_failed_call_was_never_charged_to_the_wake_budget(monkeypatch) -> None:
    """A call that was retried and still failed reported no retries, so the
    wake's call budget never counted the extra provider call."""
    import openai

    import core.llm as llm

    monkeypatch.setattr("core.telemetry.record_llm_invoke", lambda **_k: None)
    monkeypatch.setattr(llm, "_retry_sleep", lambda _s: None)
    monkeypatch.setattr(llm, "_monotonic", lambda: 1_000.0)
    usage_seen: list[dict] = []

    def create(**_kwargs):
        raise _status_error(503)

    _patch_foundry(monkeypatch, create)
    with pytest.raises(openai.APIStatusError):
        generate_reply(
            _settings(model="gpt-6-sol"),
            messages=[{"role": "user", "content": "hi"}],
            append_utc=False,
            context_meta={"wake_seconds_left": 600.0, "max_retries": 1},
            on_usage=usage_seen.append,
        )

    assert (
        usage_seen[-1]["retries"],
        usage_seen[-1]["retry_errors"],
        usage_seen[-1]["failure_kind"],
    ) == (1, ["APIStatusError"], "server_5xx")


def test_every_caller_counts_a_served_model_mismatch_once(monkeypatch) -> None:
    """In core.llm, so chat and voice alert on a repointed deployment too."""
    counted: list[str] = []
    monkeypatch.setattr("core.telemetry.incr", lambda stat, amount=1: counted.append(stat) or 1)
    _flag_served_model("gpt-6-sol", "gpt-6-sol-mini", {"loop_step": "decision"})
    _flag_served_model("gpt-6-sol", "gpt-6-sol-2026-09-22", {})
    _flag_served_model("gpt-6-sol", "", {})
    _flag_served_model("fw-x", "accounts/fireworks/models/x", {})
    assert counted == ["llm_model_mismatch"]
