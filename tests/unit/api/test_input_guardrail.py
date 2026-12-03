"""Chat API input guardrail: allow, deny, fail-open.

``chat.guardrails.turn_classifier`` shares this file as the package's sibling:
the merged call that also plans a Brainstorm turn's tools.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import MagicMock

import api.deps as deps
from chat.brainstorm.working_set import MarketRef, WorkingSet
from chat.guardrails import turn_classifier
from chat.guardrails.input_guardrail import run_input_guardrail
from chat.guardrails.schemas import PlannedToolCall
import chat.guardrails.input_guardrail as input_guardrail_module


def _guardrail_payload(*, allowed: bool, category: str) -> dict[str, object]:
    return {
        "allowed": allowed,
        "category": category,
        "subcategory": None,
        "recommended_tools": [],
        "confidence": 0.96,
        "reason": "test classification",
    }


def _script_guardrail(monkeypatch, response: dict[str, object] | Exception) -> list[dict]:
    """``generate_reply`` answering the guardrail; the settings it got are recorded too."""
    sent: list[dict] = []

    def generate_reply(settings, **kwargs):
        sent.append({"settings": settings, **kwargs})
        if isinstance(response, Exception):
            raise response
        return json.dumps(response)

    monkeypatch.setattr(input_guardrail_module, "generate_reply", generate_reply)
    monkeypatch.setenv("AZURE_AI_FOUNDRY_API_KEY", "test-foundry-key")
    monkeypatch.setenv(
        "AZURE_AI_FOUNDRY_ENDPOINT", "https://test.services.ai.azure.com/openai/v1/"
    )
    return sent


def test_startup_does_not_recreate_clients_imported_by_routes(monkeypatch) -> None:
    """Configured startup keeps the client objects router modules imported."""
    memory_client = object()
    monkeypatch.setattr(deps, "config_status", SimpleNamespace(ready=True))
    monkeypatch.setattr(deps, "zep", memory_client)
    monkeypatch.setattr(
        deps,
        "build_client",
        MagicMock(side_effect=AssertionError("startup recreated the memory client")),
    )

    deps.initialize_graph_clients()

    assert deps.zep is memory_client


def test_in_scope_question_is_allowed(monkeypatch) -> None:
    _script_guardrail(monkeypatch, _guardrail_payload(allowed=True, category="crypto"))
    result = asyncio.run(run_input_guardrail("What is driving BTC flows today?"))
    assert result.allowed is True
    assert result.category == "crypto"


def test_out_of_scope_question_is_denied(monkeypatch) -> None:
    _script_guardrail(monkeypatch, _guardrail_payload(allowed=False, category="out_of_scope"))
    result = asyncio.run(run_input_guardrail("Give me a lasagna recipe."))
    assert result.allowed is False
    assert result.category == "out_of_scope"


def test_guardrail_classifies_on_foundry_luna_deployment(monkeypatch) -> None:
    sent = _script_guardrail(monkeypatch, _guardrail_payload(allowed=True, category="crypto"))
    asyncio.run(run_input_guardrail("What is driving BTC flows today?"))
    (request,) = sent
    settings = request["settings"]
    assert (settings.model, settings.azure_api_key, settings.azure_endpoint) == (
        "gpt-6-luna",
        "test-foundry-key",
        "https://test.services.ai.azure.com/openai/v1",
    )
    assert "temperature" not in request


def test_missing_foundry_credentials_fail_open_without_public_openai(monkeypatch) -> None:
    sent = _script_guardrail(
        monkeypatch, _guardrail_payload(allowed=False, category="out_of_scope")
    )
    monkeypatch.delenv("AZURE_AI_FOUNDRY_ENDPOINT")
    monkeypatch.setenv("LLM_API_KEY", "sk-public-openai")
    result = asyncio.run(run_input_guardrail("Give me a lasagna recipe."))
    assert result.reason == "guardrail_unavailable"
    assert sent == []


def test_openai_failure_fails_open(monkeypatch) -> None:
    _script_guardrail(monkeypatch, RuntimeError("network down"))
    result = asyncio.run(run_input_guardrail("Give me BTC market context."))
    assert result.allowed is True
    assert result.category == "unknown"
    assert result.reason == "guardrail_unavailable"


# ---------------------------------------------------------------------------
# Merged turn classifier: the guardrail verdict and the tool plan in one call.
# ---------------------------------------------------------------------------
_CID = "0x" + "a" * 64


@dataclass(frozen=True)
class _Settings:
    """Only what the classifier reads, and ``replace`` works on it."""

    model: str = "gpt-6-sol"


_SETTINGS = _Settings()


def _classified(**overrides: object) -> str:
    payload: dict[str, object] = {
        **_guardrail_payload(allowed=True, category="prediction_markets"),
        "tool_calls": [
            {"tool": "get_smart_money_context", "arguments_json": json.dumps({"condition_id": _CID})}
        ],
        "subjects": ["strait of hormuz shipping"],
        "thesis_signal": False,
    }
    payload.update(overrides)
    return json.dumps(payload)


def _script_classifier(monkeypatch, response: str | Exception) -> list[dict]:
    """``generate_reply`` answering the classifier; the settings it got are recorded too."""
    sent: list[dict] = []

    def generate_reply(settings, **kwargs):
        sent.append({"model": settings.model, **kwargs})
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(turn_classifier, "generate_reply", generate_reply)
    monkeypatch.setattr(
        turn_classifier,
        "configured_brainstorm_tools",
        lambda: ("get_smart_money_context", "search_news_advanced", "find_markets"),
    )
    return sent


def _classify(**kwargs: object):
    return asyncio.run(
        turn_classifier.classify_brainstorm_turn(_SETTINGS, "what's the smart money on it?", **kwargs)
    )


def test_the_turn_classification_schema_is_strict() -> None:
    """Strict structured output refuses a schema with an optional field or an
    open object, and then every turn would fail open."""
    schema = turn_classifier.response_format()["json_schema"]
    assert schema["strict"] is True
    objects = [schema["schema"], *schema["schema"].get("$defs", {}).values()]
    for obj in objects:
        assert obj["additionalProperties"] is False, obj.get("title")
        assert set(obj["required"]) == set(obj["properties"]), obj.get("title")


def test_planned_calls_keep_only_catalog_tools_with_object_arguments() -> None:
    raw = [
        PlannedToolCall(tool="get_wallet_overview", arguments_json="{}"),
        PlannedToolCall(tool="find_markets", arguments_json="not json"),
        PlannedToolCall(tool="find_markets", arguments_json='["hormuz"]'),
        *(PlannedToolCall(tool="find_markets", arguments_json=json.dumps({"query": q})) for q in "abcd"),
    ]
    assert turn_classifier.parse_tool_calls(raw, {"find_markets"}) == [
        {"tool": "find_markets", "arguments": {"query": q}} for q in "abc"
    ]


def test_the_classifier_cache_key_is_one_of_four_shards_stable_per_user() -> None:
    keys = {turn_classifier.cache_key(f"sb-user-{i}") for i in range(64)}
    assert keys == {f"brainstorm:classifier:{shard}" for shard in range(4)}
    assert turn_classifier.cache_key("sb-user-7") == turn_classifier.cache_key("sb-user-7")


def test_the_classifier_sends_its_fixed_prompt_as_one_cached_block(monkeypatch) -> None:
    sent = _script_classifier(monkeypatch, _classified())
    result = _classify(
        prior_assistant_turn="Hormuz reopening is priced at 34%.",
        working_set=WorkingSet(markets=(MarketRef(_CID, "Will Hormuz reopen by June 30?"),)),
        cache_scope="sb-user-7",
    )
    (request,) = sent
    assert request["model"] == turn_classifier.CLASSIFIER_MODEL == "gpt-6-luna"
    assert request["system_blocks"] == [
        {"text": request["system_prompt"], "cache": True, "role": "brainstorm_classifier"}
    ]
    assert request["prompt_cache"] is True
    assert request["prompt_cache_key"] == turn_classifier.cache_key("sb-user-7")
    assert request["append_utc"] is False
    content = request["messages"][0]["content"]
    assert _CID in content and "Hormuz reopening is priced at 34%." in content
    assert result.guardrail.allowed is True
    assert result.tool_calls == [
        {"tool": "get_smart_money_context", "arguments": {"condition_id": _CID}}
    ]
    assert result.subjects == ("strait of hormuz shipping",)
    assert result.thesis_signal is False


def test_a_failed_classifier_lets_the_turn_through_and_plans_nothing(monkeypatch) -> None:
    """Safety fails open as the guardrail always has; ``[]``, not ``None``,
    so the router's families run through the adapters, not a second planner."""
    _script_classifier(monkeypatch, RuntimeError("foundry down"))
    result = _classify()
    assert (result.guardrail.allowed, result.guardrail.reason) == (True, "guardrail_unavailable")
    assert result.tool_calls == []
    assert result.thesis_signal is None


def test_a_blocked_turn_plans_no_tools(monkeypatch) -> None:
    _script_classifier(
        monkeypatch,
        _classified(**_guardrail_payload(allowed=False, category="out_of_scope"), thesis_signal=True),
    )
    result = _classify()
    assert result.guardrail.allowed is False
    assert (result.tool_calls, result.thesis_signal) == ([], False)
