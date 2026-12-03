"""Pipecat voice agent for the Conduence assistant.

Embedded use (single-port server):
    server.py accepts WebSocket connections on /ws/voice and calls start_voice_session().
    Voice runs on the same port as the chat UI.

Default voice stack:  Deepgram Flux STT → Foundry LLM (gpt-6-sol) → Cartesia TTS,
with Deepgram TTS as the in-call fallback.
Uses the same AZURE_AI_FOUNDRY_API_KEY / AZURE_AI_FOUNDRY_ENDPOINT as text chat;
VOICE_AI_MODEL is a deployment name on that resource. Only the answer model is
gpt-6-sol: the guardrail, turn classifier, formatter and summarizer keep their
own models. VOICE_LLM_PROVIDER=gemini opts out of Foundry and uses Google with
LLM_API_KEY.

Every turn is traced by ``chat.voice.turn_trace`` into the session's
content-free JSONL log; hold-line audio is kept apart from the answer.

Shape voice turns write to the same activated library graph as text
chat (via that graph's Zep user + memory thread). Brainstorm voice is read-only
except explicit thesis-save.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID, uuid4
from types import SimpleNamespace

from dotenv import load_dotenv
from fastapi import WebSocket
from loguru import logger

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    LLMUpdateSettingsFrame,
    ManuallySwitchServiceFrame,
    MetricsFrame,
    OutputAudioRawFrame,
    OutputTransportMessageUrgentFrame,
    StartFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.service_switcher import ServiceSwitcher, ServiceSwitcherStrategyFailover
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.processors.frameworks.rtvi import RTVIServerMessageFrame
from pipecat.runner.types import RunnerArguments
from pipecat.serializers.protobuf import ProtobufFrameSerializer
from pipecat.services.ai_service import AIService
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.deepgram.tts import DeepgramTTSService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.base_transport import BaseTransport
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pipecat.workers.runner import WorkerRunner

from chat.guest_access import GUEST_USER_PREFIX
from chat.mode import BRAINSTORM_MODE, normalize_chat_mode
from chat.voice.mode_strategies import MODE_STRATEGIES, get_mode_strategy
from chat.voice.session_log import VoiceSessionLog
from chat.voice.turn_trace import SessionDimensions, VoiceTurnTrace, user_ref
from core.config import infer_provider_from_model
from core.llm import (
    DISCUSSION_MAX_TOKENS,
    DISCUSSION_REASONING_MAX_TOKENS,
    DISCUSSION_WITH_TOOLS_MAX_TOKENS,
    DISCUSSION_WITH_TOOLS_REASONING_MAX_TOKENS,
)
from formatting.prose import WRITING_STYLE_NO_DASHES
from core.utc_clock import append_utc_time_context
from chat.brainstorm.ui_payload import brainstorm_ui_payload

load_dotenv(override=True)

# ── Zep client for voice memory sync ──────────────────────────────────────────
_voice_zep      = None
_voice_settings = None

try:
    from core.config import load_settings_status
    from graph.zep_client import build_client
    _cfg = load_settings_status()
    _voice_settings = _cfg.settings
    if _cfg.ready:
        _voice_zep      = build_client(_cfg.settings)
        logger.info("Voice Zep client initialised — Shape voice turns can update the graph")
except Exception as _e:
    logger.warning(f"Voice Zep client unavailable ({_e}); graph won't update from voice")

def _env_flag(name: str, *, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


# Voice Brainstorm prepares each turn with text chat's own
# `prepare_discussion_turn` (market lookups, wallets, news, X, smart money,
# focused graph search). Turning the flag off leaves only graph context.
VOICE_DISCUSSION_TOOLS_ENABLED = _env_flag("VOICE_DISCUSSION_TOOLS_ENABLED", default=True)
# A safety cap only: each stage has its own, shorter deadline (PrepDeadlines),
# so one slow provider drops out instead of holding the whole turn.
VOICE_DISCUSSION_TOOLS_TIMEOUT_SECS = float(os.getenv("VOICE_DISCUSSION_TOOLS_TIMEOUT_SECS", "10"))
# auto: search-only turns (news, web, X) skip the planner LLM call and run the
# adapters directly; market and smart-money turns keep it. always | never.
VOICE_TOOL_PLANNER = (os.getenv("VOICE_TOOL_PLANNER", "auto").strip().lower() or "auto")
# Live data a follow-up may lean on without fetching again.
VOICE_EVIDENCE_FRESH_SECS = float(os.getenv("VOICE_EVIDENCE_FRESH_SECS", "120"))
# After this long without live data, say a short hold line so the call is not silent.
VOICE_TOOL_HOLD_AFTER_SECS = float(os.getenv("VOICE_TOOL_HOLD_AFTER_SECS", "1.5"))
VOICE_TOOL_HOLD_LINE = os.getenv("VOICE_TOOL_HOLD_LINE", "One moment, pulling live data.").strip()
# spoken: VOICE_TOOL_HOLD_LINE. short: "One moment." off: no hold line.
# preempt: spoken, but queued hold audio is cut the moment the answer's audio
# arrives instead of the answer waiting behind it.
VOICE_HOLD_POLICY = (os.getenv("VOICE_HOLD_POLICY", "spoken").strip().lower() or "spoken")
_SHORT_HOLD_LINE = "One moment."

# Kill switch for the text-chat input scope guardrail in voice (Brainstorm and
# Shape only — Polymarket/tools skips it in text chat too, see
# server._should_skip_input_guardrail).
VOICE_INPUT_GUARDRAIL_ENABLED = _env_flag("VOICE_INPUT_GUARDRAIL_ENABLED", default=True)

# Deepgram Flux owns turn detection, avoiding the separate STT/VAD hand-off
# used by Nova. Set VOICE_USE_DEEPGRAM_FLUX=0 only when reverting to Nova.
VOICE_USE_DEEPGRAM_FLUX = _env_flag("VOICE_USE_DEEPGRAM_FLUX", default=True)

_VOICE_MODES = set(MODE_STRATEGIES)
_VOICE_STYLE_INSTRUCTION = f"""\
Voice delivery:
- Speak naturally and briefly because your replies are read aloud.
- Avoid emojis, bullet lists, and one long undifferentiated paragraph.
- Keep the same formatting conventions as text chat for this mode: short
  paragraphs and bold inline labels where they help scanning. Do not invent
  a separate heading scheme for voice.
- {WRITING_STYLE_NO_DASHES}
"""

_DEFAULT_STT_KEYTERMS = (
    "Polymarket",
    "Predexon",
    "Conduence",
    "thesis",
    "invalidation",
    "smart money",
    "condition id",
)


def _stt_keyterms() -> list[str]:
    raw = os.getenv("DEEPGRAM_KEYTERMS", "").strip()
    if raw:
        return [part.strip() for part in raw.split(",") if part.strip()]
    return list(_DEFAULT_STT_KEYTERMS)


def _bounded_voice_float(
    name: str,
    *,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    """Read a bounded voice setting without disabling STT on a bad env value."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("[Voice] {}={!r} is invalid; using {}", name, raw, default)
        return default
    if minimum <= value <= maximum:
        return value
    logger.warning(
        "[Voice] {}={} is outside [{}, {}]; using {}",
        name,
        value,
        minimum,
        maximum,
        default,
    )
    return default


