"""Voice turn handlers: tool grounding, thesis persistence, and UI payloads."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pipecat.processors.aggregators.llm_context import LLMContext

from chat.brainstorm.ui_payload import brainstorm_ui_payload
from chat.voice.voice_agent import (
    VoiceBrainstormToolProcessor,
    VoiceThesisSaveProcessor,
    ZepContextInjector,
    ZepMemorySync,
    _build_llm,
    _build_stt,
    _voice_model,
)
from chat.voice import voice_agent
from core.llm import DISCUSSION_MAX_TOKENS, DISCUSSION_WITH_TOOLS_MAX_TOKENS

_THESIS = {
    "statement": "The Fed cuts rates in March",
    "direction": "yes",
    "confidence": 0.7,
    "invalidation_condition": "CPI prints above 4%",
    "related_markets": [],
}


class _Clock:
    """A hand-advanced monotonic clock for the turn trace."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _trace(clock: _Clock | None = None):
    from chat.voice.turn_trace import SessionDimensions, VoiceTurnTrace

    records: list[dict] = []
    trace = VoiceTurnTrace(
        SessionDimensions(session_id="s-1", mode="brainstorm", tts_provider="cartesia"),
        records.append,
        clock=clock or _Clock(),
    )
    return trace, records


def _summaries(records: list[dict]) -> list[dict]:
    return [r for r in records if r["event"] == "turn_summary"]


def test_voice_timing_records_first_audio_and_ignores_later_tts_frames(monkeypatch) -> None:
    class FakeSpan:
        def __init__(self, attributes):
            self.attributes = dict(attributes)
            self.ends = 0

        def end(self):
            self.ends += 1

    class FakeTracer:
        def __init__(self):
            self.spans = []

        def start_span(self, name, *, context=None, attributes=None):
            span = FakeSpan(attributes)
            self.spans.append((name, span))
            return span

    tracer = FakeTracer()
    monkeypatch.setattr(voice_agent, "_get_voice_tracer", lambda: tracer)
    clock = _Clock()
    from chat.voice.turn_trace import SessionDimensions, VoiceTurnTrace

    trace = VoiceTurnTrace(
        SessionDimensions(session_id="s-1", mode="brainstorm", tts_provider="cartesia"),
        voice_agent._trace_sink(None),
        clock=clock,
    )
    trace.begin_user_turn("stt")
    clock.now = 101.0
    trace.end_of_turn()
    trace.mark("guardrail_started")
    clock.now = 101.1
    trace.mark("guardrail_completed")
    trace.mark("llm_request_started")
    clock.now = 101.4
    trace.mark("llm_first_text")
    trace.tts_text(hold=False)
    trace.tts_started("ctx-a", True)
    clock.now = 101.6
    trace.tts_audio("ctx-a", 4800)
    trace.audio_serialized(4800)
    trace.tts_audio("ctx-a", 4800)
    trace.audio_serialized(4800)
    trace.mark("llm_completed")
    trace.bot_stopped_speaking()

    assert [name for name, _ in tracer.spans] == ["voice.turn"]
    span = tracer.spans[0][1]
    assert span.attributes["voice.guardrail_ms"] == pytest.approx(100)
    assert span.attributes["voice.llm_first_text_ms"] == pytest.approx(300)
    assert span.attributes["voice.tts_text_to_first_audio_ms"] == pytest.approx(200)
    assert span.attributes["voice.eot_to_answer_sent_ms"] == pytest.approx(600)
    assert span.attributes["voice.tts_provider"] == "cartesia"
    assert span.ends == 1


def test_hold_line_audio_is_not_counted_as_answer_first_audio() -> None:
    clock = _Clock()
    trace, records = _trace(clock)
    trace.begin_user_turn("stt")
    trace.end_of_turn()
    trace.tts_started("hold-ctx", False)
    clock.now = 101.5
    trace.tts_audio("hold-ctx", 9600)
    trace.audio_serialized(9600)
    clock.now = 104.0
    trace.mark("llm_request_started")
    trace.mark("llm_first_text")
    trace.tts_started("answer-ctx", True)
    clock.now = 104.25
    trace.tts_audio("answer-ctx", 4800)
    trace.audio_serialized(4800)
    trace.mark("llm_completed")
    trace.bot_stopped_speaking()

    (summary,) = _summaries(records)
    assert summary["milestones_ms"]["hold_audio_first"] == 1500.0
    assert summary["milestones_ms"]["tts_first_answer_audio"] == 4250.0
    assert summary["durations_ms"]["eot_to_answer_sent_ms"] == 4250.0
    assert summary["durations_ms"]["eot_to_hold_sent_ms"] == 1500.0


def test_a_tool_turn_with_a_hold_line_is_not_counted_as_two_turns() -> None:
    clock = _Clock()
    trace, records = _trace(clock)
    trace.begin_user_turn("stt")
    trace.end_of_turn()
    trace.tts_started("hold-ctx", False)
    trace.tts_audio("hold-ctx", 4800)
    trace.audio_serialized(4800)
    trace.bot_stopped_speaking()
    trace.mark("llm_request_started")
    trace.tts_started("answer-ctx", True)
    trace.tts_audio("answer-ctx", 4800)
    trace.audio_serialized(4800)
    trace.mark("llm_completed")
    trace.bot_stopped_speaking()
    trace.begin_user_turn("stt")

    assert [s["turn_index"] for s in _summaries(records)] == [1]
    assert trace.turn.index == 2


def test_a_duplicate_end_of_turn_does_not_start_a_new_turn() -> None:
    trace, _records = _trace()
    first, created = trace.begin_user_turn("stt")
    same, again = trace.begin_user_turn("aggregator")
    trace.user_turn_frame(True, frame_id=1)
    trace.user_turn_frame(True, frame_id=1)
    trace.end_of_turn()
    trace.end_of_turn()

    assert (created, again, same is first) == (True, False, True)
    assert trace.turn_index == 1
    assert trace.counters["duplicate_end_of_turn"] == 1
    assert trace.turn.user_started_frames == 1


def test_answer_audio_behind_the_hold_line_is_not_reported_as_sent_early() -> None:
    clock = _Clock()
    trace, records = _trace(clock)
    trace.begin_user_turn("stt")
    trace.end_of_turn()
    trace.tts_started("hold-ctx", False)
    trace.tts_audio("hold-ctx", 9600)
    trace.tts_started("answer-ctx", True)
    clock.now = 101.0
    trace.tts_audio("answer-ctx", 4800)

    sent_with_hold = trace.audio_serialized(9600)
    clock.now = 101.6
    sent_answer = trace.audio_serialized(4800)
    trace.mark("llm_completed")
    trace.bot_stopped_speaking()

    (summary,) = _summaries(records)
    assert (sent_with_hold, sent_answer) == (False, True)
    assert summary["durations_ms"]["answer_waited_for_hold_ms"] == 600.0


