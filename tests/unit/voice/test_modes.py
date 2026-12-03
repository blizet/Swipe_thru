"""Voice mode registry and per-mode runtime configuration."""
from __future__ import annotations

import pytest

from chat.voice import mode_strategies
from chat.voice import voice_agent
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.tts import DeepgramTTSService


def test_registry_has_exactly_the_two_voice_modes() -> None:
    assert set(mode_strategies.MODE_STRATEGIES) == {"brainstorm", "shape"}


def test_cartesia_legacy_model_uuid_selects_voice_with_deepgram_backup(monkeypatch) -> None:
    voice_id = "db6b0ed5-d5d3-463d-ae85-518a07d3c2b4"
    monkeypatch.setenv("CARTESIA_API_KEY", "fake-cartesia")
    monkeypatch.setenv("CARTESIA_MODEL", voice_id)
    monkeypatch.delenv("CARTESIA_VOICE_ID", raising=False)
    monkeypatch.delenv("CARTESIA_TTS_MODEL", raising=False)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "fake-deepgram")

    tts, services, switcher = voice_agent._build_tts()

    assert tts is switcher
    assert isinstance(services[0], CartesiaTTSService)
    assert services[0]._settings.voice == voice_id
    assert services[0]._settings.model == "sonic-3.5"
    assert isinstance(services[1], DeepgramTTSService)
    assert switcher.strategy.active_service is services[0]


def test_missing_cartesia_key_uses_deepgram_without_switcher(monkeypatch) -> None:
    monkeypatch.delenv("CARTESIA_API_KEY", raising=False)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "fake-deepgram")

    tts, services, switcher = voice_agent._build_tts()

    assert switcher is None
    assert services == [tts]
    assert isinstance(tts, DeepgramTTSService)


def test_shape_strategy_is_the_only_zep_writer() -> None:
    writers = [s.name for s in mode_strategies.MODE_STRATEGIES.values() if s.zep_write_enabled]
    assert writers == ["shape"]


def test_get_mode_strategy_falls_back_to_brainstorm_for_unknown_mode() -> None:
    assert mode_strategies.get_mode_strategy("bogus") is mode_strategies.BRAINSTORM_STRATEGY


def test_normalize_voice_mode_maps_legacy_and_unknown_names() -> None:
    assert voice_agent.normalize_voice_mode("wallets") == "brainstorm"
    assert voice_agent.normalize_voice_mode("tools") == "brainstorm"
    assert voice_agent.normalize_voice_mode("training") == "shape"
    assert voice_agent.normalize_voice_mode("discussion") == "brainstorm"
    assert voice_agent.normalize_voice_mode("shape") == "shape"
    assert voice_agent.normalize_voice_mode("brainstorm") == "brainstorm"
    assert voice_agent.normalize_voice_mode("nonsense") == "brainstorm"
    assert voice_agent.normalize_voice_mode(None) == "brainstorm"


def test_brainstorm_and_shape_have_history_and_token_budgets() -> None:
    assert mode_strategies.BRAINSTORM_STRATEGY.history_trim is not None
    assert mode_strategies.SHAPE_STRATEGY.history_trim is not None
    assert mode_strategies.BRAINSTORM_STRATEGY.max_tokens == mode_strategies.DISCUSSION_MAX_TOKENS
    assert mode_strategies.SHAPE_STRATEGY.max_tokens == mode_strategies.SHAPE_MAX_TOKENS


def test_build_llm_applies_the_mode_token_budget_for_non_reasoning_openai_models(monkeypatch) -> None:
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("VOICE_AI_MODEL", "gpt-4o")

    brainstorm_llm = voice_agent._build_llm("brainstorm")
    assert brainstorm_llm._settings.max_tokens == mode_strategies.DISCUSSION_MAX_TOKENS
    shape_llm = voice_agent._build_llm("shape")
    assert shape_llm._settings.max_tokens == mode_strategies.SHAPE_MAX_TOKENS


def test_build_llm_uses_max_completion_tokens_for_reasoning_class_openai_models(monkeypatch) -> None:
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("VOICE_AI_MODEL", "gpt-5")

    from openai import NOT_GIVEN

    brainstorm_llm = voice_agent._build_llm("brainstorm")
    assert brainstorm_llm._settings.max_tokens is NOT_GIVEN
    assert (
        brainstorm_llm._settings.max_completion_tokens
        == mode_strategies.DISCUSSION_REASONING_MAX_TOKENS
    )
    assert brainstorm_llm._settings.temperature is NOT_GIVEN
    assert brainstorm_llm._settings.extra.get("reasoning_effort") == "minimal"


