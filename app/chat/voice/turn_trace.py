"""Content-free latency trace for the turns of one voice session.

One ``VoiceTurnTrace`` per session owns turn identity: a turn starts when the
STT service reports the start of user speech, and every later observation
(guardrail, prep stages, LLM, TTS, the socket write, the browser's playback)
is attributed to that turn by id, not inferred from frame order. Durations
use the injected monotonic clock; ``timestamp_utc`` is only for correlating
with other logs.

Hold-line audio is tracked apart from the answer. A TTS context whose
``append_to_context`` is false is the hold line, and its audio can never set
the answer's first-audio milestone or close the turn.

Every record passes ``sanitize_fields``: keys come from an allowlist and a
string value must be a short token with no whitespace, so transcript, prompt
or answer text cannot reach telemetry even by mistake.

No Pipecat import here, so the logic is unit-testable without a pipeline.
"""
from __future__ import annotations

import hashlib
import math
import re
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = 2

#: Backend milestones, roughly in pipeline order.
MILESTONES = frozenset(
    {
        "server_first_voiced_audio",
        "stt_start_of_turn",
        "stt_first_interim",
        "stt_eager_end_of_turn",
        "stt_end_of_turn",
        "stt_final_transcript",
        "user_turn_finalized",
        "guardrail_started",
        "guardrail_completed",
        "prep_started",
        "prep_completed",
        "prompt_started",
        "prompt_completed",
        "llm_request_started",
        "llm_first_text",
        "llm_first_speakable",
        "llm_completed",
        "tts_first_answer_text",
        "tts_first_answer_audio",
        "answer_audio_sent",
        "answer_playback_finished",
        "hold_started",
        "hold_audio_first",
        "hold_audio_sent",
    }
)
#: Browser milestones, already converted to the server's monotonic clock.
BROWSER_MILESTONES = frozenset(
    {
        "browser_speech_started",
        "browser_first_mic_frame",
        "browser_speech_stopped",
        "browser_last_mic_frame",
        "browser_answer_audio_received",
        "browser_playback_started",
        "browser_playback_completed",
        "browser_playback_interrupted",
    }
)
STAGE_KINDS = frozenset(
    {
        "guardrail",
        "prep",
        "market_lookup",
        "graph_retrieval",
        "tool_planner",
        "tool",
        "market_data",
        "wallet_lookup",
        "context_assembly",
        "prompt",
        "memory_write",
    }
)
STAGE_OUTCOMES = frozenset(
    {"ok", "timeout", "error", "cancelled", "cache_hit", "skipped", "inflight_dedup"}
)
STATUSES = frozenset(
    {"success", "blocked", "error", "cancelled", "interrupted", "timeout", "incomplete"}
)

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/@+-]{0,96}$")

#: Every field a voice telemetry record may carry. Anything else is dropped.
ALLOWED_FIELDS = frozenset(
    {
        # envelope
        "schema", "timestamp_utc", "t_mono_ms", "event", "session_id",
        # session dimensions
        "conversation_id", "user_ref", "mode", "stt_provider", "stt_model",
        "llm_provider", "llm_model", "llm_host", "tts_provider", "tts_model",
        "client_region", "client_device", "chunk_arm", "hold_policy",
        "stt_encoding", "stt_sample_rate", "tts_encoding", "tts_sample_rate",
        "transport_out_rate", "browser_output_rate", "resample_count",
        # turn identity and flags
        "turn_id", "turn_index", "first_turn", "tools_required", "fallback",
        "answer_source", "audio_kind", "status", "source", "resumed_after_eot",
        # milestones and stages
        "milestone", "since_turn_start_ms", "stage", "kind", "name", "outcome",
        "started_ms", "duration_ms",
        # lifecycle
        "reason", "close_code", "elapsed_from_session_ms", "duration_ms_total",
        "count", "lag_ms", "provider", "state", "idle_s",
        # llm configuration and size metrics
        "reasoning_effort", "max_completion_tokens", "has_function_tools",
        "context_messages", "user_msgs", "assistant_msgs", "system_msgs",
        "system_chars", "history_chars", "graph_context_chars", "focused_chars",
        "tool_context_chars", "total_input_chars", "est_input_tokens",
        "prompt_tokens", "completion_tokens", "reasoning_tokens", "finish_reason",
        "retries",
        # stt detail
        "eot_confidence", "eot_audio_lag_ms", "chunk_ms_p50", "chunk_ms_p95",
        "interarrival_jitter_ms_p95", "frames_in",
        # browser transport
        "rtt_ms", "clock_offset_ms", "buffered_amount", "send_interval_jitter_ms",
        "network_type", "conversation_id_match", "metric", "latency_ms", "marker_ordering",
        # summaries
        "milestones_ms", "durations_ms", "stages", "counters", "metrics",
    }
)
#: Nested dict fields whose own keys are checked against the token pattern.
_NESTED_FIELDS = frozenset({"milestones_ms", "durations_ms", "stages", "counters", "metrics"})