def _bounded_voice_int(
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    """Read a bounded integer voice setting without failing pipeline startup."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("[Voice] {}={!r} is invalid; using {}", name, raw, default)
        return default
    if minimum <= value <= maximum:
        return value
    logger.warning(
        "[Voice] {}={} is outside [{}, {}]; using {}",
        name,
        value,
        minimum,
        maximum,
        default,
    )
    return default


def normalize_voice_mode(mode: str | None) -> str:
    """Map UI and legacy mode names to canonical voice modes."""
    normalized = normalize_chat_mode(mode)
    return normalized if normalized in _VOICE_MODES else BRAINSTORM_MODE


def build_voice_system_prompt(
    mode: str | None,
    graph_context: str | None = None,
    latest_user_text: str | None = None,
) -> str:
    """Return the chat-mode prompt with voice delivery constraints layered on."""
    mode = normalize_voice_mode(mode)
    strategy = get_mode_strategy(mode)
    base_prompt = strategy.build_prompt(graph_context, latest_user_text)

    return append_utc_time_context(
        f"{base_prompt.strip()}\n\n{_VOICE_STYLE_INSTRUCTION.strip()}"
    )


_vad_analyzer: SileroVADAnalyzer | None = None


def _get_vad_analyzer() -> SileroVADAnalyzer:
    """Load Silero VAD once per process (ONNX model is expensive to init)."""
    global _vad_analyzer
    if _vad_analyzer is None:
        # Slightly snappier end-of-turn than defaults while staying stable.
        _vad_analyzer = SileroVADAnalyzer(
            params=VADParams(
                confidence=0.6,
                start_secs=0.15,
                stop_secs=0.18,
                min_volume=0.5,
            )
        )
    return _vad_analyzer


def _prime_start_frame() -> StartFrame:
    return StartFrame(
        audio_in_sample_rate=16000,
        audio_out_sample_rate=24000,
        enable_metrics=True,
        enable_usage_metrics=True,
    )


class _PrimedDeepgramSTT(DeepgramSTTService):
    """Deepgram STT that can be pre-connected before the pipeline StartFrame."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._connect_primed = False

    async def start(self, frame: StartFrame) -> None:
        if self._connect_primed:
            await AIService.start(self, frame)
            return
        await super().start(frame)
        self._connect_primed = True


class _PrimedDeepgramTTS(DeepgramTTSService):
    """Deepgram TTS that can be pre-connected before the pipeline StartFrame."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._connect_primed = False

    async def start(self, frame: StartFrame) -> None:
        if self._connect_primed:
            await AIService.start(self, frame)
            return
        await super().start(frame)
        self._connect_primed = True


_FIRST_CLAUSE_MIN_WORDS = 8
_FIRST_CLAUSE_MAX_WORDS = 25
_CLAUSE_BOUNDARY_RE = re.compile(r"[,;:\u2014](?=\s)")


def _first_clause_cut(text: str) -> int | None:
    """Where a response's first spoken segment may end before its sentence does:
    the first clause boundary after enough words, or a word boundary once the
    segment is long. ``None`` keeps waiting for the sentence."""
    if len(text.split()) < _FIRST_CLAUSE_MIN_WORDS:
        return None
    for match in _CLAUSE_BOUNDARY_RE.finditer(text):
        if len(text[: match.end()].split()) >= _FIRST_CLAUSE_MIN_WORDS:
            return match.end()
    if len(text.split()) >= _FIRST_CLAUSE_MAX_WORDS and text[-1:].isspace():
        return len(text)
    return None


def _first_clause_aggregator(aggregation_type):  # noqa: ANN001
    """Sentence aggregation, except each response's first segment may end at a
    clause, so speech starts before a long first sentence has finished
    streaming. Keeps Cartesia's ``<spell>`` tag handling."""
    from pipecat.utils.text.base_text_aggregator import Aggregation, AggregationType
    from pipecat.utils.text.skip_tags_aggregator import SkipTagsAggregator

    class _FirstClauseAggregator(SkipTagsAggregator):
        def __init__(self) -> None:
            super().__init__([("<spell>", "</spell>")], aggregation_type=aggregation_type)
            self._first_done = False

        async def aggregate(self, text: str):
            emitted = False
            async for aggregation in super().aggregate(text):
                emitted = True
                self._first_done = True
                yield aggregation
            if emitted or self._first_done or self._current_tag:
                return
            if self._aggregation_type != AggregationType.SENTENCE:
                return
            cut = _first_clause_cut(self._text)
            if cut:
                head, self._text = self._text[:cut], self._text[cut:]
                self._first_done = True
                yield Aggregation(text=head, type=AggregationType.SENTENCE)

        async def flush(self):
            self._first_done = False
            return await super().flush()

        async def handle_interruption(self):
            self._first_done = False
            await super().handle_interruption()

        async def reset(self):
            self._first_done = False
            await super().reset()

    return _FirstClauseAggregator()


class _PrimedCartesiaTTS(CartesiaTTSService):
    """Cartesia TTS with an early connection and switcher-visible errors."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._connect_primed = False
        if os.getenv("VOICE_TTS_FIRST_SEGMENT", "").strip().lower() == "clause":
            self._text_aggregator = _first_clause_aggregator(self._text_aggregation_mode)

    async def start(self, frame: StartFrame) -> None:
        if self._connect_primed:
            await AIService.start(self, frame)
            return
        await super().start(frame)
        self._connect_primed = True

    async def run_tts(self, text: str, context_id: str):
        async for frame in super().run_tts(text, context_id):
            if isinstance(frame, ErrorFrame) and frame.processor is None:
                frame.processor = self
            yield frame


def _build_stt() -> DeepgramSTTService:
    keyterms = _stt_keyterms()
    if VOICE_USE_DEEPGRAM_FLUX:
        try:
            from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService

            logger.info(
                "[Voice] using Deepgram Flux STT (model-integrated end-of-turn)"
            )
            flux_settings: dict = {
                # Keep Flux independent of DEEPGRAM_MODEL so a Nova rollback
                # does not accidentally send nova-3-general to Flux's v2 API.
                "model": os.getenv("DEEPGRAM_FLUX_MODEL", "flux-general-en").strip()
                or "flux-general-en",
                "keyterm": keyterms,
                "eot_threshold": _bounded_voice_float(
                    "DEEPGRAM_EOT_THRESHOLD",
                    default=0.7,
                    minimum=0.5,
                    maximum=1.0,
                ),
                # The provider default is 5 s. A shorter backstop cuts the
                # long-tail pause without making ordinary turns interruptive.
                "eot_timeout_ms": _bounded_voice_int(
                    "DEEPGRAM_EOT_TIMEOUT_MS",
                    default=3500,
                    minimum=500,
                    maximum=60000,
                ),
            }
            traced = _traced_flux_class()
            return traced(
                api_key=os.environ["DEEPGRAM_API_KEY"],
                settings=DeepgramFluxSTTService.Settings(**flux_settings),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[Voice] Deepgram Flux STT unavailable (%s); falling back to nova-3",
                exc,
            )

    return _PrimedDeepgramSTT(
        api_key=os.environ["DEEPGRAM_API_KEY"],
        settings=DeepgramSTTService.Settings(
            model=os.getenv("DEEPGRAM_MODEL", "nova-3-general"),
            language=os.getenv("DEEPGRAM_LANGUAGE", "en"),
            punctuate=True,
            smart_format=True,
            interim_results=True,
            keyterm=keyterms,
        ),
    )


def _openai_uses_default_temperature_only(model: str) -> bool:
    """Reasoning-class OpenAI chat models reject non-default temperature."""
    return model.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6"))


VOICE_DEFAULT_MODEL = "gpt-6-sol"


def _voice_model() -> str:
    """The voice answer model, a Foundry deployment name. No silent fallback:
    a missing deployment fails the request instead of answering with another
    model."""
    return os.getenv("VOICE_AI_MODEL", VOICE_DEFAULT_MODEL).strip() or VOICE_DEFAULT_MODEL


def _voice_llm_provider() -> str:
    explicit = os.getenv("VOICE_LLM_PROVIDER", "").strip().lower()
    if explicit:
        return explicit
    return infer_provider_from_model(_voice_model())


def _voice_reasoning_effort(mode: str) -> str:
    """Match text chat's minimal/low effort for voice latency."""
    explicit = os.getenv("VOICE_LLM_REASONING_EFFORT", "").strip().lower()
    if explicit:
        return explicit
    # Brainstorm/tools prefer minimal; Shape teach/recall stays short too.
    return "minimal"


def _voice_reasoning_params(model: str, effort: str, *, has_function_tools: bool) -> str:
    """The effort this model accepts. Pipecat does not retry a refused request
    the way core/llm.py does, so the refusal has to be avoided up front.

    gpt-6 has no "minimal". gpt-6-sol on chat completions takes function tools
    only with "none" (core/llm.py ``_refuses_tools_with_reasoning``), which is
    what voice Shape's query_graph tool needs.
    """
    if model.startswith("gpt-6") and effort == "minimal":
        effort = "low"
    if has_function_tools and model.startswith("gpt-6-sol"):
        effort = "none"
    return effort


def _voice_llm_settings(
    mode: str, *, with_tools: bool = False, has_function_tools: bool = False
) -> dict:
    """The OpenAI-compatible settings for one turn: model, budget, effort.

    Pure, so a turn's budget can be applied and later restored through an
    ``LLMUpdateSettingsFrame`` without building another service.
    """
    model = _voice_model()
    voice_mode = normalize_voice_mode(mode)
    strategy = get_mode_strategy(voice_mode)
    max_tokens = strategy.max_tokens
    reasoning_max_tokens = strategy.reasoning_max_tokens
    if with_tools and voice_mode == BRAINSTORM_MODE:
        max_tokens = DISCUSSION_WITH_TOOLS_MAX_TOKENS
        reasoning_max_tokens = DISCUSSION_WITH_TOOLS_REASONING_MAX_TOKENS
    elif max_tokens is None and voice_mode == BRAINSTORM_MODE:
        max_tokens = DISCUSSION_MAX_TOKENS
        reasoning_max_tokens = DISCUSSION_REASONING_MAX_TOKENS

    settings: dict = {"model": model, "system_instruction": None, "extra": {}}
    is_reasoning_model = _openai_uses_default_temperature_only(model)
    if not is_reasoning_model:
        settings["temperature"] = float(os.getenv("VOICE_LLM_TEMPERATURE", "0.4"))
    if max_tokens is not None:
        if is_reasoning_model:
            # o1/o3/o4/gpt-5-class models reject max_tokens; they take
            # max_completion_tokens instead (same split core/llm.py uses).
            settings["max_completion_tokens"] = reasoning_max_tokens or max_tokens
            settings["extra"]["reasoning_effort"] = _voice_reasoning_params(
                model, _voice_reasoning_effort(mode), has_function_tools=has_function_tools
            )
        else:
            settings["max_tokens"] = max_tokens
    return settings


def _build_llm(mode: str, *, with_tools: bool = False, has_function_tools: bool | None = None):
    provider = _voice_llm_provider()
    model = _voice_model()
    strategy = get_mode_strategy(normalize_voice_mode(mode))
    if has_function_tools is None:
        has_function_tools = strategy.needs_graph_query_tool

    max_tokens = strategy.max_tokens
    if with_tools and normalize_voice_mode(mode) == BRAINSTORM_MODE:
        max_tokens = DISCUSSION_WITH_TOOLS_MAX_TOKENS
    elif max_tokens is None and normalize_voice_mode(mode) == BRAINSTORM_MODE:
        max_tokens = DISCUSSION_MAX_TOKENS

    if provider == "openai":
        api_key = (os.environ.get("AZURE_AI_FOUNDRY_API_KEY") or "").strip()
        base_url = (os.environ.get("AZURE_AI_FOUNDRY_ENDPOINT") or "").strip().rstrip("/")
        if not api_key or not base_url:
            # Without both, the OpenAI SDK silently falls back to
            # OPENAI_API_KEY and the public API instead of Foundry.
            raise RuntimeError(
                "Voice LLM needs AZURE_AI_FOUNDRY_API_KEY and AZURE_AI_FOUNDRY_ENDPOINT."
            )
        # ZepContextInjector owns the single system message — avoid duplicating
        # system_instruction here (OpenAI rejects overlapping system blocks).
        settings_kwargs = _voice_llm_settings(
            mode, with_tools=with_tools, has_function_tools=has_function_tools
        )
        return OpenAILLMService(
            api_key=api_key,
            base_url=base_url,
            settings=OpenAILLMService.Settings(**settings_kwargs),
        )

    if provider == "gemini":
        from pipecat.services.google.llm import GoogleLLMService

        settings_kwargs = {
            "model": model,
            "temperature": float(os.getenv("VOICE_LLM_TEMPERATURE", "0.4")),
            "system_instruction": None,
        }
        if max_tokens is not None:
            settings_kwargs["max_tokens"] = max_tokens
        return GoogleLLMService(
            api_key=os.environ["LLM_API_KEY"],
            settings=GoogleLLMService.Settings(**settings_kwargs),
        )

    raise ValueError(
        f"Voice LLM provider '{provider}' is not supported. "
        "Set AI_MODEL / VOICE_AI_MODEL to a gpt-*/o* or gemini-* model, "
        "or set VOICE_LLM_PROVIDER=openai|gemini."
    )


def _build_deepgram_tts() -> _PrimedDeepgramTTS:
    return _PrimedDeepgramTTS(
        api_key=os.environ["DEEPGRAM_API_KEY"],
        settings=DeepgramTTSService.Settings(
            voice=os.getenv("DEEPGRAM_TTS_VOICE", "aura-2-phoebe-en"),
        ),
    )


def _cartesia_text_options() -> dict:
    """Sentence aggregation (Pipecat then sends max_buffer_delay_ms=0) unless
    ``VOICE_TTS_TEXT_AGGREGATION=token``. Token streaming always sends an
    explicit buffer delay: left unset, Cartesia buffers up to 3000 ms."""
    from pipecat.services.tts_service import TextAggregationMode

    if os.getenv("VOICE_TTS_TEXT_AGGREGATION", "").strip().lower() != "token":
        return {}
    return {
        "text_aggregation_mode": TextAggregationMode.TOKEN,
        "max_buffer_delay_ms": _bounded_voice_int(
            "VOICE_TTS_MAX_BUFFER_DELAY_MS", default=50, minimum=0, maximum=5000
        ),
    }


def _build_tts() -> tuple[FrameProcessor, list[FrameProcessor], ServiceSwitcher | None]:
    """Use Cartesia when configured, with Deepgram available in the same call."""
    backup = _build_deepgram_tts()
    api_key = (os.getenv("CARTESIA_API_KEY") or "").strip()
    if not api_key:
        logger.warning("[Voice] CARTESIA_API_KEY absent; using Deepgram TTS")
        return backup, [backup], None

    # The original CARTESIA_MODEL value is a voice UUID. Keep accepting it so
    # existing deployments work while exposing a correctly named setting.
    voice_id = (os.getenv("CARTESIA_VOICE_ID") or os.getenv("CARTESIA_MODEL") or "").strip()
    try:
        UUID(voice_id)
    except (ValueError, AttributeError) as exc:
        raise RuntimeError("CARTESIA_VOICE_ID (or legacy CARTESIA_MODEL) must be a voice UUID") from exc

    primary = _PrimedCartesiaTTS(
        api_key=api_key,
        sample_rate=24000,
        settings=CartesiaTTSService.Settings(
            model=(os.getenv("CARTESIA_TTS_MODEL") or "sonic-3.5").strip(),
            voice=voice_id,
        ),
        **_cartesia_text_options(),
    )
    switcher = ServiceSwitcher(
        services=[primary, backup],
        strategy_type=ServiceSwitcherStrategyFailover,
    )
    return switcher, [primary, backup], switcher


class ZepContextInjector:
    """Refreshes the single system message with the active mode prompt."""

    def __init__(
        self,
        context: LLMContext,
        zep,
        thread_id: str,
        mode: str,
        *,
        zep_user_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        self._context = context
        self._zep = zep
        self._thread_id = thread_id
        self._mode = normalize_voice_mode(mode)
        # Cache is keyed by the library graph's Zep user id (same as text chat).
        # Guests have no graph, so an empty key is allowed and refresh skips it.
        self._zep_user_id = (zep_user_id or "").strip()
        self._tool_context = ""
        self._tool_ui: dict = {}
        self.sizes: dict[str, int] = {}

    @property
    def zep_user_id(self) -> str:
        return self._zep_user_id

    def set_tool_context(self, tool_context: str | None) -> None:
        """Attach a live-data block (e.g. Brainstorm tool grounding) to the next refresh."""
        self._tool_context = (tool_context or "").strip()

    def set_tool_ui(
        self,
        *,
        live_sources: list | None = None,
        tool_usage: list | None = None,
        market_cards: list | None = None,
        markets: list | None = None,
        sort_mode: str | None = None,
        pending_market_selection: dict | None = None,
        wallet: dict | None = None,
        considered_nodes: list | None = None,
        considered_edges: list | None = None,
    ) -> None:
        """Stash Brainstorm UI surfaces for durable persistence after the turn."""
        payload: dict = {}
        if wallet:
            payload["wallet"] = wallet
        if considered_nodes:
            payload["considered_nodes"] = considered_nodes
        if considered_edges:
            payload["considered_edges"] = considered_edges
        if live_sources:
            payload["live_sources"] = live_sources
        if tool_usage:
            payload["tool_usage"] = tool_usage
        if market_cards:
            payload["market_cards"] = market_cards
        if markets:
            payload["markets"] = markets
        if sort_mode:
            payload["sort_mode"] = sort_mode
        if pending_market_selection:
            payload["pending_market_selection"] = pending_market_selection
        self._tool_ui = payload

    def consume_tool_ui(self) -> dict:
        """Return and clear the pending tool UI payload for this turn."""
        payload = dict(self._tool_ui)
        self._tool_ui = {}
        return payload

    def _build_system_content(
        self,
        fresh_ctx: str | None,
        latest_user_text: str | None = None,
    ) -> str:
        base = build_voice_system_prompt(self._mode, fresh_ctx, latest_user_text)
        if self._tool_context:
            return f"{base}\n\n{self._tool_context}"
        return base

    def _find_system_index(self, msgs: list) -> int | None:
        for i, msg in enumerate(msgs):
            if isinstance(msg, dict) and msg.get("role") == "system":
                return i
        return None

    async def refresh(self, latest_user_text: str | None = None) -> None:
        try:
            from graph.session_graph_cache import get_context_block as get_cached_graph_context

            fresh_ctx = (
                get_cached_graph_context(self._zep_user_id) if self._zep_user_id else None
            )
            block = self._build_system_content(fresh_ctx, latest_user_text)
            self.sizes = {
                "graph_context_chars": len(fresh_ctx or ""),
                "tool_context_chars": len(self._tool_context),
            }
            msgs = self._context.messages
            idx = self._find_system_index(msgs)
            if idx is not None:
                msgs[idx] = {"role": "system", "content": block}
                logger.info(
                    "[Voice] {} prompt updated ({} chars context)",
                    self._mode,
                    len(fresh_ctx or ""),
                )
            else:
                msgs.insert(0, {"role": "system", "content": block})
                logger.info(
                    "[Voice] {} prompt injected ({} chars context)",
                    self._mode,
                    len(fresh_ctx or ""),
                )
        except Exception as exc:
            logger.warning("ZepContextInjector.refresh failed: {}", exc)


def _message_text(content) -> str | None:  # noqa: ANN001
    """Extract plain text from an LLMContext message's `content` field."""
    if isinstance(content, str):
        return content.strip() or None
    if isinstance(content, list):
        parts = [
            p.get("text", "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        ]
        return " ".join(parts).strip() or None
    return None


def _latest_user_text(context: LLMContext) -> str | None:
    for msg in reversed(context.messages):
        if msg.get("role") != "user":
            continue
        text = _message_text(msg.get("content", ""))
        if text:
            return text
    return None


def _last_assistant_text(context: LLMContext) -> str | None:
    """The most recent assistant reply before the current (unanswered) user turn."""
    for msg in reversed(context.messages):
        if msg.get("role") != "assistant":
            continue
        text = _message_text(msg.get("content", ""))
        if text:
            return text
    return None


async def _push_synthetic_assistant_reply(
    processor: FrameProcessor, context: LLMContext, reply: str
) -> None:
    """Inject an assistant turn that skipped the LLM (deterministic tool/flow reply).

    The assistant aggregator records it from the spoken text, as it does an
    LLM reply, so it lands in the context once, and only as far as it was
    spoken if the user cuts in. Adding it here as well put it there twice.
    """
    trace = getattr(processor, "_trace", None)
    if trace is not None:
        trace.set_flags(answer_source="synthetic")
    await processor.push_frame(LLMFullResponseStartFrame())
    await processor.push_frame(LLMTextFrame(reply))
    await processor.push_frame(LLMFullResponseEndFrame())


VOICE_GRAPH_QUERY_TIMEOUT_SECS = float(os.getenv("VOICE_GRAPH_QUERY_TIMEOUT_SECS", "6"))


def _shape_graph_tools():
    """Text-chat Shape's query_graph tool, in Pipecat's schema."""
    from pipecat.adapters.schemas.function_schema import FunctionSchema
    from pipecat.adapters.schemas.tools_schema import ToolsSchema

    from chat.shape.agent import QUERY_GRAPH_TOOL

    spec = QUERY_GRAPH_TOOL["function"]
    return ToolsSchema(
        standard_tools=[
            FunctionSchema(
                name=spec["name"],
                description=spec["description"],
                properties=spec["parameters"]["properties"],
                required=list(spec["parameters"]["required"]),
            )
        ]
    )


def _user_turns(context: LLMContext | None) -> int:
    if context is None:
        return 0
    return sum(1 for m in context.messages if m.get("role") == "user")


class ShapeGraphQueryHandler:
    """Answers voice Shape's query_graph calls from the selected memory graph.

    One search per user turn, like text chat's MAX_GRAPH_QUERIES: a second
    call in the same turn tells the model to answer with what it has.
    """

    def __init__(self, zep, graph_user_id: str | None, *, timeout_secs: float) -> None:
        self._zep = zep
        self._graph_user_id = (graph_user_id or "").strip()
        self._timeout_secs = timeout_secs
        self._searched_turn: int | None = None

    async def __call__(self, params) -> None:  # noqa: ANN001
        await params.result_callback(await self.answer(params.arguments, params.context))

    async def answer(self, arguments: dict | None, context: LLMContext | None) -> str:
        from chat.shape.agent import MAX_GRAPH_QUERIES, graph_tool_result, search_graph_for_shape

        turn = _user_turns(context)
        if self._searched_turn == turn and MAX_GRAPH_QUERIES <= 1:
            return "The memory graph was already searched this turn. Answer with what it returned."
        if self._zep is None or not self._graph_user_id:
            return "The memory graph could not be searched just now."
        self._searched_turn = turn

        def query_graph(query: str) -> str:
            return search_graph_for_shape(self._zep, self._graph_user_id, query)

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(graph_tool_result, arguments, query_graph),
                timeout=self._timeout_secs,
            )
        except asyncio.TimeoutError:
            logger.info("[Voice] shape query_graph timed out")
            return "The memory graph could not be searched just now."
        logger.info("[Voice] shape query_graph query={!r}", str((arguments or {}).get("query"))[:80])
        return result


#: Turns a set of offered chips stays pickable by voice before it lapses.
_OFFERED_CHIP_TURNS = 3


def _choice_labels(payload: dict) -> list[str]:
    from chat.brainstorm.market_lookup import ALL_CHIP_LABEL

    labels = []
    for choice in payload.get("choices") or []:
        label = str((choice or {}).get("display_label") or "").strip()
        if label and label.lower() != ALL_CHIP_LABEL.lower():
            labels.append(label)
    return labels


def _spoken_clarify(reply: str, payload: dict) -> str:
    """The clarify line with its chips named, since a listener cannot see them."""
    labels = _choice_labels(payload)
    if not labels:
        return reply
    named = labels[0] if len(labels) == 1 else f"{', '.join(labels[:-1])} or {labels[-1]}"
    lead = (reply or "").strip()
    question = "Which would you like?"
    for ending in ("Which do you mean?", "Which would you like to explore?"):
        if lead.endswith(ending):
            lead, question = lead[: -len(ending)].rstrip(), ending
            break
    lead = lead.rstrip(".")
    prefix = f"{lead}: " if lead else ""
    return f"{prefix}{named}. {question} You can tap a chip or just say it."


class VoiceGuardrailProcessor(FrameProcessor):
    """Mirror text chat's input scope guardrail for Brainstorm/Shape voice turns.

    Text chat gates Brainstorm/Shape on
    `chat.guardrails.run_input_guardrail` before any routing or reply
    generation (`_should_skip_input_guardrail` skips only agents) — voice never
    ran this at all. Runs first,
    before thesis-save and live-tool grounding, so an out-of-scope turn never
    pays for either. `run_input_guardrail` already fails open (allowed=True)
    on its own errors, matching text chat's behavior.
    """

    def __init__(self, *, trace: VoiceTurnTrace | None = None) -> None:
        super().__init__()
        self._trace = trace

    async def process_frame(self, frame, direction):
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame, LLMContextFrame)):
            await super().process_frame(frame, direction)
            if isinstance(frame, LLMContextFrame):
                user_text = _latest_user_text(frame.context)
                if user_text:
                    blocked = await self._maybe_block(user_text, frame.context)
                    if blocked:
                        return
        await self.push_frame(frame, direction)

    async def _maybe_block(self, user_text: str, context: LLMContext) -> bool:
        from chat.guardrails import INPUT_GUARDRAIL_TRIPWIRE_REPLY, run_input_guardrail

        trace = self._trace
        started = trace.now() if trace is not None else 0.0
        if trace is not None:
            trace.mark("guardrail_started")
        outcome = "ok"
        try:
            result = await run_input_guardrail(user_text, _last_assistant_text(context))
        except asyncio.CancelledError:
            if trace is not None:
                trace.record_stage("guardrail", "input_guardrail", started, trace.now(), "cancelled")
            raise
        except Exception as exc:
            logger.warning("[Voice] input guardrail failed open: {}", exc)
            result = None
            outcome = "error"
        if trace is not None:
            trace.mark("guardrail_completed")
            trace.record_stage("guardrail", "input_guardrail", started, trace.now(), outcome)
        if result is None or result.allowed:
            return False
        if trace is not None:
            trace.set_flags(blocked=True)
        await _push_synthetic_assistant_reply(self, context, INPUT_GUARDRAIL_TRIPWIRE_REPLY)
        return True


class VoiceBrainstormToolProcessor(FrameProcessor):
    """Prepare each Brainstorm voice turn exactly as text chat does.

    Calls `chat.brainstorm.agent.prepare_discussion_turn`, so voice gets the
    same market lookups and chips, wallet cards, news, X posts, smart money and
    focused graph search. A slow turn says a short hold line, and past the
    timeout it degrades to graph-only context rather than hanging the call.

    Must run before `VoicePromptSync` in the pipeline so the tool context it
    attaches to the injector is already set when the system message is rebuilt
    for this turn.
    """

    def __init__(
        self,
        injector: ZepContextInjector,
        *,
        settings,
        timeout_secs: float,
        llm=None,
        mode: str = BRAINSTORM_MODE,
        tools_enabled: bool = True,
        zep=None,
        hold_after_secs: float = VOICE_TOOL_HOLD_AFTER_SECS,
        hold_line: str = VOICE_TOOL_HOLD_LINE,
        guest_turn_claimer=None,
        guest_cap_reply: str | None = None,
        trace: VoiceTurnTrace | None = None,
        deadlines=None,
        cache=None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        from chat.brainstorm.prep_timing import PrepCache

        super().__init__()
        self._trace = trace
        self._deadlines = deadlines if deadlines is not None else _voice_prep_deadlines()
        self._cache = cache if cache is not None else PrepCache(clock=clock)
        self._monotonic = clock
        # When this session last attached live data, for follow-ups about it.
        self._grounded_at: float | None = None
        self._injector = injector
        self._settings = settings
        self._timeout_secs = timeout_secs
        self._llm = llm
        # The LLM budget the service currently holds, and the one this turn
        # wants; a tool-grounded turn raises it and the next plain turn
        # restores it, so one tool turn never inflates every later turn.
        self._elevated = False
        self._want_elevated = False
        self._mode = mode
        self._tools_enabled = tools_enabled
        self._zep = zep
        self._hold_after_secs = hold_after_secs
        self._hold_line = hold_line
        self._guest_turn_claimer = guest_turn_claimer
        self._guest_cap_reply = (
            guest_cap_reply
            or "You've used this hour's free Brainstorm turns. Sign in to keep going."
        )
        # The chips last offered on screen, so a spoken reply can pick one.
        self._offered: dict | None = None
        self._offered_turns_left = 0

    async def process_frame(self, frame, direction):
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame, LLMContextFrame)):
            await super().process_frame(frame, direction)
            if isinstance(frame, LLMContextFrame):
                user_text = _latest_user_text(frame.context)
                if user_text:
                    if self._guest_turn_claimer is not None and not self._guest_turn_claimer():
                        await _push_synthetic_assistant_reply(
                            self, frame.context, self._guest_cap_reply
                        )
                        return
                    verbatim = await self._traced_ground(user_text)
                    if verbatim:
                        await _push_synthetic_assistant_reply(self, frame.context, verbatim)
                        return
                    await self._apply_turn_budget(self._want_elevated)
        await self.push_frame(frame, direction)

    async def _traced_ground(self, user_text: str) -> str | None:
        trace = self._trace
        if trace is None:
            return await self._ground(user_text)
        started = trace.now()
        trace.mark("prep_started")
        outcome = "ok"
        try:
            return await self._ground(user_text)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            trace.mark("prep_completed")
            trace.record_stage("prep", "brainstorm_prep", started, trace.now(), outcome)

    async def _apply_turn_budget(self, elevated: bool) -> None:
        """Raise the token budget for a tool-grounded turn; restore it after.

        Sent as an ``LLMUpdateSettingsFrame`` ahead of this turn's context, so
        the service applies it before generating, in pipeline order.
        """
        if self._llm is None or elevated == self._elevated:
            return
        settings = _voice_llm_settings(self._mode, with_tools=elevated)
        fields = {k: settings[k] for k in ("max_tokens", "max_completion_tokens") if k in settings}
        if settings.get("extra"):
            fields["extra"] = dict(settings["extra"])
        try:
            delta = type(self._llm).Settings(**fields)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Voice] turn budget update unavailable: {}", exc)
            return
        await self.push_frame(LLMUpdateSettingsFrame(delta=delta, service=self._llm))
        self._elevated = elevated

    def _spoken_picks(self, user_text: str) -> list:
        from chat.brainstorm.market_lookup import spoken_picks

        if not self._offered:
            return []
        return spoken_picks(
            user_text,
            self._offered.get("choices") or [],
            entity_search=str(self._offered.get("entity_search") or ""),
        )

    async def _prepare(
        self,
        user_text: str,
        picks: list,
        *,
        families: tuple[str, ...] = (),
    ):
        """Text chat's turn preparation, with a hold line if it runs long.

        Runs under a ``PrepContext``: each stage is timed into the turn trace,
        has its own deadline, and shares the session cache. A search-only turn
        skips the planner LLM call (``VOICE_TOOL_PLANNER=auto``). A graph-only
        turn stays under the hold threshold through the graph deadline.
        """
        from chat.brainstorm import prep_timing
        from chat.brainstorm.agent import prepare_discussion_turn

        planned_calls = None
        if VOICE_TOOL_PLANNER == "never" or (
            VOICE_TOOL_PLANNER == "auto"
            and families
            and set(families) <= _SEARCH_ONLY_FAMILIES
        ):
            planned_calls = []
            if self._trace is not None:
                now = self._trace.now()
                self._trace.record_stage("tool_planner", "plan_brainstorm_calls", now, now, "skipped")

        t0 = time.perf_counter()
        token = prep_timing.activate(
            prep_timing.PrepContext(sink=self._trace, cache=self._cache, deadlines=self._deadlines)
        )
        try:
            task = asyncio.ensure_future(
                prepare_discussion_turn(
                    zep=self._zep,
                    settings=self._settings,
                    user_id=self._injector.zep_user_id or "",
                    user_message=user_text,
                    market_selections=picks or None,
                    planned_calls=planned_calls,
                )
            )
        finally:
            prep_timing.deactivate(token)
        hold = self._hold_after_secs
        try:
            if self._hold_line and 0 < hold < self._timeout_secs:
                done, _ = await asyncio.wait({task}, timeout=hold)
                if not done:
                    await self.push_frame(TTSSpeakFrame(self._hold_line, append_to_context=False))
            remaining = max(0.0, self._timeout_secs - (time.perf_counter() - t0))
            prep = await asyncio.wait_for(task, timeout=remaining)
        except asyncio.CancelledError:
            # A barge-in cancels this processor's task. ``asyncio.wait`` does
            # not cancel what it waits on, so without this the prep (and its
            # tool calls) would keep running for an answer nobody will hear.
            task.cancel()
            if self._trace is not None:
                self._trace.counters["prep_cancelled"] += 1
            raise
        except asyncio.TimeoutError:
            logger.info(
                "[Voice] Brainstorm turn prep timed out after {:.0f}ms; using graph-only context",
                (time.perf_counter() - t0) * 1000,
            )
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Voice] Brainstorm turn prep failed: {}", exc)
            return None
        logger.info(
            "[Voice] Brainstorm turn prep took {:.0f}ms ({} chars live data)",
            (time.perf_counter() - t0) * 1000,
            len(prep.tool_context or ""),
        )
        return prep

    def _offered_note(self) -> str:
        """What the chips on screen offer, for a turn that did not pick one."""
        offered = self._offered
        if not offered:
            return ""
        self._offered_turns_left -= 1
        if self._offered_turns_left < 0:
            self._offered = None
            return ""
        labels = _choice_labels(offered)
        if not labels:
            return ""
        topic = str(offered.get("entity_search") or offered.get("umbrella_tag") or "this lookup")
        return (
            "<offered_market_areas>\n"
            f"Your last reply offered these market areas for {topic} as on-screen chips: "
            f"{', '.join(labels)}. The user can tap one or say its name. If they ask which "
            "areas were shown, name exactly these and no others. Do not claim the markets "
            "are unavailable; the list appears once they pick an area.\n"
            "</offered_market_areas>"
        )

    def _clear_tool_grounding(self, note: str = "") -> None:
        self._injector.set_tool_context(note)
        self._injector.set_tool_ui()

    def _conversational_turn(self, user_text: str, note: str) -> str | None:
        """A follow-up the active history answers: no planner, graph or tools.

        Live data attached within ``VOICE_EVIDENCE_FRESH_SECS`` stays in the
        prompt, so "say that more simply" still sees what was just cited; its
        cards were already shown, so nothing is re-persisted.
        """
        from chat.brainstorm.agent import brainstorm_scope_refusal

        refusal = brainstorm_scope_refusal(user_text)
        if refusal:
            self._clear_tool_grounding()
            return refusal
        fresh = (
            self._grounded_at is not None
            and self._monotonic() - self._grounded_at <= VOICE_EVIDENCE_FRESH_SECS
        )
        if fresh and not note:
            self._injector.set_tool_ui()
        else:
            self._clear_tool_grounding(note)
        if self._trace is not None:
            now = self._trace.now()
            self._trace.record_stage("prep", "conversational_fast_path", now, now, "skipped")
            self._trace.set_metrics(evidence_reused=fresh and not note)
        return None

    async def _ground(self, user_text: str) -> str | None:
        """Attach this turn's live data; return a line to say instead of the model."""
        self._want_elevated = False
        picks = self._spoken_picks(user_text)
        note = "" if picks else self._offered_note()
        if not self._tools_enabled:
            self._clear_tool_grounding(note)
            return None

        plan, families = voice_turn_plan(user_text, picked=bool(picks))
        if self._trace is not None:
            self._trace.set_flags(tools_required=plan == "tools")
            self._trace.set_metrics(prep_plan=plan)
        if plan == "conversational":
            return self._conversational_turn(user_text, note)

        prep = await self._prepare(user_text, picks, families=families)
        if prep is None:
            # Never answer a live-data question as if the lookup had worked.
            self._clear_tool_grounding(
                "\n\n".join(p for p in (note, LIVE_DATA_UNAVAILABLE_NOTE if plan == "tools" else "")
                          if p)
            )
            return None
        if prep.scope_refusal:
            self._clear_tool_grounding()
            return prep.scope_refusal
        if prep.market_clarification is not None:
            payload = prep.market_clarification
            self._offered = payload
            self._offered_turns_left = _OFFERED_CHIP_TURNS
            self._injector.set_tool_context("")
            self._injector.set_tool_ui(pending_market_selection=payload)
            return _spoken_clarify(prep.market_reply, payload) or None
        if prep.markets:
            self._offered = None
            note = ""

        tool_context = prep.tool_context or ""
        self._injector.set_tool_context(
            "\n\n".join(p for p in (note, prep.focused_context or "", tool_context) if p.strip())
        )
        self._injector.set_tool_ui(
            live_sources=prep.live_sources,
            tool_usage=prep.tool_usage,
            market_cards=prep.market_cards,
            markets=prep.markets,
            sort_mode="VOLUME" if prep.markets else None,
            wallet=prep.wallet,
            considered_nodes=prep.considered_nodes,
            considered_edges=prep.considered_edges,
        )
        # Match text chat's elevated token budget when live tools grounded the
        # turn; ``process_frame`` applies it (and restores it on the next turn).
        self._want_elevated = bool(tool_context.strip())
        if tool_context.strip() or prep.markets:
            self._grounded_at = self._monotonic()
        return None