def test_default_voice_llm_is_foundry_sol_with_gpt6_request_params(monkeypatch) -> None:
    monkeypatch.delenv("VOICE_AI_MODEL", raising=False)
    monkeypatch.delenv("VOICE_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("VOICE_LLM_REASONING_EFFORT", raising=False)
    monkeypatch.setenv("AZURE_AI_FOUNDRY_API_KEY", "test-foundry-key")
    monkeypatch.setenv(
        "AZURE_AI_FOUNDRY_ENDPOINT", "https://test.services.ai.azure.com/openai/v1/"
    )

    from openai import NOT_GIVEN

    llm = voice_agent._build_llm("brainstorm")
    assert str(llm._client.base_url) == "https://test.services.ai.azure.com/openai/v1/"
    assert llm._client.api_key == "test-foundry-key"
    assert llm._settings.model == "gpt-6-sol"
    assert llm._settings.temperature is NOT_GIVEN
    assert llm._settings.max_tokens is NOT_GIVEN
    assert llm._settings.extra.get("reasoning_effort") == "low"


def test_build_llm_without_foundry_endpoint_raises_instead_of_using_public_openai(
    monkeypatch,
) -> None:
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "openai")
    monkeypatch.delenv("AZURE_AI_FOUNDRY_ENDPOINT")
    with pytest.raises(RuntimeError):
        voice_agent._build_llm("brainstorm")


def test_only_brainstorm_mode_needs_tool_grounding() -> None:
    assert mode_strategies.BRAINSTORM_STRATEGY.needs_brainstorm_tool_grounding is True
    assert mode_strategies.SHAPE_STRATEGY.needs_brainstorm_tool_grounding is False


def test_only_brainstorm_mode_needs_thesis_save() -> None:
    assert mode_strategies.BRAINSTORM_STRATEGY.needs_thesis_save is True
    assert mode_strategies.SHAPE_STRATEGY.needs_thesis_save is False


def test_gpt6_sol_with_graph_tool_is_not_sent_a_refused_reasoning_effort(monkeypatch) -> None:
    monkeypatch.setenv("VOICE_AI_MODEL", "gpt-6-sol")
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "openai")
    monkeypatch.delenv("VOICE_LLM_REASONING_EFFORT", raising=False)

    # The same mapping _build_llm applies, with the tool flag it derives from the mode.
    shape = voice_agent._voice_llm_settings(
        "shape", has_function_tools=mode_strategies.SHAPE_STRATEGY.needs_graph_query_tool
    )
    brainstorm = voice_agent._voice_llm_settings(
        "brainstorm",
        has_function_tools=mode_strategies.BRAINSTORM_STRATEGY.needs_graph_query_tool,
    )

    assert shape["extra"]["reasoning_effort"] == "none"
    assert brainstorm["extra"]["reasoning_effort"] == "low"
    assert shape["model"] == brainstorm["model"] == "gpt-6-sol"


@pytest.mark.asyncio
async def test_a_flux_turn_is_not_signalled_twice_by_the_user_aggregator(monkeypatch) -> None:
    from pipecat.frames.frames import (
        InterimTranscriptionFrame,
        InterruptionFrame,
        LLMContextFrame,
        TranscriptionFrame,
        UserStartedSpeakingFrame,
        UserStoppedSpeakingFrame,
    )
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.tests.utils import run_test

    monkeypatch.setattr(voice_agent, "VOICE_USE_DEEPGRAM_FLUX", True)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test-key")
    stt = voice_agent._build_stt()
    user, _assistant = LLMContextAggregatorPair(
        LLMContext(messages=[{"role": "system", "content": "sys"}]),
        user_params=LLMUserAggregatorParams(
            vad_analyzer=None, **voice_agent._user_turn_strategies(stt)
        ),
    )

    down, _up = await run_test(
        user,
        frames_to_send=[
            UserStartedSpeakingFrame(),
            InterimTranscriptionFrame("can you", "u", "t"),
            TranscriptionFrame("can you hear me", "u", "t", finalized=True),
            UserStoppedSpeakingFrame(),
        ],
    )

    kinds = [type(f) for f in down]
    assert kinds.count(UserStartedSpeakingFrame) == 1
    assert kinds.count(UserStoppedSpeakingFrame) == 1
    assert InterruptionFrame not in kinds
    assert LLMContextFrame in kinds