def _clean_value(value: Any) -> tuple[bool, Any]:
    if value is None or isinstance(value, bool):
        return True, value
    if isinstance(value, (int, float)):
        return True, round(value, 1) if isinstance(value, float) else value
    if isinstance(value, str):
        return (True, value) if _TOKEN_RE.match(value) else (False, None)
    return False, None


def sanitize_fields(fields: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Fields safe to log, and the names of the ones that were dropped."""
    clean: dict[str, Any] = {}
    rejected: list[str] = []
    for key, value in fields.items():
        if key not in ALLOWED_FIELDS:
            rejected.append(key)
            continue
        if key in _NESTED_FIELDS and isinstance(value, dict):
            nested: dict[str, Any] = {}
            for inner_key, inner_value in value.items():
                ok, cleaned = _clean_value(inner_value)
                if ok and _TOKEN_RE.match(str(inner_key)):
                    nested[str(inner_key)] = cleaned
                else:
                    rejected.append(f"{key}.{inner_key}")
            clean[key] = nested
            continue
        ok, cleaned = _clean_value(value)
        if ok:
            clean[key] = cleaned
        else:
            rejected.append(key)
    return clean, rejected


def user_ref(user_id: str | None) -> str | None:
    """A stable, non-reversible handle for correlating one user's sessions."""
    if not user_id:
        return None
    return hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:12]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class SessionDimensions:
    """What every record of a session carries, so any slice can be computed."""

    session_id: str
    mode: str
    conversation_id: str | None = None
    user_ref: str | None = None
    stt_provider: str = "deepgram"
    stt_model: str = ""
    llm_provider: str = ""
    llm_model: str = ""
    llm_host: str = ""
    tts_provider: str = ""
    tts_model: str = ""
    client_region: str = "unknown"
    client_device: str = "unknown"
    chunk_arm: str = ""
    hold_policy: str = ""

    def fields(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v not in (None, "")}


class AudioLedger:
    """Bytes of hold and answer audio pushed toward the socket vs written to it.

    The output transport writes audio in order, so the first answer byte goes
    out once every byte queued ahead of it has gone. Segments are merged while
    the kind and turn stay the same; an interruption drops everything queued.
    """

    def __init__(self) -> None:
        self._segments: deque[list] = deque()  # [kind, turn_index, remaining, started]
        #: Bytes written to the socket, by (kind, turn); a flush does not undo them.
        self.sent_bytes: Counter[tuple[str, int]] = Counter()

    def reset(self) -> None:
        self._segments.clear()

    def pending(self, kind: str) -> int:
        return sum(seg[2] for seg in self._segments if seg[0] == kind)

    def pushed(self, kind: str, turn_index: int, nbytes: int) -> None:
        if nbytes <= 0:
            return
        last = self._segments[-1] if self._segments else None
        if last is not None and last[0] == kind and last[1] == turn_index:
            last[2] += nbytes
            return
        self._segments.append([kind, turn_index, nbytes, False])

    def serialized(self, nbytes: int) -> list[tuple[str, int]]:
        """Consume ``nbytes`` written; return (kind, turn) of segments begun now."""
        begun: list[tuple[str, int]] = []
        while nbytes > 0 and self._segments:
            seg = self._segments[0]
            if not seg[3]:
                seg[3] = True
                begun.append((seg[0], seg[1]))
            take = min(nbytes, seg[2])
            seg[2] -= take
            nbytes -= take
            self.sent_bytes[(seg[0], seg[1])] += take
            if seg[2] <= 0:
                self._segments.popleft()
        return begun