def test_audio_from_a_superseded_turn_is_counted_as_stale() -> None:
    trace, _records = _trace()
    trace.begin_user_turn("stt")
    trace.end_of_turn()
    trace.tts_started("old-ctx", True)
    trace.tts_audio("old-ctx", 4800)
    trace.begin_user_turn("stt")
    trace.tts_audio("old-ctx", 4800)
    sent = trace.audio_serialized(9600)

    assert sent is False
    assert trace.counters["stale_audio_produced"] == 1
    assert trace.counters["stale_audio_sent"] == 1
    assert trace.counters["interrupted_bot_turns"] == 1


def test_voice_telemetry_never_accepts_free_text_fields() -> None:
    from chat.voice.turn_trace import sanitize_fields

    trace, records = _trace()
    trace.emit("probe", reason="the user said buy now", transcript="buy now", status="success")
    trace.set_clock_offset(0.0)
    accepted = trace.ingest_browser_telemetry(
        {"events": [{"turn_id": "x", "milestone": "browser_playback_started", "t_ms": 1,
                     "text": "secret words"}],
         "transport": {"network_type": "4g lte", "rtt_ms": 42}}
    )
    clean, rejected = sanitize_fields({"answer": "Buy NVDA", "turn_index": 3})

    strings = [v for r in records for v in r.values() if isinstance(v, str)]
    assert all(" " not in v for v in strings)
    assert not any("transcript" in r or "text" in r for r in records)
    assert accepted == 0
    assert (clean, rejected) == ({"turn_index": 3}, ["answer"])


def test_a_second_connection_does_not_leave_two_live_pipelines_for_one_session() -> None:
    registry = voice_agent.VoiceSessionRegistry()
    cancelled: list[str] = []
    first = voice_agent._ActiveVoiceSession(user_id="u-1", cancel=lambda: cancelled.append("first"))
    second = voice_agent._ActiveVoiceSession(user_id="u-1", cancel=lambda: cancelled.append("second"))
    intruder = voice_agent._ActiveVoiceSession(user_id="u-2")

    outcomes = [
        registry.claim("sess", first),
        registry.claim("sess", second),
        registry.claim("sess", intruder),
    ]
    registry.release("sess", first)
    still_owner = registry.get("sess")
    registry.release("sess", second)

    assert outcomes == ["claimed", "superseded", "rejected"]
    assert cancelled == ["first"]
    assert still_owner is second
    assert len(registry) == 0


def _context() -> LLMContext:
    return LLMContext(messages=[{"role": "system", "content": "sys"}])


def test_injector_appends_tool_context_when_present() -> None:
    context = _context()
    injector = ZepContextInjector(context, None, "thread-1", "brainstorm", user_id="user-1")

    without_tools = injector._build_system_content("graph ctx")
    injector.set_tool_context("<live_data>breaking news</live_data>")
    with_tools = injector._build_system_content("graph ctx")

    assert "<live_data>breaking news</live_data>" not in without_tools
    assert with_tools.startswith(without_tools)
    assert "<live_data>breaking news</live_data>" in with_tools


def test_injector_ignores_blank_tool_context() -> None:
    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", user_id="user-1")
    injector.set_tool_context("   ")
    assert injector._tool_context == ""


@pytest.mark.asyncio
async def test_ground_sets_tool_context_on_success(monkeypatch) -> None:
    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", user_id="user-1")
    processor = VoiceBrainstormToolProcessor(injector, settings=None, timeout_secs=1.0)

    async def fake_build_context(message, **kwargs):
        return (
            "<live_data>fresh headlines</live_data>",
            [],
            [{"tool": "opennews", "items": []}],
            [{"tool": "opennews", "status": "ok"}],
            [{"question": "Will the Fed cut?"}],
        )

    monkeypatch.setattr(
        "chat.brainstorm.discussion_tools.build_discussion_tool_context_with_ui",
        fake_build_context,
    )
    await processor._ground("what's happening with rate cut odds?")

    assert injector._tool_context == "<live_data>fresh headlines</live_data>"
    ui = injector.consume_tool_ui()
    assert ui["live_sources"][0]["tool"] == "opennews"
    assert ui["market_cards"][0]["question"] == "Will the Fed cut?"


@pytest.mark.asyncio
async def test_ground_degrades_to_graph_only_on_timeout(monkeypatch) -> None:
    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", user_id="user-1")
    injector.set_tool_context("<live_data>stale from last turn</live_data>")
    processor = VoiceBrainstormToolProcessor(injector, settings=None, timeout_secs=0.05)

    async def slow_build_context(message, **kwargs):
        await asyncio.sleep(5)
        return "<live_data>too slow</live_data>", [], [], [], []

    monkeypatch.setattr(
        "chat.brainstorm.discussion_tools.build_discussion_tool_context_with_ui",
        slow_build_context,
    )
    await processor._ground("what's happening with rate cut odds?")

    assert injector._tool_context == ""
    assert injector.consume_tool_ui() == {}


@pytest.mark.asyncio
async def test_ground_degrades_to_graph_only_on_exception(monkeypatch) -> None:
    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", user_id="user-1")
    processor = VoiceBrainstormToolProcessor(injector, settings=None, timeout_secs=1.0)

    async def failing_build_context(message, **kwargs):
        raise RuntimeError("MCP adapter unavailable")

    monkeypatch.setattr(
        "chat.brainstorm.discussion_tools.build_discussion_tool_context_with_ui",
        failing_build_context,
    )
    await processor._ground("what's happening with rate cut odds?")
    assert injector._tool_context == ""


@pytest.mark.asyncio
async def test_a_market_listing_is_not_answered_without_its_lookup(monkeypatch) -> None:
    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", user_id="user-1")
    processor = VoiceBrainstormToolProcessor(injector, settings=None, timeout_secs=1.0)
    market = {"question": "Will Elon Musk tweet this week?", "outcomePrices": ["0.42"]}

    async def fake_lookup(message, **kwargs):
        from chat.brainstorm.market_lookup import LookupOutcome

        return LookupOutcome(
            status="markets",
            markets=[market],
            flat=[market],
            label="Elon Musk",
        )

    async def discussion_tools_must_not_run(*args, **kwargs):
        raise AssertionError("discussion tools ran for a market listing")

    monkeypatch.setattr(
        "chat.brainstorm.market_lookup_flow.run_market_lookup",
        fake_lookup,
    )
    monkeypatch.setattr(
        "chat.brainstorm.discussion_tools.build_discussion_tool_context_with_ui",
        discussion_tools_must_not_run,
    )

    verbatim = await processor._ground("Show me markets related to Elon Musk.")

    assert verbatim is None
    assert "Will Elon Musk tweet this week?" in injector._tool_context
    ui = injector.consume_tool_ui()
    assert ui["markets"] == [market]
    assert ui["sort_mode"] == "VOLUME"