_SEARCH_ONLY_FAMILIES = frozenset({"opennews", "web", "opentwitter"})
_CONVERSATIONAL_MAX_WORDS = 20
#: Turns the active history already answers: no live data, no graph search.
_CONVERSATIONAL_RE = re.compile(
    r"^\s*(?:hi|hello|hey|thanks|thank you|ok(?:ay)?|got it|cool|great|nice|yes|yeah|yep|"
    r"no|nope|sure|right|go on|continue)\b"
    r"|\b(?:can you hear me|repeat (?:that|it)|say (?:that|it) (?:again|more simply|"
    r"differently|shorter)|more simply|rephrase|summari[sz]e|recap|"
    r"what did you (?:just )?(?:say|mean)|explain (?:that|what you (?:just )?said)|"
    r"in other words|short(?:er)? version)\b",
    re.I,
)
LIVE_DATA_UNAVAILABLE_NOTE = (
    "<live_data_unavailable>\n"
    "The live lookup for this question did not come back in time. Say so briefly, "
    "answer only from what this conversation and the memory graph already establish, "
    "and do not state current prices, odds, news or positions as fact.\n"
    "</live_data_unavailable>"
)


def voice_turn_plan(user_text: str, *, picked: bool = False) -> tuple[str, tuple[str, ...]]:
    """Route a turn before any I/O, from the same deterministic rules text chat uses.

    ``tools``: it needs live data (tool families, a market lookup, a wallet).
    ``conversational``: a short follow-up the active history answers.
    ``knowledge``: the rest; the user's graph may help, live data will not.
    Returns the plan and the tool families the router selected.
    """
    from chat.brainstorm.discussion_router import resolve_discussion_tool_selection
    from chat.brainstorm.market_lookup import classify_lookup, wallet_address

    if picked:
        return "tools", ("markets",)
    tools, _unavailable = resolve_discussion_tool_selection(user_text)
    families = tuple(tool.value for tool in tools)
    if families or classify_lookup(user_text) is not None or wallet_address(user_text):
        return "tools", families
    if len(user_text.split()) <= _CONVERSATIONAL_MAX_WORDS and _CONVERSATIONAL_RE.search(user_text):
        return "conversational", ()
    return "knowledge", ()