@dataclass
class TurnState:
    turn_id: str
    index: int
    started: float
    first_turn: bool
    source: str
    marks: dict[str, float] = field(default_factory=dict)
    tools_required: bool | None = None
    fallback: bool = False
    answer_source: str = "llm"
    blocked: bool = False
    resumed_after_eot: bool = False
    stages: list[tuple[str, str, float, float, str]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    user_started_frames: int = 0
    user_stopped_frames: int = 0
    end_of_turns: int = 0
    hold_pending_at_answer: bool = False


class VoiceTurnTrace:
    """Turn identity, milestones, stages and counters for one voice session."""

    def __init__(
        self,
        dims: SessionDimensions,
        emit: Callable[[dict[str, Any]], None],
        *,
        clock: Callable[[], float] = time.perf_counter,
        wall: Callable[[], datetime] = _utc_now,
        premature_window_s: float = 1.5,
        keep_closed: int = 8,
    ) -> None:
        self.dims = dims
        self._emit_raw = emit
        self._clock = clock
        self._wall = wall
        self._t0 = clock()
        self._premature_window_s = premature_window_s
        self.turn: TurnState | None = None
        self.turn_index = 0
        self.counters: Counter[str] = Counter()
        self.ledger = AudioLedger()
        self._context_kind: dict[str, tuple[str, int]] = {}
        self._closed: deque[TurnState] = deque(maxlen=keep_closed)
        self._last_eot: tuple[int, float] | None = None
        self._clock_offset_ms: float | None = None
        self._best_rtt_ms: float | None = None
        self._seen_frame_ids: deque[int] = deque(maxlen=64)
        self.last_tts_audio_at: float | None = None
        #: Called when the output reports a flush (the hold preemption gate waits on it).
        self.on_output_flushed: Callable[[], None] | None = None
        # Server-side voice activity on the input audio, for speech-end timing.
        self._voiced_onset: float | None = None
        self._last_voiced: float | None = None
        self._last_frame: float | None = None
        self.chunk_ms: deque[float] = deque(maxlen=4096)
        self.gap_ms: deque[float] = deque(maxlen=4096)
        self.loop_lag_ms: deque[float] = deque(maxlen=4096)
        # What the session used, summed over every turn, for billing. The deques
        # above are bounded samples; these are exact totals.
        self._voiced_ms = 0.0
        self._llm_input_tokens = 0
        self._llm_output_tokens = 0
        self._llm_cache_read_tokens = 0

    # ── billable usage ───────────────────────────────────────────────────

    def voiced_seconds(self) -> float:
        """Seconds of input audio that carried speech, not connected time."""
        return self._voiced_ms / 1000.0

    def add_llm_usage(self, *, input_tokens: int, output_tokens: int, cache_read_tokens: int) -> None:
        self._llm_input_tokens += max(0, int(input_tokens or 0))
        self._llm_output_tokens += max(0, int(output_tokens or 0))
        self._llm_cache_read_tokens += max(0, int(cache_read_tokens or 0))

    def llm_usage(self) -> dict[str, int]:
        return {
            "input_tokens": self._llm_input_tokens,
            "output_tokens": self._llm_output_tokens,
            "cache_read_tokens": self._llm_cache_read_tokens,
        }

    # ── emission ─────────────────────────────────────────────────────────

    def now(self) -> float:
        return self._clock()

    def emit(self, event: str, **fields: Any) -> None:
        record = {
            "schema": SCHEMA_VERSION,
            "timestamp_utc": self._wall().isoformat(),
            "t_mono_ms": round((self._clock() - self._t0) * 1000, 1),
            "session_id": self.dims.session_id,
            "event": event,
            **self.dims.fields(),
            **fields,
        }
        clean, rejected = sanitize_fields(record)
        if rejected:
            self.counters["telemetry_rejected_fields"] += len(rejected)
        self._emit_raw(clean)

    def _turn_fields(self, turn: TurnState) -> dict[str, Any]:
        return {
            "turn_id": turn.turn_id,
            "turn_index": turn.index,
            "first_turn": turn.first_turn,
            "tools_required": turn.tools_required,
            "fallback": turn.fallback,
        }

    # ── turn identity ────────────────────────────────────────────────────

    def start_turn(self, source: str = "stt") -> TurnState:
        """A new user turn: the STT heard speech start (or a fallback signal)."""
        now = self._clock()
        previous = self.turn
        if previous is not None:
            self._close(previous, self._status_on_new_turn(previous, now), now)
        self.turn_index += 1
        turn = TurnState(
            turn_id=uuid.uuid4().hex,
            index=self.turn_index,
            started=now,
            first_turn=self.turn_index == 1,
            source=source,
        )
        self.turn = turn
        self._mark(turn, "stt_start_of_turn", now)
        return turn

    def _status_on_new_turn(self, previous: TurnState, now: float) -> str:
        if "answer_audio_sent" in previous.marks or "tts_first_answer_audio" in previous.marks:
            if "answer_playback_finished" in previous.marks:
                return "blocked" if previous.blocked else "success"
            self.counters["interrupted_bot_turns"] += 1
            return "interrupted"
        eot = previous.marks.get("stt_end_of_turn")
        if eot is not None and now - eot <= self._premature_window_s:
            previous.resumed_after_eot = True
            self.counters["premature_end_of_turn_suspected"] += 1
        return "cancelled"

    def begin_user_turn(self, source: str) -> tuple[TurnState, bool]:
        """Start a turn unless one is already open and still listening.

        The STT's start-of-turn and the aggregator's turn-started event both
        call this for the same utterance; only the first creates the turn. A
        turn that already reached end-of-turn is finished listening, so the
        next start is a new turn. Returns the turn and whether it is new.
        """
        turn = self.turn
        if turn is not None and "stt_end_of_turn" not in turn.marks:
            if source != turn.source:
                return turn, False
            self.counters["duplicate_user_turn_start"] += 1
            return turn, False
        turn = self.start_turn(source=source)
        now = turn.started
        if self._voiced_onset is not None and now - self._voiced_onset <= 5.0:
            turn.marks.setdefault("server_first_voiced_audio", self._voiced_onset)
            turn.metrics["onset_to_start_of_turn_ms"] = round((now - self._voiced_onset) * 1000, 1)
        return turn, True

    def ensure_turn(self) -> TurnState:
        if self.turn is None:
            self.counters["implicit_turn_starts"] += 1
            return self.start_turn(source="implicit")
        return self.turn

    def end_of_turn(self, **metrics: Any) -> None:
        """The STT decided the user finished. A second one without a new start
        is a duplicate, not a new turn."""
        turn = self.ensure_turn()
        turn.end_of_turns += 1
        if turn.end_of_turns > 1:
            self.counters["duplicate_end_of_turn"] += 1
            return
        now = self._clock()
        turn.metrics.update({k: v for k, v in metrics.items() if v is not None})
        if self._last_voiced is not None and now - self._last_voiced <= 10.0:
            turn.metrics["server_speech_end_to_eot_ms"] = round((now - self._last_voiced) * 1000, 1)
        self._last_eot = (turn.index, now)
        self._mark(turn, "stt_end_of_turn", now)

    def turn_resumed(self) -> None:
        self.counters["turn_resumed"] += 1

    # ── input audio ─────────────────────────────────────────────────────

    def input_audio(self, chunk_ms: float, voiced: bool, *, silence_gap_s: float = 0.3) -> None:
        """One input frame reached the server. ``voiced`` is an energy check.

        An onset is the first voiced frame after ``silence_gap_s`` of silence;
        the last voiced frame before end-of-turn is the server's view of when
        the user stopped speaking (network and chunking included).
        """
        now = self._clock()
        if self._last_frame is not None:
            self.gap_ms.append((now - self._last_frame) * 1000)
        self._last_frame = now
        self.chunk_ms.append(chunk_ms)
        self.counters["frames_in"] += 1
        if not voiced:
            return
        self._voiced_ms += max(0.0, chunk_ms)
        if self._last_voiced is None or now - self._last_voiced > silence_gap_s:
            self._voiced_onset = now
        self._last_voiced = now

    def loop_lag(self, lag_ms: float) -> None:
        self.loop_lag_ms.append(lag_ms)
        if lag_ms > 100:
            self.counters["event_loop_lag_over_100ms"] += 1
            self.emit("event_loop_lag", lag_ms=lag_ms)

    def input_summary(self) -> dict[str, Any]:
        """Chunk size and arrival jitter of the audio that reached STT."""
        chunks = sorted(self.chunk_ms)
        gaps = sorted(self.gap_ms)
        out: dict[str, Any] = {"frames_in": self.counters.get("frames_in", 0)}
        if chunks:
            out["chunk_ms_p50"] = _pct(chunks, 50)
            out["chunk_ms_p95"] = _pct(chunks, 95)
        if gaps:
            median = _pct(gaps, 50)
            out["interarrival_jitter_ms_p95"] = _pct(sorted(abs(g - median) for g in gaps), 95)
        lags = sorted(self.loop_lag_ms)
        if lags:
            out["lag_ms"] = _pct(lags, 95)
        return out

    def user_turn_frame(self, started: bool, *, frame_id: int | None = None) -> None:
        """A user started/stopped-speaking frame. Seen at several taps, so the
        frame id dedups; two *different* frames in one turn are a duplicate
        turn signal (the browser would count the turn twice)."""
        if frame_id is not None:
            if frame_id in self._seen_frame_ids:
                return
            self._seen_frame_ids.append(frame_id)
        turn = self.turn
        if turn is None:
            return
        if started:
            turn.user_started_frames += 1
            if turn.user_started_frames > 1:
                self.counters["duplicate_user_started_frames"] += 1
        else:
            turn.user_stopped_frames += 1
            if turn.user_stopped_frames > 1:
                self.counters["duplicate_user_stopped_frames"] += 1

    # ── milestones ───────────────────────────────────────────────────────

    _IMPLICIT_START = frozenset(
        {"stt_first_interim", "stt_final_transcript", "user_turn_finalized", "server_first_voiced_audio"}
    )

    def mark(self, milestone: str, **fields: Any) -> bool:
        """Record the first occurrence of ``milestone`` in the current turn."""
        if milestone not in MILESTONES:
            raise ValueError(f"unknown milestone {milestone!r}")
        turn = self.turn
        if turn is None:
            if milestone not in self._IMPLICIT_START:
                self.counters["orphan_marks"] += 1
                return False
            turn = self.ensure_turn()
        return self._mark(turn, milestone, self._clock(), **fields)

    def _mark(self, turn: TurnState, milestone: str, now: float, **fields: Any) -> bool:
        if milestone in turn.marks:
            return False
        turn.marks[milestone] = now
        self.emit(
            "turn_milestone",
            milestone=milestone,
            since_turn_start_ms=(now - turn.started) * 1000,
            **self._turn_fields(turn),
            **fields,
        )
        return True

    def set_flags(self, **flags: Any) -> None:
        turn = self.turn
        if turn is None:
            return
        for key in ("tools_required", "fallback", "answer_source", "blocked"):
            if key in flags and flags[key] is not None:
                setattr(turn, key, flags[key])

    def set_metrics(self, **metrics: Any) -> None:
        if self.turn is not None:
            self.turn.metrics.update({k: v for k, v in metrics.items() if v is not None})

    def record_stage(
        self,
        kind: str,
        name: str,
        started: float,
        ended: float,
        outcome: str = "ok",
    ) -> None:
        """A timed stage of the current turn (guardrail, a tool, the planner)."""
        if kind not in STAGE_KINDS or outcome not in STAGE_OUTCOMES:
            raise ValueError(f"unknown stage {kind!r}/{outcome!r}")
        turn = self.turn
        if turn is None:
            self.counters["orphan_stages"] += 1
            return
        turn.stages.append((kind, name, started, ended, outcome))
        if outcome in ("timeout", "error"):
            self.counters[f"{kind}_{outcome}"] += 1
        if outcome in ("cache_hit", "inflight_dedup"):
            self.counters[outcome] += 1
        self.emit(
            "turn_stage",
            kind=kind,
            name=name,
            outcome=outcome,
            started_ms=(started - turn.started) * 1000,
            duration_ms=(ended - started) * 1000,
            **self._turn_fields(turn),
        )

    # ── TTS and socket audio ─────────────────────────────────────────────

    def tts_started(self, context_id: str | None, append_to_context: bool) -> None:
        """A TTS context opened. ``append_to_context`` false means the hold line."""
        turn = self.turn
        if turn is None or not context_id:
            return
        kind = "answer" if append_to_context else "hold"
        self._context_kind[context_id] = (kind, turn.index)
        if kind == "hold":
            self._mark(turn, "hold_started", self._clock())

    def tts_text(self, *, hold: bool) -> None:
        turn = self.turn
        if turn is not None and not hold:
            self._mark(turn, "tts_first_answer_text", self._clock())

    def tts_audio(self, context_id: str | None, nbytes: int) -> None:
        """TTS produced audio. Only answer-context audio counts as the answer."""
        turn = self.turn
        if turn is None:
            return
        kind, turn_index = self._context_kind.get(context_id or "", ("answer", turn.index))
        if turn_index != turn.index:
            self.counters["stale_audio_produced"] += 1
            return
        now = self._clock()
        self.last_tts_audio_at = now
        if kind == "hold":
            self._mark(turn, "hold_audio_first", now, audio_kind="hold")
        elif "tts_first_answer_audio" not in turn.marks:
            turn.hold_pending_at_answer = self.ledger.pending("hold") > 0
            self._mark(turn, "tts_first_answer_audio", now, audio_kind="answer")
        self.ledger.pushed(kind, turn_index, nbytes)

    def audio_serialized(self, nbytes: int) -> bool:
        """``nbytes`` of audio reached the socket. True when this chunk carries
        the current turn's first answer byte, so the caller can mark it."""
        answer_started = False
        turn = self.turn
        for kind, turn_index in self.ledger.serialized(nbytes):
            if turn is None or turn_index != turn.index:
                self.counters["stale_audio_sent"] += 1
                continue
            now = self._clock()
            if kind == "hold":
                self._mark(turn, "hold_audio_sent", now, audio_kind="hold")
            elif self._mark(turn, "answer_audio_sent", now, audio_kind="answer"):
                answer_started = True
        return answer_started

    def interrupted(self) -> None:
        """Queued output was flushed (barge-in): nothing pending will be sent."""
        self.ledger.reset()
        self.counters["output_flushes"] += 1
        if self.on_output_flushed is not None:
            self.on_output_flushed()

    def bot_stopped_speaking(self) -> None:
        """Playback went quiet. The turn closes only once the whole answer was
        produced, so a gap between sentences does not end it early."""
        turn = self.turn
        if turn is None or "answer_audio_sent" not in turn.marks:
            return
        if "llm_completed" not in turn.marks and turn.answer_source != "synthetic":
            return
        if self.ledger.pending("answer"):
            return
        now = self._clock()
        self._mark(turn, "answer_playback_finished", now)
        self._close(turn, "blocked" if turn.blocked else "success", now)

    # ── browser observations ─────────────────────────────────────────────

    def mono_ms(self) -> float:
        """Milliseconds since this trace started, the clock browser pings use."""
        return round((self._clock() - self._t0) * 1000, 1)

    def clock_sample(self, rtt_ms: float, offset_ms: float) -> None:
        """Keep the offset from the lowest-RTT ping: its error is at most RTT/2."""
        if self._best_rtt_ms is None or rtt_ms < self._best_rtt_ms:
            self._best_rtt_ms = rtt_ms
            self._clock_offset_ms = offset_ms

    def ingest_browser_telemetry(self, payload: Any) -> int:
        """Apply one validated browser batch; return the milestones accepted.

        Shape: ``{"clock": [{"rtt_ms", "offset_ms"}], "events": [{"turn_id",
        "milestone", "t_ms"}], "transport": {...}, "device", "network_type",
        "conversation_id_match"}``. Anything malformed is dropped, not raised.
        """
        if not isinstance(payload, dict):
            return 0
        for sample in (payload.get("clock") or [])[:16]:
            if isinstance(sample, dict):
                rtt, offset = _finite(sample.get("rtt_ms")), _finite(sample.get("offset_ms"))
                if rtt is not None and offset is not None and 0 <= rtt <= 60_000:
                    self.clock_sample(rtt, offset)
        device = payload.get("device")
        if device in ("mobile", "desktop"):
            self.dims.client_device = device
        if isinstance(payload.get("conversation_id_match"), bool):
            match = payload["conversation_id_match"]
            if not match:
                self.counters["conversation_id_mismatch"] += 1
            self.emit("browser_session", conversation_id_match=match)
        transport = payload.get("transport")
        if isinstance(transport, dict):
            fields = {
                key: _finite(transport.get(key))
                for key in ("rtt_ms", "buffered_amount", "send_interval_jitter_ms")
            }
            network = transport.get("network_type")
            if isinstance(network, str) and _TOKEN_RE.match(network):
                fields["network_type"] = network
            self.emit("browser_transport", **{k: v for k, v in fields.items() if v is not None})
        accepted = 0
        for event in (payload.get("events") or [])[:64]:
            if not isinstance(event, dict):
                continue
            t_ms = _finite(event.get("t_ms"))
            turn_id, milestone = event.get("turn_id"), event.get("milestone")
            if t_ms is None or not isinstance(turn_id, str) or not isinstance(milestone, str):
                continue
            if self.browser_milestone(turn_id, milestone, t_ms):
                accepted += 1
        return accepted

    def set_clock_offset(self, offset_ms: float) -> None:
        """Server-minus-browser clock offset from the lowest-RTT ping."""
        self._clock_offset_ms = offset_ms

    def browser_milestone(self, turn_id: str, milestone: str, browser_ms: float) -> bool:
        """A browser milestone at browser time ``browser_ms`` for ``turn_id``."""
        if milestone not in BROWSER_MILESTONES or self._clock_offset_ms is None:
            return False
        turn = self._find(turn_id)
        if turn is None:
            self.counters["browser_unknown_turn"] += 1
            return False
        server_s = (browser_ms + self._clock_offset_ms) / 1000 + self._t0
        if milestone in turn.marks:
            return False
        turn.marks[milestone] = server_s
        self.emit(
            "turn_milestone",
            milestone=milestone,
            source="browser",
            since_turn_start_ms=(server_s - turn.started) * 1000,
            **self._turn_fields(turn),
        )
        if milestone in ("browser_playback_completed", "browser_playback_interrupted"):
            self.emit("turn_browser_summary", **self._turn_fields(turn),
                      durations_ms=browser_durations(turn.marks))
        return True

    def _find(self, turn_id: str) -> TurnState | None:
        if self.turn is not None and self.turn.turn_id == turn_id:
            return self.turn
        return next((t for t in self._closed if t.turn_id == turn_id), None)

    # ── closing ──────────────────────────────────────────────────────────

    def _close(self, turn: TurnState, status: str, now: float) -> None:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        if self.turn is turn:
            self.turn = None
        self._closed.append(turn)
        counters = {
            "user_started_frames": turn.user_started_frames,
            "user_stopped_frames": turn.user_stopped_frames,
            "end_of_turns": turn.end_of_turns,
        }
        self.emit(
            "turn_summary",
            status=status,
            answer_source=turn.answer_source,
            resumed_after_eot=turn.resumed_after_eot,
            source=turn.source,
            duration_ms_total=(now - turn.started) * 1000,
            milestones_ms={k: (v - turn.started) * 1000 for k, v in turn.marks.items()},
            durations_ms=turn_durations(turn),
            stages=stage_totals(turn.stages),
            counters=counters,
            metrics=turn.metrics,
            **self._turn_fields(turn),
        )

    def close(self) -> None:
        """Session end: an open turn is incomplete."""
        if self.turn is not None:
            self._close(self.turn, "incomplete", self._clock())


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _pct(sorted_values: list[float], q: float) -> float:
    pos = (len(sorted_values) - 1) * q / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    return round(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo), 1)