@pytest.mark.asyncio
async def test_a_spoken_area_is_not_ignored_after_chips_were_offered(monkeypatch) -> None:
    from chat.brainstorm.market_lookup import Chip, LookupOutcome

    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", user_id="user-1")
    processor = VoiceBrainstormToolProcessor(injector, settings=None, timeout_secs=1.0)
    market = {"question": "Will Musk endorse a 2028 candidate?", "outcomePrices": ["0.3"]}
    calls = []

    async def no_live_data(*args, **kwargs):
        return "", [], [], [], []

    monkeypatch.setattr(
        "chat.brainstorm.discussion_tools.build_discussion_tool_context_with_ui", no_live_data
    )

    async def fake_lookup(message, *, selections=None, **kwargs):
        calls.append(selections)
        if selections:
            return LookupOutcome("markets", markets=[market], flat=[market], label="Politics")
        if "areas" in message:
            return None
        return LookupOutcome(
            "clarify",
            reply="Elon Musk shows up across several areas. Which do you mean?",
            chips=[Chip("Politics", ("Politics",), 4), Chip("Tech", ("Tech",), 3)],
            umbrella="Elon Musk",
            entity_search="elon musk",
        )

    monkeypatch.setattr("chat.brainstorm.market_lookup_flow.run_market_lookup", fake_lookup)

    spoken = await processor._ground("Show me markets related to Elon Musk.")
    offered = injector.consume_tool_ui()["pending_market_selection"]
    asked = await processor._ground("What are the areas that are being shown?")
    note = injector._tool_context
    picked = await processor._ground("Politics.")

    assert spoken == (
        "Elon Musk shows up across several areas: Politics or Tech. "
        "Which do you mean? You can tap a chip or just say it."
    )
    assert [c["display_label"] for c in offered["choices"]] == ["Politics", "Tech"]
    assert asked is None and "Politics, Tech" in note
    assert picked is None
    assert [(s.display_label, s.search) for s in calls[-1]] == [("Politics", "elon musk")]
    assert "Will Musk endorse a 2028 candidate?" in injector._tool_context
    assert injector.consume_tool_ui()["markets"] == [market]


@pytest.mark.asyncio
async def test_a_slow_live_data_turn_is_not_left_silent_or_ungrounded(monkeypatch) -> None:
    from pipecat.frames.frames import TTSSpeakFrame

    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", user_id="user-1")
    processor = VoiceBrainstormToolProcessor(
        injector, settings=None, timeout_secs=1.0, hold_after_secs=0.01, hold_line="One moment."
    )
    pushed = []

    async def capture_frame(frame, direction=None):
        pushed.append(frame)

    async def slow_wallet_tools(message, **kwargs):
        await asyncio.sleep(0.05)
        return (
            "<live_data>top wallet 0xabc up $42k</live_data>",
            [],
            [{"tool": "wallets", "items": []}],
            [{"tool": "wallets", "status": "ok"}],
            [],
        )

    async def no_lookup(message, **kwargs):
        return None

    monkeypatch.setattr(processor, "push_frame", capture_frame)
    monkeypatch.setattr("chat.brainstorm.market_lookup_flow.run_market_lookup", no_lookup)
    monkeypatch.setattr(
        "chat.brainstorm.discussion_tools.build_discussion_tool_context_with_ui",
        slow_wallet_tools,
    )

    verbatim = await processor._ground("show me top trading wallets")

    assert verbatim is None
    holds = [f for f in pushed if isinstance(f, TTSSpeakFrame)]
    assert [(f.text, f.append_to_context) for f in holds] == [("One moment.", False)]
    assert "top wallet 0xabc" in injector._tool_context
    assert injector.consume_tool_ui()["live_sources"][0]["tool"] == "wallets"


@pytest.mark.asyncio
async def test_a_guest_voice_turn_still_shows_chips_without_a_saved_session(monkeypatch) -> None:
    from pipecat.frames.frames import (
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        LLMTextFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection
    from pipecat.processors.frameworks.rtvi import RTVIServerMessageFrame

    context = LLMContext(
        messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Show me top markets."},
        ]
    )
    injector = ZepContextInjector(context, None, "", "brainstorm")
    injector.set_tool_ui(markets=[{"question": "Nasdaq?"}], sort_mode="VOLUME")
    sync = ZepMemorySync(
        context,
        zep=None,
        thread_id=None,
        settings=None,
        user_id="guest-abc",
        mode="brainstorm",
        injector=injector,
        chat_session_id=None,
    )
    pushed, synced = [], []

    async def capture_frame(frame, direction=None):
        pushed.append(frame)

    real_sync = sync._sync

    async def run_sync(streamed=None):
        synced.append(streamed)

    monkeypatch.setattr(sync, "push_frame", capture_frame)
    monkeypatch.setattr(sync, "_sync", run_sync)
    monkeypatch.setattr(voice_agent.FrameProcessor, "process_frame", lambda *a, **k: asyncio.sleep(0))
    for frame in (
        LLMFullResponseStartFrame(),
        LLMTextFrame("Nasdaq leads."),
        LLMFullResponseEndFrame(),
    ):
        await sync.process_frame(frame, FrameDirection.DOWNSTREAM)
    await asyncio.sleep(0)
    await real_sync(synced[0])

    ui = [f for f in pushed if isinstance(f, RTVIServerMessageFrame)]
    assert ui[-1].data == {
        "type": "brainstorm_turn_ui",
        "user_text": "Show me top markets.",
        "data": {"markets": [{"question": "Nasdaq?"}], "sort_mode": "VOLUME"},
    }


class _Trace:
    counters: dict = {}

    def voiced_seconds(self) -> float:
        return 90.0

    def llm_usage(self) -> dict:
        return {"input_tokens": 700, "output_tokens": 100, "cache_read_tokens": 0}

    def emit(self, *_a, **_k) -> None: ...

    def input_summary(self) -> dict:
        return {}