def _voice_prep_deadlines():
    from chat.brainstorm.prep_timing import PrepDeadlines

    def seconds(name: str, default: float) -> float:
        return _bounded_voice_float(name, default=default, minimum=0.1, maximum=60.0)

    return PrepDeadlines(
        planner_s=seconds("VOICE_PREP_PLANNER_DEADLINE_SECS", 2.0),
        tool_s=seconds("VOICE_PREP_TOOL_DEADLINE_SECS", 3.0),
        market_data_s=seconds("VOICE_PREP_MARKET_DEADLINE_SECS", 4.0),
        graph_s=seconds("VOICE_PREP_GRAPH_DEADLINE_SECS", 1.0),
        lookup_s=seconds("VOICE_PREP_LOOKUP_DEADLINE_SECS", 8.0),
    )


def _plain_history(context: LLMContext) -> list[dict[str, str]]:
    """Flatten LLMContext.messages into the {role, content} shape text-chat history uses."""
    turns: list[dict[str, str]] = []
    for m in context.messages:
        role = m.get("role")
        text = _message_text(m.get("content", ""))
        if role in ("user", "assistant") and text:
            turns.append({"role": role, "content": text})
    return turns


class VoiceThesisSaveProcessor(FrameProcessor):
    """Mirror Brainstorm's explicit thesis-save flow — the only sanctioned Zep
    write from Brainstorm mode (see `chat.intent.is_thesis_save_request` and
    `server._handle_thesis_save_turn`, which this follows turn-for-turn: a
    save request composes a thesis and asks for confirmation, then a
    confirming reply writes it to Zep).

    When a Brainstorm ``chat_session_id`` is available, a confirmed thesis is
    also persisted via ``save_confirmed_thesis`` so it appears in the same
    thesis history as text chat.
    """

    def __init__(
        self,
        *,
        zep,
        thread_id: str,
        settings,
        user_id: str,
        chat_session_id: str | None = None,
    ) -> None:
        super().__init__()
        self._zep = zep
        self._thread_id = thread_id
        self._settings = settings
        self._user_id = user_id
        self._chat_session_id = chat_session_id
        self._pending: dict | None = None

    async def process_frame(self, frame, direction):
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame, LLMContextFrame)):
            await super().process_frame(frame, direction)
            if isinstance(frame, LLMContextFrame):
                user_text = _latest_user_text(frame.context)
                if user_text:
                    handled = await self._maybe_handle(user_text, frame.context)
                    if handled:
                        return
        await self.push_frame(frame, direction)

    async def _maybe_handle(self, user_text: str, context: LLMContext) -> bool:
        from chat.intent import (
            is_contextual_memory_affirmation,
            is_memory_save_refusal,
            is_thesis_save_request,
        )

        try:
            if self._pending is not None:
                if is_memory_save_refusal(user_text, responding_to_prompt=True):
                    self._pending = None
                    await _push_synthetic_assistant_reply(
                        self, context, "Okay, I won't save it. We can keep refining the thesis."
                    )
                    return True
                if is_contextual_memory_affirmation(user_text) or is_thesis_save_request(user_text):
                    await self._confirm_save(context)
                    return True
                # Anything else drops the pending offer and falls through to a
                # normal Brainstorm reply, same as text chat's _handle_thesis_save_turn.
                self._pending = None
                return False

            if not is_thesis_save_request(user_text):
                return False

            await self._propose_save(user_text, context)
            return True
        except Exception as exc:
            logger.warning("[Voice] thesis save flow failed: {}", exc)
            self._pending = None
            return False

    async def _propose_save(self, user_text: str, context: LLMContext) -> None:
        from chat.brainstorm.agent import compose_thesis_for_save, thesis_memory_text

        history = _plain_history(context)
        thesis = await asyncio.to_thread(
            compose_thesis_for_save, self._settings, history, user_text
        )
        if thesis is None:
            await _push_synthetic_assistant_reply(
                self,
                context,
                "I don't have a settled thesis from this conversation to save yet. "
                "Walk me through the view first and we can lock it in once it holds up.",
            )
            return
        memory_text = thesis_memory_text(thesis)
        self._pending = {"memory_text": memory_text, "thesis": thesis}
        await _push_synthetic_assistant_reply(
            self,
            context,
            f"Here's the thesis I'd save to your memory graph: {memory_text} "
            "Say yes to confirm, or tell me what to change.",
        )

    async def _confirm_save(self, context: LLMContext) -> None:
        from chat.shape.agent import save_shape_message_to_zep

        pending = self._pending or {}
        memory_text = str(pending.get("memory_text") or "")
        thesis = pending.get("thesis") if isinstance(pending.get("thesis"), dict) else None
        self._pending = None
        episode_uuid: str | None = None
        try:
            if self._zep is None:
                raise RuntimeError("memory graph client unavailable")
            episode_uuid = await asyncio.to_thread(
                save_shape_message_to_zep, self._zep, self._thread_id, memory_text, source="thesis"
            )
        except Exception as exc:
            logger.warning("[Voice] thesis save to zep failed: {}", exc)
        if episode_uuid:
            if self._chat_session_id and thesis is not None:
                try:
                    from storage.brainstorm_store import save_confirmed_thesis

                    await asyncio.to_thread(
                        save_confirmed_thesis,
                        user_id=self._user_id,
                        brainstorm_session_id=self._chat_session_id,
                        thesis=thesis,
                        memory_text=memory_text,
                        zep_episode_id=episode_uuid,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[Voice] thesis save to brainstorm store failed: {}", exc)
            reply = (
                "Saved. The thesis is in your memory graph now, with its "
                "invalidation conditions, so your agents can reason with it "
                "and we can revisit it when the evidence moves."
            )
        else:
            reply = "I couldn't reach the memory graph to save it. Try again in a moment."
        await _push_synthetic_assistant_reply(self, context, reply)


class ZepMemorySync(FrameProcessor):
    """After each LLM turn, refine the user's voice transcript and push it to Zep.

    Also keeps the LLM system message up-to-date with live Zep graph context via
    ZepContextInjector: once on session start (StartFrame) and once after each
    turn so the next reply always reflects the latest graph state.

    When a durable Brainstorm ``chat_session_id`` is available, also persists
    the turn to ``brainstorm_messages`` so the chat UI hydrates the same
    bubbles after reload. Shape stores no chat.
    """

    def __init__(
        self,
        context: LLMContext,
        zep,
        thread_id: str | None,
        settings,
        user_id: str,
        mode: str,
        injector: ZepContextInjector,
        *,
        chat_session_id: str | None = None,
        graph_cache_key: str | None = None,
        trace: VoiceTurnTrace | None = None,
    ) -> None:
        super().__init__()
        self._trace = trace
        self._context   = context
        self._zep       = zep
        self._thread_id = thread_id or ""
        self._settings  = settings
        self._user_id   = user_id
        self._mode      = normalize_voice_mode(mode)
        self._zep_write_enabled = get_mode_strategy(self._mode).zep_write_enabled
        self._last_synced: str | None = None
        self._injector  = injector
        self._chat_session_id = chat_session_id
        self._graph_cache_key = (graph_cache_key or "").strip() or None
        # The assistant aggregator sits after TTS, so the reply is not in the
        # context yet when this turn ends here; collect it from the stream.
        self._reply_parts: list[str] = []

    async def process_frame(self, frame, direction):
        # Only run FrameProcessor lifecycle for control/LLM frames — raw audio
        # reaching this stage must not trigger _check_started before StartFrame.
        if isinstance(frame, LLMFullResponseStartFrame):
            self._reply_parts = []
        elif isinstance(frame, LLMTextFrame):
            self._reply_parts.append(frame.text or "")
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame, LLMFullResponseEndFrame)):
            await super().process_frame(frame, direction)
            if isinstance(frame, LLMFullResponseEndFrame):
                streamed = "".join(self._reply_parts).strip() or None
                self._reply_parts = []
                asyncio.create_task(self._timed_sync(streamed))
        await self.push_frame(frame, direction)

    async def _timed_sync(self, streamed_reply: str | None = None) -> None:
        """Persist after the answer, never in front of it, and say how long it took."""
        trace = self._trace
        turn = trace.turn if trace is not None else None
        started = trace.now() if trace is not None else 0.0
        try:
            await self._sync(streamed_reply)
        finally:
            if trace is not None:
                trace.emit(
                    "memory_write",
                    duration_ms=(trace.now() - started) * 1000,
                    turn_id=turn.turn_id if turn is not None else None,
                    turn_index=turn.index if turn is not None else None,
                )

    async def _persist_chat_turn(self, user_text: str, assistant_text: str | None) -> None:
        if not assistant_text:
            self._injector.consume_tool_ui()
            return
        tool_ui = self._injector.consume_tool_ui()
        ui_payload = brainstorm_ui_payload(tool_ui) if tool_ui else None
        try:
            if self._mode == BRAINSTORM_MODE and self._chat_session_id:
                from storage.brainstorm_store import get_brainstorm_store

                store = get_brainstorm_store()
                if store is not None:
                    turns = (
                        [("user", user_text), ("assistant", assistant_text, ui_payload)]
                        if ui_payload is not None
                        else [("user", user_text), ("assistant", assistant_text)]
                    )
                    await asyncio.to_thread(
                        store.append_messages,
                        self._chat_session_id,
                        self._user_id,
                        turns,
                    )
                    logger.info(
                        "[Voice] persisted Brainstorm turn to session {}",
                        self._chat_session_id,
                    )
            # Guests have no durable session; still push chips/cards to the page.
            if self._mode == BRAINSTORM_MODE and ui_payload is not None:
                await self.push_frame(
                    RTVIServerMessageFrame(
                        data={
                            "type": "brainstorm_turn_ui",
                            "user_text": user_text,
                            "data": ui_payload["data"],
                        }
                    )
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Voice] chat session persist failed: {}", exc)

    async def _publish_shape_memory(self, capture, user_text: str) -> None:
        """Drop the stale graph and tell the open chat this turn was saved.

        Text Shape does both in the chat response. Voice used to ingest and
        stop, so the thread never showed a memory receipt and the panel kept
        the previous graph.
        """
        cache_key = self._graph_cache_key
        if cache_key:
            try:
                from graph.session_graph_cache import invalidate

                invalidate(cache_key)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[Voice] graph cache invalidate failed: {}", exc)
        try:
            await self.push_frame(
                RTVIServerMessageFrame(
                    data={
                        "type": "shape_memory_saved",
                        "episode_uuid": capture.episode_uuid,
                        "memory_text": capture.memory_text,
                        "user_text": user_text,
                    }
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Voice] memory receipt notify failed: {}", exc)

    async def _sync(self, streamed_reply: str | None = None) -> None:
        turns: list[tuple[str, str]] = []
        for m in self._context.messages:
            role = m.get("role")
            text = _message_text(m.get("content", ""))
            if role in ("user", "assistant") and text:
                turns.append((role, text))

        # Latest user turn is the one to sync; the assistant turn after it (if
        # any) is the latest reply; the turns before it give the memory
        # distiller enough context to resolve answers to assistant questions.
        user_idx = next(
            (i for i in range(len(turns) - 1, -1, -1) if turns[i][0] == "user"),
            None,
        )
        user_text = turns[user_idx][1] if user_idx is not None else None
        assistant_text = next(
            (t for r, t in turns[user_idx + 1:] if r == "assistant"),
            None,
        ) if user_idx is not None else None
        assistant_text = assistant_text or streamed_reply
        # The whole session before this turn, as text Shape gives the distiller.
        prior_history = (
            [{"role": r, "content": t} for r, t in turns[:user_idx]]
            if user_idx is not None
            else []
        )

        if not user_text or user_text == self._last_synced:
            return

        await self._persist_chat_turn(user_text, assistant_text)

        try:
            from chat.shape.agent import persist_voice_turn_to_zep
            from chat.intent import is_memory_save_refusal, is_shape_recall_question

            if not self._zep_write_enabled:
                self._last_synced = user_text
                logger.info("[Voice] {} mode is read-only; skipping Zep ingest", self._mode)
                asyncio.create_task(self._injector.refresh())
                return

            if is_memory_save_refusal(user_text):
                self._last_synced = user_text
                logger.info("[Voice] memory refusal — skipping Zep ingest")
                asyncio.create_task(self._injector.refresh())
                return

            if is_shape_recall_question(user_text):
                self._last_synced = user_text
                logger.info("[Voice] shape recall — skipping Zep ingest")
                asyncio.create_task(self._injector.refresh(user_text))
                return

            capture = await asyncio.to_thread(
                persist_voice_turn_to_zep,
                zep=self._zep,
                settings=self._settings,
                thread_id=self._thread_id,
                user_id=self._user_id,
                user_message=user_text,
                conversation_history=prior_history,
            )
            # Mark the turn processed even when the distiller judged it not
            # memory-worthy, so we don't re-run distillation on the same turn.
            self._last_synced = user_text
            if capture:
                logger.info("[Voice→Zep] saved latest voice turn")
                await self._publish_shape_memory(capture, user_text)
        except Exception as exc:
            logger.warning(f"ZepMemorySync failed: {exc}")

        # Refresh context for the next turn regardless of whether we wrote to Zep.
        asyncio.create_task(self._injector.refresh())


_voice_tracer = None
_voice_tracer_attempted = False


def _get_voice_tracer():
    """Use a dedicated Azure provider so no prompt or auth spans are exported."""
    global _voice_tracer, _voice_tracer_attempted
    if _voice_tracer_attempted:
        return _voice_tracer
    connection_string = (os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING") or "").strip()
    if not connection_string:
        return None
    _voice_tracer_attempted = True
    try:
        from azure.monitor.opentelemetry.exporter import (
            ApplicationInsightsSampler,
            AzureMonitorTraceExporter,
        )
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(
            sampler=ApplicationInsightsSampler(1.0),
            resource=Resource.create({"service.name": "conduence-voice"}),
        )
        provider.add_span_processor(
            BatchSpanProcessor(
                AzureMonitorTraceExporter(connection_string=connection_string)
            )
        )
        _voice_tracer = provider.get_tracer("conduence.voice")
        logger.info("[Voice] Azure Application Insights timing enabled")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Voice] Azure timing unavailable: {}", exc)
    return _voice_tracer


def _export_turn_span(tracer, parent, record: dict) -> None:
    """One Application Insights span per closed turn, from its content-free summary."""
    context = None
    if parent is not None:
        from opentelemetry.trace import set_span_in_context

        context = set_span_in_context(parent)
    attributes = {
        f"voice.{key}": value
        for key, value in record.items()
        if isinstance(value, (str, int, float, bool))
        and key not in ("timestamp_utc", "event", "schema")
    }
    for group in ("durations_ms", "metrics", "counters"):
        for key, value in (record.get(group) or {}).items():
            if isinstance(value, (int, float, bool)):
                attributes[f"voice.{key}"] = value
    span = tracer.start_span("voice.turn", context=context, attributes=attributes)
    span.end()


def _trace_sink(session_log: VoiceSessionLog | None, session_span=None):
    """Where trace records go: the session's JSONL log, and closed turns to
    Application Insights when it is configured."""
    tracer = _get_voice_tracer()

    def sink(record: dict) -> None:
        if session_log is not None:
            session_log.emit_record(record)
        if tracer is not None and record.get("event") == "turn_summary":
            try:
                _export_turn_span(tracer, session_span, record)
            except Exception as exc:  # noqa: BLE001 — telemetry never breaks a call
                logger.debug("[Voice timing] turn span export failed: {}", exc)

    return sink


@dataclass
class _ActiveVoiceSession:
    user_id: str
    trace: VoiceTurnTrace | None = None
    cancel: Callable[[], object] | None = None


class VoiceSessionRegistry:
    """Who owns each live voice session id.

    A reconnect with the same id and user supersedes the old pipeline, which
    is cancelled before the new one runs, so one session never has two live
    pipelines. The same id from another user is refused.
    """

    def __init__(self) -> None:
        self._active: dict[str, _ActiveVoiceSession] = {}

    def get(self, session_id: str) -> _ActiveVoiceSession | None:
        return self._active.get(session_id)

    def claim(self, session_id: str, entry: _ActiveVoiceSession) -> str:
        """``claimed``, ``superseded`` (an older pipeline was cancelled) or ``rejected``."""
        existing = self._active.get(session_id)
        if existing is not None and existing.user_id != entry.user_id:
            return "rejected"
        outcome = "claimed"
        if existing is not None:
            outcome = "superseded"
            if existing.cancel is not None:
                existing.cancel()
        self._active[session_id] = entry
        return outcome

    def release(self, session_id: str, entry: _ActiveVoiceSession) -> None:
        if self._active.get(session_id) is entry:
            del self._active[session_id]

    def __len__(self) -> int:
        return len(self._active)


_voice_sessions = VoiceSessionRegistry()


def record_browser_voice_latency(
    session_id: str, turn_index: int, latency_ms: float, *, metric: str = "browser_response_ms",
    user_id: str | None = None,
) -> bool:
    """Record a client observation only for that user's active voice session."""
    active = _voice_sessions.get(session_id)
    if active is None or active.user_id != user_id:
        return False
    if active.trace is not None:
        active.trace.emit(
            "browser_latency", turn_index=turn_index, metric=metric,
            latency_ms=round(latency_ms, 1),
        )
    return True


#: An int16 RMS above this counts as voiced for server-side speech timing.
_VOICED_RMS = float(os.getenv("VOICE_TRACE_VOICED_RMS", "300"))
_SPEAKABLE_RE = re.compile(r"[.!?;:\n]")
#: Characters before a boundary counts as a speakable first segment.
_SPEAKABLE_MIN_CHARS = 24


def _rms_voiced(pcm: bytes, threshold: float = _VOICED_RMS) -> bool:
    import numpy as np

    usable = len(pcm) // 2 * 2
    if usable == 0:
        return False
    samples = np.frombuffer(pcm[:usable], dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(samples * samples))) > threshold