def _span(marks: dict[str, float], start: str, end: str) -> float | None:
    if start in marks and end in marks:
        return (marks[end] - marks[start]) * 1000
    return None


def turn_durations(turn: TurnState) -> dict[str, float]:
    """The derived spans every report slices on. Missing marks are omitted."""
    m = turn.marks
    spans = {
        "eot_to_finalized_ms": _span(m, "stt_end_of_turn", "user_turn_finalized"),
        "start_to_first_interim_ms": _span(m, "stt_start_of_turn", "stt_first_interim"),
        "guardrail_ms": _span(m, "guardrail_started", "guardrail_completed"),
        "guardrail_end_to_llm_start_ms": _span(m, "guardrail_completed", "llm_request_started"),
        "prep_ms": _span(m, "prep_started", "prep_completed"),
        "prompt_ms": _span(m, "prompt_started", "prompt_completed"),
        "llm_first_text_ms": _span(m, "llm_request_started", "llm_first_text"),
        "llm_first_speakable_ms": _span(m, "llm_request_started", "llm_first_speakable"),
        "llm_total_ms": _span(m, "llm_request_started", "llm_completed"),
        "tts_text_to_first_audio_ms": _span(m, "tts_first_answer_text", "tts_first_answer_audio"),
        "tts_audio_to_sent_ms": _span(m, "tts_first_answer_audio", "answer_audio_sent"),
        "eot_to_answer_sent_ms": _span(m, "stt_end_of_turn", "answer_audio_sent"),
        "eot_to_hold_sent_ms": _span(m, "stt_end_of_turn", "hold_audio_sent"),
        "guardrail_end_to_answer_sent_ms": _span(m, "guardrail_completed", "answer_audio_sent"),
        "guardrail_end_to_llm_first_text_ms": _span(m, "guardrail_completed", "llm_first_text"),
    }
    guardrail = spans["guardrail_ms"]
    total = spans["eot_to_answer_sent_ms"]
    if total is not None:
        spans["eot_to_answer_sent_ex_guardrail_ms"] = total - (guardrail or 0.0)
    if turn.hold_pending_at_answer:
        spans["answer_waited_for_hold_ms"] = spans["tts_audio_to_sent_ms"]
    # A negative span means a milestone landed in the wrong turn; drop it.
    return {k: round(v, 1) for k, v in spans.items() if v is not None and v >= 0}