@pytest.mark.parametrize("ending", [None, asyncio.CancelledError, RuntimeError])
def test_a_signed_in_voice_session_is_billed_however_it_ends(monkeypatch, ending) -> None:
    """A dropped socket ends the session by a cancel or an error, which re-raises
    past anything written after the try block; the user got free voice."""
    charged: list[dict] = []
    monkeypatch.setattr("billing.meter.charge_voice_session", lambda **kw: charged.append(kw) or 0)

    async def run_bot(*_a, **_k) -> None:
        if ending is not None:
            raise ending()

    class Log:
        async def start(self) -> bool:
            return True

        async def close(self) -> None: ...

    monkeypatch.setattr(voice_agent, "run_bot", run_bot)
    monkeypatch.setattr(voice_agent, "VoiceSessionLog", lambda _id: Log())
    monkeypatch.setattr(voice_agent, "VoiceTurnTrace", lambda *_a, **_k: _Trace())
    monkeypatch.setattr(voice_agent, "FastAPIWebsocketTransport", lambda **_k: object())
    monkeypatch.setattr(voice_agent, "FastAPIWebsocketParams", lambda **_k: object())
    monkeypatch.setattr(voice_agent, "_get_voice_tracer", lambda: None)

    async def drive(user_id: str) -> None:
        try:
            await voice_agent.start_voice_session(
                SimpleNamespace(), mode="brainstorm", user_id=user_id, thread_id=None,
                zep_user_id=None, chat_session_id=None, voice_session_id="vs-1",
            )
        except (asyncio.CancelledError, RuntimeError):
            pass
        for _ in range(50):
            if voice_agent._billing_tasks == set():
                return
            await asyncio.sleep(0.02)

    asyncio.run(drive("user-1"))
    assert [(c["user_id"], c["voiced_seconds"]) for c in charged] == [("user-1", 90.0)]
    assert charged[0]["llm_usage"]["input_tokens"] == 700
    asyncio.run(drive("guest-abc"))
    assert len(charged) == 1


@pytest.mark.asyncio
async def test_a_guest_voice_turn_is_not_answered_after_the_hourly_cap(monkeypatch) -> None:
    from pipecat.frames.frames import LLMContextFrame, LLMTextFrame
    from pipecat.processors.frame_processor import FrameDirection

    context = _context()
    context.add_message({"role": "user", "content": "Show me markets."})
    injector = ZepContextInjector(context, None, "", "brainstorm")
    processor = VoiceBrainstormToolProcessor(
        injector,
        settings=None,
        timeout_secs=1.0,
        guest_turn_claimer=lambda: False,
        guest_cap_reply="Sign in to keep going.",
    )
    pushed = []

    async def capture(frame, direction=None):
        pushed.append(frame)

    async def noop_super(self, frame, direction):
        return None

    monkeypatch.setattr(processor, "push_frame", capture)
    monkeypatch.setattr(voice_agent.FrameProcessor, "process_frame", noop_super)
    await processor.process_frame(LLMContextFrame(context), FrameDirection.DOWNSTREAM)

    texts = [f.text for f in pushed if isinstance(f, LLMTextFrame)]
    assert texts == ["Sign in to keep going."]


@pytest.mark.asyncio
async def test_voice_shape_is_not_left_without_its_memory_graph_lookup(monkeypatch) -> None:
    from chat.voice.voice_agent import (
        ShapeGraphQueryHandler,
        _shape_graph_tools,
        build_voice_system_prompt,
    )

    searches = []

    def fake_search(zep, graph_user_id, query):
        searches.append((zep, graph_user_id, query))
        return "<focused_context>Crude moves with Hormuz risk.</focused_context>"

    monkeypatch.setattr("chat.shape.agent.search_graph_for_shape", fake_search)
    zep = object()
    handler = ShapeGraphQueryHandler(zep, "graph-zep-1", timeout_secs=1.0)
    context = LLMContext(messages=[{"role": "user", "content": "What did I say about oil?"}])

    first = await handler.answer({"query": "oil"}, context)
    again = await handler.answer({"query": "crude"}, context)
    context.add_message({"role": "assistant", "content": "You tied crude to Hormuz."})
    context.add_message({"role": "user", "content": "And about gold?"})
    next_turn = await handler.answer({"query": "gold"}, context)

    assert first == next_turn == "<focused_context>Crude moves with Hormuz risk.</focused_context>"
    assert "already searched" in again
    assert searches == [(zep, "graph-zep-1", "oil"), (zep, "graph-zep-1", "gold")]
    assert [tool.name for tool in _shape_graph_tools().standard_tools] == ["query_graph"]
    assert "query_graph" in build_voice_system_prompt("shape")
    assert "query_graph" not in build_voice_system_prompt("brainstorm")


@pytest.mark.asyncio
async def test_propose_then_confirm_writes_to_zep(monkeypatch) -> None:
    context = _context()
    processor = VoiceThesisSaveProcessor(
        zep=object(),
        thread_id="thread-1",
        settings=None,
        user_id="user-1",
        chat_session_id="bs-session-1",
    )
    monkeypatch.setattr(
        "chat.brainstorm.agent.compose_thesis_for_save",
        lambda settings, history, user_message: dict(_THESIS),
    )
    assert await processor._maybe_handle("save this thesis", context) is True
    assert processor._pending is not None

    saved_calls = []
    store_calls = []

    def fake_save(zep, thread_id, memory_text, *, source):
        assert source == "thesis"
        saved_calls.append((zep, thread_id, memory_text))
        return "episode-uuid-123"

    def fake_store(**kwargs):
        store_calls.append(kwargs)
        return "thesis-1"

    monkeypatch.setattr("chat.shape.agent.save_shape_message_to_zep", fake_save)
    monkeypatch.setattr("storage.brainstorm_store.save_confirmed_thesis", fake_store)

    assert await processor._maybe_handle("yes", context) is True
    assert processor._pending is None
    assert len(saved_calls) == 1
    assert saved_calls[0][1] == "thread-1"
    assert _THESIS["statement"] in saved_calls[0][2]
    assert len(store_calls) == 1
    assert store_calls[0]["brainstorm_session_id"] == "bs-session-1"
    assert store_calls[0]["zep_episode_id"] == "episode-uuid-123"


@pytest.mark.asyncio
async def test_refusal_cancels_pending_without_writing_to_zep(monkeypatch) -> None:
    context = _context()
    processor = VoiceThesisSaveProcessor(
        zep=object(), thread_id="thread-1", settings=None, user_id="user-1"
    )
    monkeypatch.setattr(
        "chat.brainstorm.agent.compose_thesis_for_save",
        lambda settings, history, user_message: dict(_THESIS),
    )
    await processor._maybe_handle("save this thesis", context)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("must not write to Zep after a refusal")

    monkeypatch.setattr("chat.shape.agent.save_shape_message_to_zep", fail_if_called)
    assert await processor._maybe_handle("no", context) is True
    assert processor._pending is None