def _voice_turn_message(event: str, turn) -> dict:  # noqa: ANN001
    return {"type": "voice_turn", "event": event, "turn_id": turn.turn_id,
            "turn_index": turn.index}


class _TracedProtobufSerializer(ProtobufFrameSerializer):
    """Protobuf serializer that times socket audio for the session trace.

    The output transport passes every outgoing frame through ``serialize``
    right before writing it to the socket, in order, so this is where the
    first answer byte is known to leave. Just before that chunk it writes a
    ``voice_turn``/``answer_audio_start`` server message to the same socket,
    so the browser can tell answer audio from hold audio exactly. Incoming
    audio gives the chunk size and arrival times that reach STT.
    """

    def __init__(self) -> None:
        super().__init__()
        self.trace: VoiceTurnTrace | None = None
        self.send_raw: Callable[[bytes], Awaitable[None]] | None = None

    async def serialize(self, frame):  # noqa: ANN001
        payload = await super().serialize(frame)
        trace = self.trace
        if trace is not None and payload and isinstance(frame, OutputAudioRawFrame):
            turn = trace.turn
            if trace.audio_serialized(len(frame.audio)) and turn is not None and self.send_raw:
                marker = await super().serialize(
                    OutputTransportMessageUrgentFrame(
                        message={
                            "label": "rtvi-ai",
                            "type": "server-message",
                            "data": _voice_turn_message("answer_audio_start", turn),
                        }
                    )
                )
                if marker:
                    try:
                        await self.send_raw(marker)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("[Voice timing] answer marker send failed: {}", exc)
        return payload

    async def deserialize(self, data):  # noqa: ANN001
        frame = await super().deserialize(data)
        trace = self.trace
        if trace is not None and isinstance(frame, InputAudioRawFrame) and frame.audio:
            rate = frame.sample_rate or 16000
            chunk_ms = len(frame.audio) / (rate * 2 * max(1, frame.num_channels)) * 1000
            trace.input_audio(chunk_ms, _rms_voiced(frame.audio))
        return frame