def browser_durations(marks: dict[str, float]) -> dict[str, float]:
    spans = {
        "browser_speech_end_to_playback_ms": _span(
            marks, "browser_speech_stopped", "browser_playback_started"
        ),
        "browser_receive_to_playback_ms": _span(
            marks, "browser_answer_audio_received", "browser_playback_started"
        ),
        "answer_backend_to_browser_ms": _span(
            marks, "answer_audio_sent", "browser_answer_audio_received"
        ),
        "browser_speech_start_to_first_frame_ms": _span(
            marks, "browser_speech_started", "browser_first_mic_frame"
        ),
        "browser_speech_end_to_eot_ms": _span(marks, "browser_speech_stopped", "stt_end_of_turn"),
    }
    guardrail = _span(marks, "guardrail_started", "guardrail_completed")
    total = spans["browser_speech_end_to_playback_ms"]
    if total is not None:
        spans["browser_speech_end_to_playback_ex_guardrail_ms"] = total - (guardrail or 0.0)
    return {k: round(v, 1) for k, v in spans.items() if v is not None}


def stage_totals(stages: list[tuple[str, str, float, float, str]]) -> dict[str, float]:
    """Per stage kind: summed and longest duration, plus timeouts/errors seen."""
    totals: dict[str, float] = {}
    for kind, _name, started, ended, outcome in stages:
        ms = (ended - started) * 1000
        totals[f"{kind}_ms_sum"] = round(totals.get(f"{kind}_ms_sum", 0.0) + ms, 1)
        totals[f"{kind}_ms_max"] = round(max(totals.get(f"{kind}_ms_max", 0.0), ms), 1)
        totals[f"{kind}_n"] = totals.get(f"{kind}_n", 0) + 1
        if outcome != "ok":
            totals[f"{kind}_{outcome}"] = totals.get(f"{kind}_{outcome}", 0) + 1
    return totals