@pytest.mark.asyncio
async def test_unrelated_reply_drops_pending_and_falls_through(monkeypatch) -> None:
    context = _context()
    processor = VoiceThesisSaveProcessor(
        zep=object(), thread_id="thread-1", settings=None, user_id="user-1"
    )
    monkeypatch.setattr(
        "chat.brainstorm.agent.compose_thesis_for_save",
        lambda settings, history, user_message: dict(_THESIS),
    )
    await processor._maybe_handle("save this thesis", context)
    messages_before = list(context.messages)

    assert await processor._maybe_handle("what about oil prices instead?", context) is False
    assert processor._pending is None
    assert context.messages == messages_before


@pytest.mark.asyncio
async def test_no_settled_thesis_does_not_create_pending_save(monkeypatch) -> None:
    context = _context()
    processor = VoiceThesisSaveProcessor(
        zep=object(), thread_id="thread-1", settings=None, user_id="user-1"
    )
    monkeypatch.setattr(
        "chat.brainstorm.agent.compose_thesis_for_save",
        lambda settings, history, user_message: None,
    )
    assert await processor._maybe_handle("save this thesis", context) is True
    assert processor._pending is None


@pytest.mark.asyncio
async def test_zep_write_failure_clears_pending_save(monkeypatch) -> None:
    context = _context()
    processor = VoiceThesisSaveProcessor(
        zep=object(), thread_id="thread-1", settings=None, user_id="user-1"
    )
    monkeypatch.setattr(
        "chat.brainstorm.agent.compose_thesis_for_save",
        lambda settings, history, user_message: dict(_THESIS),
    )
    await processor._maybe_handle("save this thesis", context)

    def failing_save(zep, thread_id, memory_text, *, source):
        raise RuntimeError("zep unreachable")

    monkeypatch.setattr("chat.shape.agent.save_shape_message_to_zep", failing_save)
    assert await processor._maybe_handle("yes", context) is True
    assert processor._pending is None


@pytest.mark.asyncio
async def test_non_save_message_is_ignored() -> None:
    context = _context()
    processor = VoiceThesisSaveProcessor(
        zep=object(), thread_id="thread-1", settings=None, user_id="user-1"
    )
    assert await processor._maybe_handle("what's the weather like on markets today?", context) is False
    assert processor._pending is None
    assert context.messages == [{"role": "system", "content": "sys"}]


def test_brainstorm_ui_payload_shape() -> None:
    payload = brainstorm_ui_payload(
        {
            "live_sources": [{"tool": "opennews"}],
            "tool_usage": [{"tool": "opennews", "status": "ok"}],
            "ignored": "nope",
        }
    )
    assert payload == {
        "version": 1,
        "data": {
            "live_sources": [{"tool": "opennews"}],
            "tool_usage": [{"tool": "opennews", "status": "ok"}],
        },
    }
    assert brainstorm_ui_payload({}) is None


def test_voice_model_override(monkeypatch) -> None:
    monkeypatch.delenv("VOICE_AI_MODEL", raising=False)
    assert _voice_model() == "gpt-6-sol"
    monkeypatch.setenv("VOICE_AI_MODEL", "gpt-4o-mini")
    assert _voice_model() == "gpt-4o-mini"


def test_flux_uses_its_own_model_and_eot_backstop(monkeypatch) -> None:
    monkeypatch.setattr(voice_agent, "VOICE_USE_DEEPGRAM_FLUX", True)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test-key")
    monkeypatch.setenv("DEEPGRAM_MODEL", "nova-3-general")
    monkeypatch.delenv("DEEPGRAM_FLUX_MODEL", raising=False)
    monkeypatch.setenv("DEEPGRAM_EOT_THRESHOLD", "0.7")
    monkeypatch.setenv("DEEPGRAM_EOT_TIMEOUT_MS", "3500")

    stt = _build_stt()

    assert stt._settings.model == "flux-general-en"
    assert stt._settings.eot_threshold == 0.7
    assert stt._settings.eot_timeout_ms == 3500


def test_flux_invalid_eot_settings_use_safe_defaults(monkeypatch) -> None:
    monkeypatch.setattr(voice_agent, "VOICE_USE_DEEPGRAM_FLUX", True)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test-key")
    monkeypatch.setenv("DEEPGRAM_EOT_THRESHOLD", "1.2")
    monkeypatch.setenv("DEEPGRAM_EOT_TIMEOUT_MS", "400")

    stt = _build_stt()

    assert stt._settings.eot_threshold == 0.7
    assert stt._settings.eot_timeout_ms == 3500


def test_build_llm_elevates_budget_with_tools(monkeypatch) -> None:
    monkeypatch.setenv("VOICE_AI_MODEL", "gpt-4o")
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "openai")

    base = _build_llm("brainstorm", with_tools=False)
    elevated = _build_llm("brainstorm", with_tools=True)

    assert base._settings.max_tokens == DISCUSSION_MAX_TOKENS
    assert elevated._settings.max_tokens == DISCUSSION_WITH_TOOLS_MAX_TOKENS


@pytest.mark.asyncio
async def test_zep_memory_sync_persists_brainstorm_turn(monkeypatch) -> None:
    context = LLMContext(
        messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "What about Fed cuts?"},
            {"role": "assistant", "content": "The market prices a March cut."},
        ]
    )
    injector = ZepContextInjector(
        context, None, "thread-1", "brainstorm", user_id="user-1"
    )
    injector.set_tool_ui(
        live_sources=[{"tool": "opennews", "items": []}],
        market_cards=[{"question": "Fed cuts?"}],
    )
    sync = ZepMemorySync(
        context,
        zep=None,
        thread_id="thread-1",
        settings=None,
        user_id="user-1",
        mode="brainstorm",
        injector=injector,
        chat_session_id="bs-1",
    )
    appended = []

    class FakeStore:
        def append_messages(self, session_id, user_id, turns):
            appended.append((session_id, user_id, turns))

    monkeypatch.setattr("storage.brainstorm_store.get_brainstorm_store", lambda: FakeStore())
    await sync._sync()

    assert len(appended) == 1
    session_id, user_id, turns = appended[0]
    assert session_id == "bs-1"
    assert user_id == "user-1"
    assert turns[0] == ("user", "What about Fed cuts?")
    assert turns[1][0] == "assistant"
    assert turns[1][1] == "The market prices a March cut."
    assert turns[1][2]["version"] == 1
    assert "live_sources" in turns[1][2]["data"]