class AudioChunkAggregator(FrameProcessor):
    """Batch small mic frames into ``target_ms`` chunks before the STT.

    Deepgram recommends ~80 ms chunks for Flux; the browser recorder sends
    16 ms. A chunk is released once it holds ``target_ms`` of audio or its
    oldest sample has waited ``target_ms``, so no frame waits a fresh full
    window, and voiced audio is flushed the moment silence follows it so the
    end of an utterance is never held back. Off unless ``VOICE_STT_CHUNK_MS``
    is set; an A/B arm, not a default.
    """

    def __init__(self, target_ms: int, *, clock: Callable[[], float] = time.perf_counter) -> None:
        super().__init__()
        self._target_s = target_ms / 1000
        self._monotonic = clock
        self._buffer = bytearray()
        self._first_at: float | None = None
        self._voiced = False
        self._template: InputAudioRawFrame | None = None

    async def process_frame(self, frame, direction):
        if isinstance(frame, InputAudioRawFrame) and direction == FrameDirection.DOWNSTREAM:
            await self._add(frame)
            return
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame)):
            await super().process_frame(frame, direction)
            if isinstance(frame, (EndFrame, CancelFrame)):
                await self._release()
        await self.push_frame(frame, direction)

    async def _add(self, frame: InputAudioRawFrame) -> None:
        voiced = _rms_voiced(frame.audio)
        if self._voiced and not voiced and self._buffer:
            await self._release()
        now = self._monotonic()
        if self._first_at is None:
            self._first_at = now
        self._template = frame
        self._buffer.extend(frame.audio)
        self._voiced = voiced
        rate = frame.sample_rate or 16000
        held_s = len(self._buffer) / (rate * 2 * max(1, frame.num_channels))
        if held_s >= self._target_s or now - self._first_at >= self._target_s:
            await self._release()

    async def _release(self) -> None:
        if not self._buffer or self._template is None:
            return
        template = self._template
        chunk = InputAudioRawFrame(
            audio=bytes(self._buffer),
            sample_rate=template.sample_rate,
            num_channels=template.num_channels,
        )
        self._buffer.clear()
        self._first_at = None
        await self.push_frame(chunk)


class HoldPreemptionGate(FrameProcessor):
    """``VOICE_HOLD_POLICY=preempt``: the answer does not queue behind the hold line.

    When the first audio of an answer context arrives while hold audio is
    still queued for the socket, this pushes an ``InterruptionFrame``
    downstream only (the output transport drops queued audio; the browser
    flushes its buffer) and holds the answer's audio until that interruption
    has passed the output, so the answer itself is never flushed with it.
    """

    def __init__(self, trace: VoiceTurnTrace, *, flush_timeout_s: float = 0.5) -> None:
        super().__init__()
        self._trace = trace
        self._flush_timeout_s = flush_timeout_s
        self._answer_contexts: set[str] = set()
        self._preempted_turn: int | None = None
        self._flushed = asyncio.Event()
        # Hold bytes this gate forwarded, by turn. Compared with the bytes the
        # socket actually sent, because the taps downstream may lag this gate.
        self._hold_bytes: Counter[int] = Counter()

    async def process_frame(self, frame, direction):
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame)):
            await super().process_frame(frame, direction)
        elif direction == FrameDirection.DOWNSTREAM:
            if isinstance(frame, TTSStartedFrame) and getattr(frame, "append_to_context", True):
                if frame.context_id:
                    self._answer_contexts.add(frame.context_id)
            elif isinstance(frame, TTSAudioRawFrame):
                if frame.context_id in self._answer_contexts:
                    await self._maybe_preempt()
                elif self._trace.turn is not None:
                    self._hold_bytes[self._trace.turn.index] += len(frame.audio)
        await self.push_frame(frame, direction)

    async def _maybe_preempt(self) -> None:
        trace = self._trace
        turn = trace.turn
        if turn is None or self._preempted_turn == turn.index:
            return
        unsent = self._hold_bytes[turn.index] - trace.ledger.sent_bytes[("hold", turn.index)]
        if unsent <= 0:
            return
        self._preempted_turn = turn.index
        self._flushed.clear()
        trace.on_output_flushed = self._flushed.set
        trace.counters["hold_preempted"] += 1
        await self.push_frame(InterruptionFrame())
        try:
            await asyncio.wait_for(self._flushed.wait(), timeout=self._flush_timeout_s)
        except asyncio.TimeoutError:
            trace.counters["hold_preempt_unconfirmed"] += 1
        finally:
            trace.on_output_flushed = None


def _context_metrics(context: LLMContext) -> dict:
    """Content-free size of what the LLM is about to receive."""
    counts: Counter[str] = Counter()
    system_chars = history_chars = 0
    for message in context.messages:
        role = str(message.get("role") or "")
        counts[role] += 1
        size = len(_message_text(message.get("content", "")) or "")
        if role == "system":
            system_chars += size
        else:
            history_chars += size
    total = system_chars + history_chars
    return {
        "context_messages": len(context.messages),
        "system_msgs": counts["system"],
        "user_msgs": counts["user"],
        "assistant_msgs": counts["assistant"],
        "system_chars": system_chars,
        "history_chars": history_chars,
        "total_input_chars": total,
        "est_input_tokens": total // 4,
    }


class VoiceTurnLatencyProcessor(FrameProcessor):
    """Observe one point of the pipeline for the turn trace.

    Pure observation: every frame is forwarded unchanged, nothing is awaited
    but the push, and a failed observation is logged, never raised.
    """

    def __init__(self, stage: str, trace: VoiceTurnTrace) -> None:
        super().__init__()
        self._stage = stage
        self._trace = trace
        self._text_chars = 0
        self._speakable = False

    async def process_frame(self, frame, direction):
        if direction == FrameDirection.DOWNSTREAM:
            try:
                self._observe(frame)
            except Exception as exc:  # noqa: BLE001
                logger.debug("[Voice timing] {} observation failed: {}", self._stage, exc)
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame, LLMContextFrame, LLMFullResponseEndFrame)):
            await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)

    def _observe(self, frame) -> None:  # noqa: ANN001
        trace = self._trace
        stage = self._stage
        if isinstance(frame, (UserStartedSpeakingFrame, UserStoppedSpeakingFrame)) and stage in (
            "stt", "user_turn"
        ):
            trace.user_turn_frame(isinstance(frame, UserStartedSpeakingFrame), frame_id=frame.id)
        elif stage == "stt":
            if isinstance(frame, InterimTranscriptionFrame):
                trace.mark("stt_first_interim")
            elif isinstance(frame, TranscriptionFrame) and getattr(frame, "finalized", True):
                trace.mark("stt_final_transcript")
        elif stage == "user_turn":
            if isinstance(frame, LLMContextFrame):
                trace.mark("user_turn_finalized")
        elif stage == "llm_input":
            if isinstance(frame, LLMContextFrame):
                trace.mark("llm_request_started")
                trace.set_metrics(**_context_metrics(frame.context))
        elif stage == "llm_output":
            self._observe_llm_output(frame)
        elif stage == "tts_input":
            if isinstance(frame, LLMTextFrame) and (frame.text or "").strip():
                trace.tts_text(hold=False)
        elif stage == "tts_output":
            if isinstance(frame, TTSStartedFrame):
                trace.tts_started(frame.context_id, bool(getattr(frame, "append_to_context", True)))
            elif isinstance(frame, TTSAudioRawFrame):
                trace.tts_audio(frame.context_id, len(frame.audio))
            elif isinstance(frame, MetricsFrame):
                self._observe_metrics(frame, "tts")
            elif isinstance(frame, ErrorFrame):
                trace.counters["tts_errors"] += 1
        elif stage == "output":
            if isinstance(frame, BotStoppedSpeakingFrame):
                trace.bot_stopped_speaking()
            elif isinstance(frame, InterruptionFrame):
                trace.interrupted()

    def _observe_llm_output(self, frame) -> None:  # noqa: ANN001
        trace = self._trace
        if isinstance(frame, LLMFullResponseStartFrame):
            self._text_chars = 0
            self._speakable = False
        elif isinstance(frame, LLMTextFrame):
            text = frame.text or ""
            if text.strip():
                trace.mark("llm_first_text")
            self._text_chars += len(text)
            if (
                not self._speakable
                and self._text_chars >= _SPEAKABLE_MIN_CHARS
                and _SPEAKABLE_RE.search(text)
            ):
                self._speakable = True
                trace.mark("llm_first_speakable")
        elif isinstance(frame, LLMFullResponseEndFrame):
            # The end of an interrupted earlier response can arrive after the
            # next turn started; only a response that spoke in this turn counts.
            if trace.turn is not None and "llm_first_text" in trace.turn.marks:
                trace.mark("llm_completed")
        elif isinstance(frame, MetricsFrame):
            self._observe_metrics(frame, "llm")
        elif isinstance(frame, ErrorFrame):
            trace.counters["llm_errors"] += 1

    def _observe_metrics(self, frame: MetricsFrame, source: str) -> None:
        from pipecat.metrics.metrics import (
            LLMUsageMetricsData,
            TextAggregationMetricsData,
            TTFBMetricsData,
        )

        trace = self._trace
        for data in frame.data or []:
            processor = str(getattr(data, "processor", "") or "")
            if isinstance(data, LLMUsageMetricsData) and source == "llm":
                usage = data.value
                trace.add_llm_usage(
                    input_tokens=usage.prompt_tokens,
                    output_tokens=usage.completion_tokens,
                    cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
                )
                trace.set_metrics(
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    reasoning_tokens=getattr(usage, "reasoning_tokens", None),
                )
            elif isinstance(data, TTFBMetricsData):
                if source == "llm" and "LLM" in processor:
                    trace.set_metrics(llm_ttfb_ms=round(data.value * 1000, 1))
                elif source == "tts" and "TTS" in processor:
                    trace.set_metrics(tts_ttfb_ms=round(data.value * 1000, 1))
            elif isinstance(data, TextAggregationMetricsData) and source == "tts":
                trace.set_metrics(tts_sentence_aggregation_ms=round(data.value * 1000, 1))


def _traced_flux_class():
    """Flux STT that reports its turn events (and EOT confidence) to the trace."""
    from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService

    class _TracedFluxSTT(DeepgramFluxSTTService):
        trace: VoiceTurnTrace | None = None
        on_turn_started: Callable[[object], Awaitable[None]] | None = None

        async def _handle_start_of_turn(self, transcript: str):
            trace = self.trace
            if trace is not None:
                turn, created = trace.begin_user_turn("stt")
                if created and self.on_turn_started is not None:
                    await self.on_turn_started(turn)
            await super()._handle_start_of_turn(transcript)

        async def _handle_turn_resumed(self, event: str):
            if self.trace is not None:
                self.trace.turn_resumed()
            await super()._handle_turn_resumed(event)

        async def _handle_eager_end_of_turn(self, transcript: str, data: dict):
            if self.trace is not None:
                self.trace.mark("stt_eager_end_of_turn")
            await super()._handle_eager_end_of_turn(transcript, data)

        async def _handle_end_of_turn(self, transcript: str, data: dict):
            if self.trace is not None:
                confidence = data.get("end_of_turn_confidence") if isinstance(data, dict) else None
                self.trace.end_of_turn(
                    eot_confidence=confidence if isinstance(confidence, (int, float)) else None
                )
            await super()._handle_end_of_turn(transcript, data)

    return _TracedFluxSTT


def _user_turn_strategies(stt) -> dict:  # noqa: ANN001
    """Flux decides turns itself, so the aggregator must follow it rather than
    run its own VAD/transcription/smart-turn strategies on top.

    Pipecat 1.4 does not infer this for an STT service: left at the defaults,
    the aggregator broadcasts a second user-started/stopped pair (and a second
    interruption) for every Flux turn. Nova keeps the defaults with Silero VAD.
    """
    if not VOICE_USE_DEEPGRAM_FLUX or isinstance(stt, DeepgramSTTService):
        return {}
    from pipecat.turns.user_start.external_user_turn_start_strategy import (
        ExternalUserTurnStartStrategy,
    )
    from pipecat.turns.user_stop.external_user_turn_stop_strategy import (
        ExternalUserTurnStopStrategy,
    )
    from pipecat.turns.user_turn_strategies import UserTurnStrategies

    # Flux's UserStoppedSpeakingFrame is a system frame and can overtake its
    # own final transcript; the stop strategy then waits its consolidation
    # timeout (0.5 s by default) for more text. Flux sends one final per turn,
    # so a short wait loses nothing and saves about half a second per turn.
    consolidation_s = _bounded_voice_float(
        "VOICE_TURN_STOP_CONSOLIDATION_SECS", default=0.03, minimum=0.0, maximum=1.0
    )
    return {
        "user_turn_strategies": UserTurnStrategies(
            start=[ExternalUserTurnStartStrategy()],
            stop=[ExternalUserTurnStopStrategy(timeout=consolidation_s)],
        )
    }