@pytest.mark.asyncio
async def test_a_model_reply_is_not_dropped_before_the_aggregator_records_it(monkeypatch) -> None:
    from pipecat.frames.frames import (
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        LLMTextFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection
    from pipecat.processors.frameworks.rtvi import RTVIServerMessageFrame

    context = LLMContext(
        messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Politics."},
        ]
    )
    injector = ZepContextInjector(context, None, "thread-1", "brainstorm", user_id="user-1")
    injector.set_tool_ui(markets=[{"question": "Musk endorses?"}], sort_mode="VOLUME")
    sync = ZepMemorySync(
        context,
        zep=None,
        thread_id="thread-1",
        settings=None,
        user_id="user-1",
        mode="brainstorm",
        injector=injector,
        chat_session_id="bs-1",
    )
    appended, pushed, synced = [], [], []

    class FakeStore:
        def append_messages(self, session_id, user_id, turns):
            appended.append(turns)

    async def capture_frame(frame, direction=None):
        pushed.append(frame)

    real_sync = sync._sync

    async def run_sync(streamed=None):
        synced.append(streamed)

    monkeypatch.setattr("storage.brainstorm_store.get_brainstorm_store", lambda: FakeStore())
    monkeypatch.setattr(sync, "push_frame", capture_frame)
    monkeypatch.setattr(sync, "_sync", run_sync)
    monkeypatch.setattr(voice_agent.FrameProcessor, "process_frame", lambda *a, **k: asyncio.sleep(0))
    for frame in (LLMFullResponseStartFrame(), LLMTextFrame("Leaders: "), LLMTextFrame("Musk endorses."), LLMFullResponseEndFrame()):
        await sync.process_frame(frame, FrameDirection.DOWNSTREAM)
    await asyncio.sleep(0)
    await real_sync(synced[0])

    assert appended[0][1][:2] == ("assistant", "Leaders: Musk endorses.")
    assert appended[0][1][2]["data"]["markets"] == [{"question": "Musk endorses?"}]
    ui = [f for f in pushed if isinstance(f, RTVIServerMessageFrame)]
    assert ui[-1].data == {
        "type": "brainstorm_turn_ui",
        "user_text": "Politics.",
        "data": {"markets": [{"question": "Musk endorses?"}], "sort_mode": "VOLUME"},
    }


@pytest.mark.asyncio
async def test_shape_voice_save_notifies_the_chat_and_drops_the_stale_graph(
    monkeypatch,
) -> None:
    """A saved Shape voice turn publishes its receipt and invalidates that graph."""
    from chat.shape.agent import VoiceMemoryCapture
    from pipecat.processors.frameworks.rtvi import RTVIServerMessageFrame

    context = LLMContext(
        messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Crude prices move with Hormuz risk."},
        ]
    )
    injector = ZepContextInjector(
        context, None, "thread-1", "shape", user_id="user-1"
    )
    sync = ZepMemorySync(
        context,
        zep=object(),
        thread_id="thread-1",
        settings=object(),
        user_id="user-1",
        mode="shape",
        injector=injector,
        graph_cache_key="zep-user-1",
    )
    frames = []

    async def capture_frame(frame, direction=None):
        frames.append(frame)

    sync.push_frame = capture_frame
    invalidated = []
    monkeypatch.setattr(
        "chat.shape.agent.persist_voice_turn_to_zep",
        lambda **_kwargs: VoiceMemoryCapture(
            episode_uuid="ep-1",
            memory_text="Crude prices move with Hormuz risk.",
        ),
    )
    monkeypatch.setattr(
        "graph.session_graph_cache.invalidate",
        lambda key: invalidated.append(key),
    )

    await sync._sync()

    assert invalidated == ["zep-user-1"]
    assert len(frames) == 1
    frame = frames[0]
    assert isinstance(frame, RTVIServerMessageFrame)
    assert frame.data == {
        "type": "shape_memory_saved",
        "episode_uuid": "ep-1",
        "memory_text": "Crude prices move with Hormuz risk.",
        "user_text": "Crude prices move with Hormuz risk.",
    }


@pytest.mark.asyncio
async def test_a_tool_turn_budget_does_not_leak_into_later_turns(monkeypatch) -> None:
    from pipecat.frames.frames import LLMUpdateSettingsFrame

    from core.llm import DISCUSSION_REASONING_MAX_TOKENS, DISCUSSION_WITH_TOOLS_REASONING_MAX_TOKENS

    from pipecat.services.openai.llm import OpenAILLMService

    monkeypatch.setenv("VOICE_AI_MODEL", "gpt-6-sol")

    class FakeLLM:
        Settings = OpenAILLMService.Settings

        def __init__(self) -> None:
            self._settings = OpenAILLMService.Settings(
                model="gpt-6-sol", max_completion_tokens=DISCUSSION_REASONING_MAX_TOKENS
            )

    llm = FakeLLM()
    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", user_id="user-1")
    processor = VoiceBrainstormToolProcessor(injector, settings=None, timeout_secs=1.0, llm=llm)
    pushed = []

    async def capture(frame, direction=None):
        pushed.append(frame)

    live = {"context": "<live_data>fresh</live_data>"}

    async def tools(message, **kwargs):
        return live["context"], [], [], [], []

    async def no_lookup(message, **kwargs):
        return None

    monkeypatch.setattr(processor, "push_frame", capture)
    monkeypatch.setattr("chat.brainstorm.market_lookup_flow.run_market_lookup", no_lookup)
    monkeypatch.setattr("chat.brainstorm.discussion_tools.build_discussion_tool_context_with_ui", tools)

    for context in ("<live_data>fresh</live_data>", "", ""):
        live["context"] = context
        await processor._ground("what is the latest news on the fed?")
        await processor._apply_turn_budget(processor._want_elevated)

    updates = [f.delta.max_completion_tokens for f in pushed if isinstance(f, LLMUpdateSettingsFrame)]
    assert updates == [DISCUSSION_WITH_TOOLS_REASONING_MAX_TOKENS, DISCUSSION_REASONING_MAX_TOKENS]
    assert llm._settings.max_completion_tokens == DISCUSSION_REASONING_MAX_TOKENS


@pytest.mark.asyncio
async def test_a_barge_in_does_not_leave_turn_prep_running(monkeypatch) -> None:
    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", user_id="user-1")
    processor = VoiceBrainstormToolProcessor(
        injector, settings=None, timeout_secs=60.0, hold_after_secs=30.0, hold_line="One moment."
    )
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def hanging_prep(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr("chat.brainstorm.agent.prepare_discussion_turn", hanging_prep)
    task = asyncio.create_task(processor._prepare("what moved oil today?", []))
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)

    assert cancelled.is_set()


def _configure_all_tools(monkeypatch) -> None:
    """The router only selects configured families; tests configure them all."""
    monkeypatch.setattr("chat.brainstorm.discussion_router.brainstorm_tool_enabled", lambda _t: True)
    monkeypatch.setattr("chat.brainstorm.discussion_router.brainstorm_tool_configured", lambda _t: True)


@pytest.mark.asyncio
async def test_a_conversational_turn_does_not_call_the_planner_or_graph(monkeypatch) -> None:
    trace, records = _trace()
    trace.begin_user_turn("stt")
    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm", zep_user_id="graph-1")
    processor = VoiceBrainstormToolProcessor(
        injector, settings=None, timeout_secs=1.0, zep=object(), trace=trace
    )

    def must_not_run(*args, **kwargs):
        raise AssertionError("conversational turn reached the planner or graph")

    monkeypatch.setattr("chat.brainstorm.discussion_tools.plan_brainstorm_calls", must_not_run)
    monkeypatch.setattr("graph.graph_retrieval.fetch_focused_hits_with_edges", must_not_run)
    _configure_all_tools(monkeypatch)

    from pipecat.frames.frames import LLMContextFrame
    from pipecat.tests.utils import run_test

    # Through a real pipeline, so the processor runs with Pipecat's own setup.
    contexts = []
    for text in ("Thanks. Can you say that more simply?", "Hi, can you hear me?"):
        context = _context()
        context.add_message({"role": "user", "content": text})
        contexts.append(LLMContextFrame(context))
    down, _up = await run_test(processor, frames_to_send=contexts)

    stages = [r for r in records if r["event"] == "turn_stage"]
    skipped = [s["name"] for s in stages if s["outcome"] == "skipped"]
    assert sum(isinstance(f, LLMContextFrame) for f in down) == 2
    assert skipped == ["conversational_fast_path"] * 2
    assert not {"tool_planner", "graph_retrieval", "tool"} & {s["kind"] for s in stages}


@pytest.mark.asyncio
async def test_independent_tools_do_not_run_one_after_another(monkeypatch) -> None:
    from chat.brainstorm.discussion_router import DiscussionTool

    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm")
    # Search-only families skip the planner, so the settings are never read.
    processor = VoiceBrainstormToolProcessor(injector, settings=SimpleNamespace(), timeout_secs=1.0)
    events: list[tuple[str, str]] = []

    def fetcher(name):
        async def fetch(*, message, **kwargs):
            events.append(("start", name))
            await asyncio.sleep(0)
            events.append(("end", name))
            return {"tool": name, "success": True, "data": [{"title": f"{name} row"}], "error": None}

        return fetch

    async def no_lookup(message, **kwargs):
        return None

    _configure_all_tools(monkeypatch)
    monkeypatch.setattr("chat.brainstorm.market_lookup_flow.run_market_lookup", no_lookup)
    monkeypatch.setitem(
        __import__("chat.brainstorm.discussion_tools", fromlist=["_FETCHERS"])._FETCHERS,
        DiscussionTool.OPENNEWS, fetcher("opennews"),
    )
    monkeypatch.setitem(
        __import__("chat.brainstorm.discussion_tools", fromlist=["_FETCHERS"])._FETCHERS,
        DiscussionTool.WEB, fetcher("web"),
    )

    await processor._ground("What's happening with the Fed? Search the web too.")

    starts = [i for i, (kind, _name) in enumerate(events) if kind == "start"]
    ends = [i for i, (kind, _name) in enumerate(events) if kind == "end"]
    assert {name for _kind, name in events} == {"opennews", "web"}
    assert max(starts) < min(ends)


@pytest.mark.asyncio
async def test_a_late_optional_tool_does_not_hold_back_the_answer(monkeypatch) -> None:
    from chat.brainstorm.prep_timing import PrepDeadlines

    trace, records = _trace()
    trace.begin_user_turn("stt")
    injector = ZepContextInjector(_context(), None, "thread-1", "brainstorm")
    processor = VoiceBrainstormToolProcessor(
        injector, settings=SimpleNamespace(), timeout_secs=5.0, trace=trace,
        deadlines=PrepDeadlines(planner_s=0.0, tool_s=0.0, market_data_s=0.0, graph_s=0.0),
    )

    async def hanging_vendor(name, arguments=None):
        await asyncio.Event().wait()

    async def no_lookup(message, **kwargs):
        return None

    _configure_all_tools(monkeypatch)
    monkeypatch.setattr("chat.brainstorm.market_lookup_flow.run_market_lookup", no_lookup)
    monkeypatch.setattr("chat.brainstorm.provider_adapters.call_provider_tool", hanging_vendor)

    verbatim = await processor._ground("What's the latest news headline on the Fed?")

    tool_stages = [r for r in records if r["event"] == "turn_stage" and r["kind"] == "tool"]
    assert verbatim is None
    assert tool_stages and all(s["outcome"] == "timeout" for s in tool_stages)
    assert voice_agent.LIVE_DATA_UNAVAILABLE_NOTE not in injector._tool_context
    assert "<live_data>" in injector._tool_context


@pytest.mark.asyncio
async def test_turn_prep_does_not_write_memory_or_history(monkeypatch) -> None:
    context = _context()
    context.add_message({"role": "user", "content": "What's the latest news on oil?"})
    injector = ZepContextInjector(context, None, "thread-1", "brainstorm")
    processor = VoiceBrainstormToolProcessor(injector, settings=None, timeout_secs=1.0)
    before = [dict(m) for m in context.messages]

    def no_writes(*args, **kwargs):
        raise AssertionError("turn preparation wrote durable state")

    async def tools(message, **kwargs):
        return "<live_data>oil headlines</live_data>", [], [{"tool": "opennews"}], [], []

    async def no_lookup(message, **kwargs):
        return None

    _configure_all_tools(monkeypatch)
    monkeypatch.setattr("storage.brainstorm_store.get_brainstorm_store", no_writes)
    monkeypatch.setattr("chat.shape.agent.save_shape_message_to_zep", no_writes)
    monkeypatch.setattr("chat.brainstorm.market_lookup_flow.run_market_lookup", no_lookup)
    monkeypatch.setattr("chat.brainstorm.discussion_tools.build_discussion_tool_context_with_ui", tools)

    await processor._ground("What's the latest news on oil?")

    assert context.messages == before
    assert "oil headlines" in injector._tool_context