def _watch_service_connection(service, provider: str, trace: VoiceTurnTrace, kind: str) -> None:  # noqa: ANN001
    """Count connects, reconnects and disconnects of one provider socket."""
    state = {"connected_once": False}

    def _handler(name):
        async def handle(_service, *args):  # noqa: ANN001
            now = trace.now()
            if name == "on_connected":
                trace.counters[f"{kind}_connects"] += 1
                reason = "startup" if not state["connected_once"] else "reconnect"
                if state["connected_once"]:
                    trace.counters[f"{kind}_reconnects"] += 1
                state["connected_once"] = True
                trace.emit("provider_connection", provider=provider, kind=kind,
                           state="ready", reason=reason)
            elif name == "on_disconnected":
                last_use = trace.last_tts_audio_at if kind == "tts" else None
                idle_s = round(now - last_use, 1) if last_use is not None else 0.0
                trace.counters[f"{kind}_disconnects"] += 1
                trace.emit("provider_connection", provider=provider, kind=kind,
                           state="idle_closed" if idle_s > 240 else "closed",
                           reason="idle" if idle_s > 240 else "provider_close", idle_s=idle_s)
            elif name == "on_connection_error":
                trace.counters[f"{kind}_connection_errors"] += 1
                trace.emit("provider_connection", provider=provider, kind=kind,
                           state="failed", reason="network_error")

        return handle

    for name in ("on_connected", "on_disconnected", "on_connection_error"):
        service.add_event_handler(name, _handler(name))


class VoicePromptSync(FrameProcessor):
    """Ensure each LLM turn gets the prompt for the current chat mode."""

    def __init__(self, injector: ZepContextInjector, *, trace: VoiceTurnTrace | None = None) -> None:
        super().__init__()
        self._injector = injector
        self._trace = trace

    async def process_frame(self, frame, direction):
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame, LLMContextFrame)):
            await super().process_frame(frame, direction)
            if isinstance(frame, StartFrame):
                await self._injector.refresh()
            elif isinstance(frame, LLMContextFrame):
                trace = self._trace
                started = trace.now() if trace is not None else 0.0
                if trace is not None:
                    trace.mark("prompt_started")
                await self._injector.refresh(_latest_user_text(frame.context))
                if trace is not None:
                    trace.mark("prompt_completed")
                    trace.record_stage("prompt", "system_prompt", started, trace.now())
                    trace.set_metrics(**self._injector.sizes)
        await self.push_frame(frame, direction)


class VoiceHistoryTrimProcessor(FrameProcessor):
    """Bound LLMContext history to the mode's text-chat windowing policy.

    Mirrors `chat/history_window.py`'s trim_shape_history/trim_brainstorm_history,
    which text chat applies to conversation history fetched fresh from storage
    each turn. Voice has no equivalent fresh-fetch step — LLMContext.messages
    *is* the persistent state for the session — so this keeps a separate
    untruncated `_full_history` buffer and re-derives the trimmed window from
    it every turn, rather than trimming context.messages in place repeatedly
    (which would compound truncation of already-shortened text turn over turn).
    """

    def __init__(self, context: LLMContext, mode: str) -> None:
        super().__init__()
        self._context = context
        self._trim = get_mode_strategy(normalize_voice_mode(mode)).history_trim
        self._full_history: list[dict[str, str]] = []
        self._last_trimmed_len = 0

    async def process_frame(self, frame, direction):
        if isinstance(frame, (StartFrame, EndFrame, CancelFrame, LLMContextFrame)):
            await super().process_frame(frame, direction)
            if isinstance(frame, LLMContextFrame) and self._trim is not None:
                self._apply_trim()
        await self.push_frame(frame, direction)

    def _apply_trim(self) -> None:
        if self._trim is None:
            return
        try:
            msgs = self._context.messages
            current_idx = len(msgs) - 1
            if current_idx < 0 or msgs[current_idx].get("role") != "user":
                return
            system_idx = next(
                (i for i, m in enumerate(msgs) if m.get("role") == "system"), None
            )
            history_start = (system_idx + 1) if system_idx is not None else 0

            region = msgs[history_start:current_idx]
            new_raw = region[self._last_trimmed_len:]
            for m in new_raw:
                role = m.get("role")
                text = _message_text(m.get("content", ""))
                if role in ("user", "assistant") and text:
                    self._full_history.append({"role": role, "content": text})

            trimmed = self._trim(self._full_history)
            msgs[history_start:current_idx] = trimmed
            self._last_trimmed_len = len(trimmed)
        except Exception as exc:
            logger.warning("VoiceHistoryTrimProcessor failed: {}", exc)


async def warm_voice_stack() -> None:
    """Warm VAD model and voice module imports at process startup."""
    t0 = time.perf_counter()
    _get_vad_analyzer()
    logger.info("[Voice warm] VAD ready in {:.0f}ms", (time.perf_counter() - t0) * 1000)


class _FastVoiceWorker(PipelineWorker):
    """Pipeline worker that pre-connects STT and TTS in parallel after setup."""

    def __init__(
        self, pipeline, *, stt, tts_services, tts_switcher, session_t0: float,
        trace: VoiceTurnTrace | None = None, **kwargs,
    ) -> None:
        super().__init__(pipeline, **kwargs)
        self._prewarm_stt = stt
        self._prewarm_tts_services = tts_services
        self._tts_switcher = tts_switcher
        self._session_t0 = session_t0
        self._trace = trace

    async def _setup(self, params):
        await super()._setup(params)
        frame = _prime_start_frame()
        connect_t0 = time.perf_counter()
        tasks = [service.start(frame) for service in self._prewarm_tts_services]
        if self._prewarm_stt is not None:
            tasks.insert(0, self._prewarm_stt.start(frame))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        if self._prewarm_stt is not None and isinstance(results[0], BaseException):
            raise results[0]
        tts_results = results[1:] if self._prewarm_stt is not None else results
        primary = self._prewarm_tts_services[0]
        primary_failed = isinstance(tts_results[0], BaseException) or (
            isinstance(primary, _PrimedCartesiaTTS) and primary._websocket is None
        )
        if self._tts_switcher and primary_failed:
            backup = self._prewarm_tts_services[1]
            if isinstance(tts_results[1], BaseException):
                raise tts_results[1]
            await self._tts_switcher.strategy.handle_frame(
                ManuallySwitchServiceFrame(service=backup), FrameDirection.DOWNSTREAM
            )
            logger.warning("[Voice] Cartesia preconnect failed; using Deepgram TTS for this call")
        elif isinstance(tts_results[0], BaseException):
            raise tts_results[0]
        elapsed_ms = (time.perf_counter() - connect_t0) * 1000
        if self._trace is not None:
            self._trace.emit(
                "providers_preconnected",
                duration_ms=elapsed_ms,
                elapsed_from_session_ms=(time.perf_counter() - self._session_t0) * 1000,
                reason="cartesia_failed" if (self._tts_switcher and primary_failed) else "ok",
            )
        logger.info(
            "[Voice timing] STT+TTS parallel connect after setup: {:.0f}ms "
            "(session {:.0f}ms)",
            elapsed_ms,
            (time.perf_counter() - self._session_t0) * 1000,
        )


async def _watch_loop_lag(trace: VoiceTurnTrace, interval_s: float = 0.25) -> None:
    """Sleep-drift sampler: how late the event loop runs a 250 ms timer."""
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        await asyncio.sleep(interval_s)
        trace.loop_lag(max(0.0, (loop.time() - started - interval_s) * 1000))


def _llm_host() -> str:
    from urllib.parse import urlparse

    endpoint = (os.environ.get("AZURE_AI_FOUNDRY_ENDPOINT") or "").strip()
    return urlparse(endpoint).hostname or "" if endpoint else ""


def session_dimensions(
    voice_session_id: str, mode: str, *, user_id: str | None, chat_session_id: str | None
) -> SessionDimensions:
    """The dimensions every record of a voice session carries."""
    return SessionDimensions(
        session_id=voice_session_id,
        mode=mode,
        conversation_id=chat_session_id,
        user_ref=user_ref(user_id),
        stt_provider="deepgram",
        stt_model=(
            (os.getenv("DEEPGRAM_FLUX_MODEL", "flux-general-en").strip() or "flux-general-en")
            if VOICE_USE_DEEPGRAM_FLUX
            else os.getenv("DEEPGRAM_MODEL", "nova-3-general")
        ),
        llm_provider=_voice_llm_provider(),
        llm_model=_voice_model(),
        llm_host=_llm_host(),
        chunk_arm=os.getenv("VOICE_TRACE_CHUNK_ARM", "").strip(),
        hold_policy=os.getenv("VOICE_HOLD_POLICY", "spoken").strip() or "spoken",
    )