@pytest.mark.asyncio
async def test_identical_in_flight_lookups_are_not_fetched_twice() -> None:
    from chat.brainstorm import prep_timing

    now = {"t": 0.0}
    cache = prep_timing.PrepCache(clock=lambda: now["t"])
    calls: list[str] = []
    gate = asyncio.Event()

    async def fetch():
        calls.append("fetch")
        await gate.wait()
        return {"success": True, "data": [1]}

    def lookup():
        return prep_timing.cached("tool", "search_news", {"q": "oil"}, "opennews", fetch,
                                  ok=lambda r: r["success"])

    token = prep_timing.activate(prep_timing.PrepContext(cache=cache))
    try:
        first = asyncio.ensure_future(lookup())
        second = asyncio.ensure_future(lookup())
        await asyncio.sleep(0)
        gate.set()
        results = await asyncio.gather(first, second)
        await lookup()
        now["t"] = 121.0
        await lookup()
    finally:
        prep_timing.deactivate(token)

    assert results[0] == results[1] == {"success": True, "data": [1]}
    assert calls == ["fetch", "fetch"]


def _spoken(text: str, *, append: bool):
    """A TTS text frame as the TTS emits it while speaking ``text``."""
    from pipecat.frames.frames import TTSTextFrame

    frame = TTSTextFrame(text, aggregated_by="sentence")
    frame.append_to_context = append
    return frame


@pytest.mark.asyncio
async def test_later_turns_are_not_sent_to_the_llm_without_earlier_ones(monkeypatch) -> None:
    from pipecat.frames.frames import (
        LLMContextFrame,
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        TranscriptionFrame,
        TTSStartedFrame,
        TTSStoppedFrame,
        UserStartedSpeakingFrame,
        UserStoppedSpeakingFrame,
    )
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.tests.utils import run_test

    from chat.voice.voice_agent import VoiceHistoryTrimProcessor, _push_synthetic_assistant_reply

    monkeypatch.setattr(voice_agent, "VOICE_USE_DEEPGRAM_FLUX", True)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test-key")
    context = LLMContext(messages=[{"role": "system", "content": "sys"}])
    strategies = voice_agent._user_turn_strategies(_build_stt())

    def aggregators():
        # The conversation lives in the shared context; each step gets a fresh pair.
        user, assistant = LLMContextAggregatorPair(
            context, user_params=LLMUserAggregatorParams(vad_analyzer=None, **strategies)
        )
        return user, assistant

    trim = VoiceHistoryTrimProcessor(context, "brainstorm")

    def user_turn(text):
        return [UserStartedSpeakingFrame(), TranscriptionFrame(text, "u", "t", finalized=True),
                UserStoppedSpeakingFrame()]

    pushed = []

    class Recorder:
        async def push_frame(self, frame, direction=None):
            pushed.append(frame)

    await run_test(aggregators()[0], frames_to_send=user_turn("save this thesis"))
    await _push_synthetic_assistant_reply(Recorder(), context, "Here is the thesis I would save.")
    await run_test(
        aggregators()[1],
        frames_to_send=[
            TTSStartedFrame(context_id="hold"),
            _spoken("One moment, pulling live data.", append=False),
            TTSStoppedFrame(context_id="hold"),
            LLMFullResponseStartFrame(),
            _spoken("Here is the thesis I would save.", append=True),
            LLMFullResponseEndFrame(),
        ],
    )
    down, _up = await run_test(aggregators()[0], frames_to_send=user_turn("yes"))
    trim._apply_trim()

    roles = [m["role"] for m in context.messages]
    contents = [voice_agent._message_text(m.get("content", "")) or "" for m in context.messages]
    assert any(isinstance(f, LLMContextFrame) for f in down)
    assert roles == ["system", "user", "assistant", "user"]
    assert contents.count("Here is the thesis I would save.") == 1
    assert not any("One moment" in c for c in contents)


@pytest.mark.asyncio
async def test_first_spoken_segment_is_not_cut_mid_clause() -> None:
    from pipecat.utils.text.base_text_aggregator import AggregationType

    aggregator = voice_agent._first_clause_aggregator(AggregationType.SENTENCE)
    tokens = ("Gold has rallied for six straight sessions now", ", mostly because", " real yields",
              " fell again.", " Next sentence", " follows here.")
    spoken = []
    for token in tokens:
        async for aggregation in aggregator.aggregate(token):
            spoken.append(aggregation.text)
    tail = await aggregator.flush()

    assert spoken[0] == "Gold has rallied for six straight sessions now,"
    assert "".join(spoken).strip().endswith("real yields fell again.")
    assert voice_agent._first_clause_cut("Short, then more") is None
    assert tail is None or tail.text.strip() in ("Next sentence follows here.", "")


@pytest.mark.asyncio
async def test_hold_preemption_does_not_truncate_the_answer() -> None:
    from pipecat.frames.frames import (
        InterruptionFrame,
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        TTSAudioRawFrame,
        TTSStartedFrame,
        TTSStoppedFrame,
    )
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
    from pipecat.tests.utils import run_test

    trace, _records = _trace()
    trace.begin_user_turn("stt")
    trace.end_of_turn()
    context = LLMContext(messages=[{"role": "system", "content": "sys"},
                                   {"role": "user", "content": "latest on oil?"}])
    _user, assistant = LLMContextAggregatorPair(context)

    def started(context_id, append):
        frame = TTSStartedFrame(context_id=context_id)
        frame.append_to_context = append
        return frame

    def audio(context_id):
        return TTSAudioRawFrame(audio=bytes(9600), sample_rate=24000, num_channels=1,
                                context_id=context_id)

    pipeline = Pipeline([
        voice_agent.HoldPreemptionGate(trace),
        voice_agent.VoiceTurnLatencyProcessor("tts_output", trace),
        voice_agent.VoiceTurnLatencyProcessor("output", trace),
        assistant,
    ])
    down, _up = await run_test(
        pipeline,
        frames_to_send=[
            started("hold", False), audio("hold"), _spoken("One moment.", append=False),
            TTSStoppedFrame(context_id="hold"),
            LLMFullResponseStartFrame(), started("answer", True), audio("answer"),
            _spoken("Oil is up two percent.", append=True), TTSStoppedFrame(context_id="answer"),
            LLMFullResponseEndFrame(),
        ],
    )

    kinds = [type(f).__name__ for f in down]
    assert trace.counters["hold_preempted"] == 1
    assert kinds.index("InterruptionFrame") < len(kinds) - kinds[::-1].index("TTSAudioRawFrame") - 1
    assert [m["content"] for m in context.messages if m["role"] == "assistant"] == [
        "Oil is up two percent."
    ]
    assert InterruptionFrame in [type(f) for f in down]