async def run_bot(
    transport: BaseTransport,
    runner_args: RunnerArguments,
    mode: str = BRAINSTORM_MODE,
    user_id: str | None = None,
    thread_id: str | None = None,
    zep_user_id: str | None = None,
    chat_session_id: str | None = None,
    voice_session_id: str | None = None,
    session_span=None,
    session_log: VoiceSessionLog | None = None,
    guest_turn_claimer=None,
    guest_cap_reply: str | None = None,
    trace: VoiceTurnTrace | None = None,
    serializer: _TracedProtobufSerializer | None = None,
) -> None:
    session_t0 = time.perf_counter()
    mode = normalize_voice_mode(mode)
    voice_session_id = voice_session_id or str(uuid4())
    if not user_id:
        raise ValueError("user_id is required for voice sessions")
    if trace is None:
        trace = VoiceTurnTrace(
            session_dimensions(voice_session_id, mode, user_id=user_id,
                               chat_session_id=chat_session_id),
            _trace_sink(session_log, session_span),
        )
    session_user = user_id
    session_thread = thread_id
    # Library-graph Zep id for context cache; falls back only for tools mode
    # when no memory graph is selected.
    graph_cache_key = (zep_user_id or "").strip() or None
    logger.info(
        "Starting Conduence voice agent in {} mode (user={} graph={} thread={} chat_session={})",
        mode,
        session_user,
        graph_cache_key or "-",
        session_thread or "-",
        chat_session_id or "-",
    )

    strategy = get_mode_strategy(mode)
    stt = _build_stt()
    llm = _build_llm(mode)
    tts, tts_services, tts_switcher = _build_tts()
    trace.counters["pipeline_creations"] += 1
    trace.dims.tts_provider = "cartesia" if tts_switcher else "deepgram"
    trace.dims.tts_model = (
        (os.getenv("CARTESIA_TTS_MODEL") or "sonic-3.5").strip()
        if tts_switcher
        else os.getenv("DEEPGRAM_TTS_VOICE", "aura-2-phoebe-en")
    )
    llm_settings = getattr(llm, "_settings", None)
    trace.emit(
        "pipeline_created",
        count=trace.counters["pipeline_creations"],
        stt_encoding="pcm_s16le",
        stt_sample_rate=16000,
        tts_encoding="pcm_s16le",
        tts_sample_rate=24000,
        transport_out_rate=24000,
        resample_count=0,
    )
    trace.emit(
        "voice_llm_config",
        provider=trace.dims.llm_provider,
        reasoning_effort=str((getattr(llm_settings, "extra", None) or {}).get("reasoning_effort") or ""),
        max_completion_tokens=(
            getattr(llm_settings, "max_completion_tokens", None)
            if isinstance(getattr(llm_settings, "max_completion_tokens", None), int)
            else None
        ),
        has_function_tools=bool(strategy.needs_graph_query_tool),
    )
    for service, provider, kind in (
        (stt, "deepgram", "stt"),
        *[(svc, "cartesia" if isinstance(svc, _PrimedCartesiaTTS) else "deepgram", "tts")
          for svc in tts_services],
    ):
        _watch_service_connection(service, provider, trace, kind)
    if tts_switcher:
        @tts_switcher.strategy.event_handler("on_service_switched")
        async def on_tts_switched(strategy, service):  # noqa: ANN001
            provider = "deepgram" if service is tts_services[1] else "cartesia"
            trace.dims.tts_provider = provider
            trace.set_flags(fallback=provider == "deepgram")
            if provider == "deepgram":
                trace.counters["tts_fallback"] += 1
            trace.emit("tts_provider_switched", provider=provider)
            logger.warning("[Voice] TTS switched to {} session={}", provider, voice_session_id)

    async def announce_turn(turn) -> None:  # noqa: ANN001
        try:
            await worker.rtvi.send_server_message(_voice_turn_message("user_turn_started", turn))
        except Exception as exc:  # noqa: BLE001
            logger.debug("[Voice timing] turn announce failed: {}", exc)

    if hasattr(stt, "trace"):
        stt.trace = trace
        stt.on_turn_started = announce_turn

    context = LLMContext(
        messages=[{"role": "system", "content": build_voice_system_prompt(mode)}],
        **({"tools": _shape_graph_tools()} if strategy.needs_graph_query_tool else {}),
    )
    if strategy.needs_graph_query_tool:
        llm.register_function(
            "query_graph",
            ShapeGraphQueryHandler(
                _voice_zep,
                graph_cache_key,
                timeout_secs=VOICE_GRAPH_QUERY_TIMEOUT_SECS,
            ),
            timeout_secs=VOICE_GRAPH_QUERY_TIMEOUT_SECS + 1,
        )
    # Flux STT owns end-of-turn when enabled; otherwise Silero VAD.
    vad = None if VOICE_USE_DEEPGRAM_FLUX else _get_vad_analyzer()
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=vad,
            # Default audio_idle_timeout=1.0s feels laggy for local voice chat.
            audio_idle_timeout=0.35,
            user_turn_stop_timeout=2.5,
            **_user_turn_strategies(stt),
        ),
    )
    flux_owns_turns = hasattr(stt, "trace")

    @user_aggregator.event_handler("on_user_turn_started")
    async def on_user_turn_started(aggregator, strategy):  # noqa: ANN001
        turn, created = trace.begin_user_turn("aggregator")
        if created:
            await announce_turn(turn)

    @user_aggregator.event_handler("on_user_turn_stopped")
    async def on_user_turn_stopped(aggregator, strategy, message):  # noqa: ANN001
        if not flux_owns_turns:
            trace.end_of_turn()

    if _voice_zep and graph_cache_key:
        try:
            from graph.session_graph_cache import (
                get_context_block as get_cached_graph_context,
                refresh_from_zep,
            )

            if get_cached_graph_context(graph_cache_key) is None:
                await asyncio.to_thread(refresh_from_zep, _voice_zep, graph_cache_key)
        except Exception as exc:
            logger.warning("Voice graph cache warm failed for {}: {}", graph_cache_key, exc)

    injector = ZepContextInjector(
        context,
        _voice_zep,
        session_thread or "",
        mode,
        zep_user_id=graph_cache_key,
        user_id=session_user,
    )
    prompt_sync = VoicePromptSync(injector, trace=trace)
    # Persist chat turns whenever we have a durable session id; always keep a
    # sync stage for Brainstorm so guest turns still push chips/cards to the page.
    # Zep writes still require a live client + thread and Shape write policy.
    zep_sync = (
        ZepMemorySync(
            context,
            _voice_zep,
            session_thread,
            _voice_settings,
            session_user,
            mode,
            injector,
            chat_session_id=chat_session_id,
            graph_cache_key=graph_cache_key,
            trace=trace,
        )
        if (
            mode == BRAINSTORM_MODE
            or chat_session_id
            or (_voice_zep and session_thread and _voice_settings)
        )
        else None
    )
    history_trim = (
        VoiceHistoryTrimProcessor(context, mode) if strategy.history_trim is not None else None
    )
    brainstorm_tools = (
        VoiceBrainstormToolProcessor(
            injector,
            settings=_voice_settings,
            timeout_secs=VOICE_DISCUSSION_TOOLS_TIMEOUT_SECS,
            llm=llm,
            mode=mode,
            tools_enabled=VOICE_DISCUSSION_TOOLS_ENABLED,
            zep=_voice_zep if graph_cache_key else None,
            guest_turn_claimer=guest_turn_claimer,
            guest_cap_reply=guest_cap_reply,
            trace=trace,
            hold_line=(
                "" if VOICE_HOLD_POLICY == "off"
                else _SHORT_HOLD_LINE if VOICE_HOLD_POLICY == "short"
                else VOICE_TOOL_HOLD_LINE
            ),
        )
        if strategy.needs_brainstorm_tool_grounding and _voice_settings
        else None
    )
    thesis_save = (
        VoiceThesisSaveProcessor(
            zep=_voice_zep,
            thread_id=session_thread or "voice-brainstorm",
            settings=_voice_settings,
            user_id=session_user,
            chat_session_id=chat_session_id,
        )
        if strategy.needs_thesis_save and _voice_settings
        else None
    )
    guardrail = (
        VoiceGuardrailProcessor(trace=trace)
        if strategy.needs_input_guardrail and VOICE_INPUT_GUARDRAIL_ENABLED
        else None
    )
    chunk_ms = _bounded_voice_int("VOICE_STT_CHUNK_MS", default=0, minimum=0, maximum=200)
    pipeline_stages = [
        transport.input(),
        *([AudioChunkAggregator(chunk_ms)] if chunk_ms else []),
        stt,
        VoiceTurnLatencyProcessor("stt", trace),
        user_aggregator,
        VoiceTurnLatencyProcessor("user_turn", trace),
    ]
    if guardrail:
        # Runs before every other mode-specific stage, same as text chat's
        # guardrail gating all routing/reply generation.
        pipeline_stages.append(guardrail)
    if thesis_save:
        # Runs before the (potentially slow) live-tool grounding fetch so a
        # "save this thesis" turn short-circuits without waiting on it.
        pipeline_stages.append(thesis_save)
    if brainstorm_tools:
        pipeline_stages.append(brainstorm_tools)
    pipeline_stages.append(prompt_sync)
    if history_trim:
        pipeline_stages.append(history_trim)
    pipeline_stages.append(VoiceTurnLatencyProcessor("llm_input", trace))
    pipeline_stages.append(llm)
    pipeline_stages.append(VoiceTurnLatencyProcessor("llm_output", trace))
    if zep_sync:
        pipeline_stages.append(zep_sync)
    pipeline_stages.extend([
        VoiceTurnLatencyProcessor("tts_input", trace),
        tts,
        *([HoldPreemptionGate(trace)] if VOICE_HOLD_POLICY == "preempt" else []),
        VoiceTurnLatencyProcessor("tts_output", trace),
        transport.output(),
        VoiceTurnLatencyProcessor("output", trace),
        assistant_aggregator,
    ])

    pipeline = Pipeline(pipeline_stages)
    logger.info("Voice pipeline: ZepMemorySync placed after LLM (before TTS)")

    worker = _FastVoiceWorker(
        pipeline,
        stt=stt if isinstance(stt, _PrimedDeepgramSTT) else None,
        tts_services=tts_services,
        tts_switcher=tts_switcher,
        session_t0=session_t0,
        trace=trace,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        idle_timeout_secs=runner_args.pipeline_idle_timeout_secs,
    )

    if serializer is not None:
        serializer.trace = trace
        client = getattr(transport.output(), "_client", None)
        serializer.send_raw = getattr(client, "send", None)
        if serializer.send_raw is None:
            trace.emit("answer_marker", marker_ordering="unavailable")

    @worker.rtvi.event_handler("on_client_ready")
    async def on_rtvi_client_ready(rtvi):  # noqa: ANN001
        elapsed = (time.perf_counter() - session_t0) * 1000
        trace.emit("bot_ready", elapsed_from_session_ms=elapsed)
        try:
            await rtvi.send_server_message(
                {"type": "voice_session", "conversation_id": chat_session_id,
                 "session_id": voice_session_id}
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[Voice timing] session announce failed: {}", exc)
        logger.info("[Voice timing] bot-ready in {:.0f}ms (session start)", elapsed)

    @worker.rtvi.event_handler("on_client_message")
    async def on_rtvi_client_message(rtvi, message):  # noqa: ANN001
        if message.type == "voice_ping":
            data = message.data if isinstance(message.data, dict) else {}
            await rtvi.send_server_response(
                message, {"t_server_ms": trace.mono_ms(), "t_client_ms": data.get("t_client_ms")}
            )
        elif message.type == "voice_telemetry":
            trace.ingest_browser_telemetry(message.data)

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):  # noqa: ANN001
        trace.counters["ws_connections"] += 1
        elapsed = (time.perf_counter() - session_t0) * 1000
        trace.emit("ws_connected", count=trace.counters["ws_connections"],
                   elapsed_from_session_ms=elapsed)
        logger.info("[Voice timing] ws client connected in {:.0f}ms", elapsed)

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):  # noqa: ANN001
        trace.emit("ws_disconnected", reason="client_disconnected")
        logger.info("Voice client disconnected")
        await worker.cancel()

    lag_task = asyncio.create_task(_watch_loop_lag(trace))
    runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)
    try:
        await runner.add_workers(worker)
        await runner.run()
    finally:
        lag_task.cancel()
        trace.close()
        sockets_open = sum(
            1 for svc in (stt, *tts_services) if getattr(svc, "_websocket", None) is not None
        )
        trace.emit("pipeline_stopped", count=sockets_open, reason="provider_sockets_open")


#: Held so a charge still running when its session ends is not collected early.
_billing_tasks: set[asyncio.Task] = set()


def _bill_voice_session(*, user_id: Any, voice_session_id: str, trace: Any) -> None:
    """Start the charge for an ended signed-in voice session, however it ended.

    Billed on speech, not connected time: voiced input seconds plus the voice
    model's tokens. A voice_session_id can be reused by a reconnect, so the
    stamp keeps each ended session its own charge. The charge runs on its own
    task: the session may be ending on a cancel, which would interrupt it.
    """
    if not user_id or str(user_id).startswith(GUEST_USER_PREFIX):
        return
    call_id = f"{voice_session_id}:{int(time.time() * 1000)}"
    voiced_seconds = trace.voiced_seconds()
    llm_usage = trace.llm_usage()

    async def _charge() -> None:
        try:
            from billing.meter import charge_voice_session

            await asyncio.to_thread(
                charge_voice_session,
                user_id=str(user_id),
                call_id=call_id,
                voiced_seconds=voiced_seconds,
                llm_usage=llm_usage,
            )
        except Exception:  # noqa: BLE001
            # The session is over and cannot be refused now; make the miss loud.
            logger.exception("voice session charge failed user={}", user_id)

    task = asyncio.get_running_loop().create_task(_charge())
    _billing_tasks.add(task)
    task.add_done_callback(_billing_tasks.discard)


async def start_voice_session(
    websocket: WebSocket,
    mode: str = BRAINSTORM_MODE,
    user_id: str | None = None,
    thread_id: str | None = None,
    zep_user_id: str | None = None,
    chat_session_id: str | None = None,
    voice_session_id: str | None = None,
    guest_turn_claimer=None,
    guest_cap_reply: str | None = None,
) -> None:
    """Run the voice pipeline over a FastAPI WebSocket connection."""
    session_t0 = time.perf_counter()
    mode = normalize_voice_mode(mode)
    voice_session_id = voice_session_id or str(uuid4())
    tracer = _get_voice_tracer()
    session_span = (
        tracer.start_span(
            "voice.session",
            attributes={"voice.session_id": voice_session_id, "voice.mode": mode},
        )
        if tracer is not None else None
    )
    logger.info(
        "[Voice timing] websocket accepted (mode={} graph={} chat_session={})",
        mode,
        (zep_user_id or "-"),
        chat_session_id or "-",
    )
    session_log = VoiceSessionLog(voice_session_id)
    await session_log.start()
    trace = VoiceTurnTrace(
        session_dimensions(voice_session_id, mode, user_id=user_id,
                           chat_session_id=chat_session_id),
        _trace_sink(session_log, session_span),
    )
    entry = _ActiveVoiceSession(user_id=str(user_id or ""), trace=trace)
    task = asyncio.current_task()
    entry.cancel = task.cancel if task is not None else None
    ownership = _voice_sessions.claim(voice_session_id, entry)
    trace.emit("session_started", reason=ownership)
    if ownership == "rejected":
        trace.emit("session_ended", status="rejected", reason="owned_by_another_user")
        await session_log.close()
        await websocket.close(code=4409, reason="Voice session belongs to another user.")
        return

    serializer = _TracedProtobufSerializer()
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=24000,
            add_wav_header=False,
            serializer=serializer,
        ),
    )
    runner_args = SimpleNamespace(
        pipeline_idle_timeout_secs=None,
        handle_sigint=False,
    )
    session_status = "completed"
    try:
        await run_bot(
            transport,
            runner_args,
            mode=mode,
            user_id=user_id,
            thread_id=thread_id,
            zep_user_id=zep_user_id,
            chat_session_id=chat_session_id,
            voice_session_id=voice_session_id,
            session_span=session_span,
            session_log=session_log,
            guest_turn_claimer=guest_turn_claimer,
            guest_cap_reply=guest_cap_reply,
            trace=trace,
            serializer=serializer,
        )
    except BaseException as exc:
        session_status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
        raise
    finally:
        elapsed_ms = (time.perf_counter() - session_t0) * 1000
        if session_span is not None:
            session_span.set_attribute(
                "voice.session_duration_ms", elapsed_ms
            )
            session_span.end()
        superseded = _voice_sessions.get(voice_session_id) not in (entry, None)
        trace.emit(
            "session_ended",
            status=session_status,
            reason="superseded" if superseded else "ended",
            duration_ms_total=elapsed_ms,
            counters=dict(trace.counters),
            metrics=trace.input_summary(),
        )
        # Billed here, not after this block: a dropped socket ends the session by
        # an error or a cancel, which re-raises past anything below.
        _bill_voice_session(user_id=user_id, voice_session_id=voice_session_id, trace=trace)
        _voice_sessions.release(voice_session_id, entry)
        await session_log.close()
    elapsed_s = time.perf_counter() - session_t0
    logger.info(
        "[Voice timing] session ended after {:.0f}ms",
        elapsed_s * 1000,
    )
