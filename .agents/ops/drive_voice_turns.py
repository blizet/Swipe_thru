"""Drive synthetic voice turns through a running ``/ws/voice`` server and time them.

Plays scripted, synthesized utterances (never recorded or private audio) over the
same protobuf WebSocket the browser uses. Audio is paced in real time, with
continuous silence between utterances like an open microphone, so turn
detection sees what it sees in production. Per turn it records client-side
timings on one monotonic clock:

- speech end -> user-stopped-speaking / final transcript / bot-llm-started
- speech end -> first bot audio of any kind (a hold line counts here)
- speech end -> first *answer* audio: the server's ``answer_audio_start``
  marker when the server sends one, else the first audio after
  ``bot-llm-started`` (which also works against servers without the marker)
- user-stopped-speaking messages per turn (a duplicate turn signal shows as 2)

Idempotent: synthesized prompts are cached by content hash under the system
temp dir and reused. Each run writes one summary JSON there and nothing in the
repo; no transcript or bot text is stored, only timings, counts and a word
error rate. ``--dry-run`` prints the plan, the server's own routing of every
prompt, and env-var presence, and opens no socket.

CI must not run this. It needs a live server and Cartesia for prompt
synthesis, and the server spends Deepgram/Foundry/Cartesia budget per turn.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import subprocess
import sys
import tempfile
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlparse

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=False)
# The same import roots the Procfile gives the server.
for _root in ("services/unified-mcp/src", "packages/vendors/src", "packages/formatting/src",
              "packages/contracts/src", "app"):
    sys.path.insert(0, str(ROOT / _root))

BENCH_DIR = Path(tempfile.gettempdir()) / "conduence-voice-bench"
SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
LEAD_IN_S = 0.25
CARTESIA_URL = "https://api.cartesia.ai/tts/bytes"
CARTESIA_VERSION = "2026-03-01"


@dataclass(frozen=True)
class Prompt:
    key: str
    text: str


# Every prompt is in scope for the guardrail. Tool/no-tool is decided by the
# server's own deterministic router at plan time (see ``_routing``), not here.
BRAINSTORM_SCRIPT = (
    Prompt("greet", "Hi, can you hear me okay?"),
    Prompt("fed_news", "What's the latest news on the Fed's next rate decision?"),
    Prompt("simplify", "Thanks. Can you say that more simply?"),
    Prompt("active_markets", "Show me the most active prediction markets right now."),
    Prompt("why", "Why does that matter for someone holding a position?"),
    Prompt("recap", "Summarize what we've discussed so far in two sentences."),
)
SHAPE_SCRIPT = (
    Prompt("greet", "Hi, can you hear me okay?"),
    Prompt("belief", "I think gold keeps rising while real yields stay negative."),
    Prompt("recall", "What do you remember about my view on gold?"),
    Prompt("simplify", "Can you say that more simply?"),
)
BARGE_IN_PROMPT = Prompt("barge_in", "Sorry, stop there. Just give me the short version.")


# ── synthesis ────────────────────────────────────────────────────────────────


def _cache_path(text: str, voice_id: str, model: str) -> Path:
    digest = hashlib.sha1(f"{model}|{voice_id}|{SAMPLE_RATE}|{text}".encode()).hexdigest()[:16]
    return BENCH_DIR / "corpus" / f"{digest}.pcm"


def synthesize_pcm(text: str, *, voice_id: str, model: str) -> bytes:
    """16 kHz mono PCM16 for ``text``, from cache when already synthesized."""
    path = _cache_path(text, voice_id, model)
    if path.is_file():
        return path.read_bytes()
    import httpx

    api_key = (os.getenv("CARTESIA_API_KEY") or "").strip()
    if not api_key:
        raise SystemExit("CARTESIA_API_KEY is required to synthesize prompts")
    response = httpx.post(
        CARTESIA_URL,
        headers={
            "Cartesia-Version": CARTESIA_VERSION,
            "X-API-Key": api_key,
            "Content-Type": "application/json",
        },
        json={
            "model_id": model,
            "transcript": text,
            "voice": {"mode": "id", "id": voice_id},
            "output_format": {
                "container": "raw",
                "encoding": "pcm_s16le",
                "sample_rate": SAMPLE_RATE,
            },
        },
        timeout=60.0,
    )
    response.raise_for_status()
    pcm = response.content
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pcm)
    return pcm


def speech_bounds(pcm: bytes, *, frame_ms: int = 10) -> tuple[float, float]:
    """First and last voiced instants of ``pcm`` in seconds (energy threshold)."""
    import numpy as np

    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    step = SAMPLE_RATE * frame_ms // 1000
    frames = len(samples) // step
    if frames == 0:
        return 0.0, 0.0
    rms = np.sqrt(np.mean(samples[: frames * step].reshape(frames, step) ** 2, axis=1))
    threshold = max(float(rms.max()) * 0.05, 100.0)
    voiced = np.nonzero(rms > threshold)[0]
    if len(voiced) == 0:
        return 0.0, 0.0
    return voiced[0] * frame_ms / 1000, (voiced[-1] + 1) * frame_ms / 1000


def lead_in(pcm: bytes) -> bytes:
    return bytes(int(SAMPLE_RATE * LEAD_IN_S) * SAMPLE_WIDTH) + pcm


# ── word error rate (local, no dependency) ──────────────────────────────────


def _words(text: str) -> list[str]:
    cleaned = "".join(ch.lower() if ch.isalnum() or ch in " '" else " " for ch in text)
    return cleaned.split()


def word_error_rate(reference: str, hypothesis: str) -> float | None:
    ref, hyp = _words(reference), _words(hypothesis)
    if not ref:
        return None
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h))
        prev = cur
    return prev[-1] / len(ref)


# ── percentiles ─────────────────────────────────────────────────────────────


def percentile(values: list[float], q: float) -> float | None:
    """Linear-interpolated percentile (numpy's default), ``None`` when empty."""
    data = sorted(v for v in values if v is not None and math.isfinite(v))
    if not data:
        return None
    if len(data) == 1:
        return data[0]
    pos = (len(data) - 1) * q / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    return data[lo] + (data[hi] - data[lo]) * (pos - lo)


# ── protocol ────────────────────────────────────────────────────────────────


def _audio_message(pcm: bytes) -> bytes:
    import pipecat.frames.protobufs.frames_pb2 as pb

    frame = pb.Frame()
    frame.audio.audio = pcm
    frame.audio.sample_rate = SAMPLE_RATE
    frame.audio.num_channels = 1
    return frame.SerializeToString()


def _rtvi_message(kind: str, data: dict | None = None) -> bytes:
    import pipecat.frames.protobufs.frames_pb2 as pb

    frame = pb.Frame()
    frame.message.data = json.dumps(
        {"label": "rtvi-ai", "type": kind, "id": uuid.uuid4().hex[:8], "data": data or {}}
    )
    return frame.SerializeToString()


class MicStream:
    """Real-time paced microphone: queued utterances, silence otherwise.

    Chunk ``k`` carries stream time ``[k*d, (k+1)*d)`` and is sent at
    ``t0 + (k+1)*d``, as a browser recorder does once a chunk fills, so the
    chunking delay is part of what the server sees.
    """

    def __init__(self, ws, *, chunk_ms: int, clock=time.perf_counter) -> None:
        self._ws = ws
        self._clock = clock
        self.chunk_s = chunk_ms / 1000
        self._chunk_bytes = int(SAMPLE_RATE * self.chunk_s) * SAMPLE_WIDTH
        self._pending = bytearray()
        self._sent_bytes = 0
        self.t0: float | None = None
        self.send_intervals_ms: deque[float] = deque(maxlen=20000)

    def wall_time(self, stream_byte: int) -> float:
        assert self.t0 is not None
        return self.t0 + stream_byte / (SAMPLE_RATE * SAMPLE_WIDTH)

    def enqueue(self, pcm: bytes) -> int:
        """Queue ``pcm`` after everything already queued; return its stream offset."""
        offset = self._sent_bytes + len(self._pending)
        self._pending.extend(pcm)
        return offset

    async def run(self) -> None:
        self.t0 = self._clock()
        k = 0
        last_send: float | None = None
        while True:
            chunk = bytes(self._pending[: self._chunk_bytes])
            del self._pending[: self._chunk_bytes]
            if len(chunk) < self._chunk_bytes:
                chunk += bytes(self._chunk_bytes - len(chunk))
            target = self.t0 + (k + 1) * self.chunk_s
            delay = target - self._clock()
            if delay > 0:
                await asyncio.sleep(delay)
            await self._ws.send(_audio_message(chunk))
            now = self._clock()
            if last_send is not None:
                self.send_intervals_ms.append((now - last_send) * 1000)
            last_send = now
            self._sent_bytes += len(chunk)
            k += 1


@dataclass
class TurnRecord:
    session: int
    turn: int
    prompt: str
    tools_expected: bool
    barge_in: bool = False
    status: str = "pending"
    t_speech_start: float = 0.0
    t_speech_end: float = 0.0
    user_started_msgs: int = 0
    user_stopped_msgs: int = 0
    server_turn_index: int | None = None
    user_stopped_ms: float | None = None
    final_transcript_ms: float | None = None
    wer: float | None = None
    llm_started_ms: float | None = None
    llm_first_text_ms: float | None = None
    first_audio_ms: float | None = None
    hold_audio: bool = False
    answer_audio_ms: float | None = None
    answer_marker: bool = False
    answer_end_ms: float | None = None
    interrupted_audio_stop_ms: float | None = None
    _finals: list[str] = field(default_factory=list, repr=False)
    _llm_seen: bool = field(default=False, repr=False)
    _answer_seen: bool = field(default=False, repr=False)
    _last_audio: float = field(default=0.0, repr=False)

    def rel(self, now: float) -> float:
        return round((now - self.t_speech_end) * 1000, 1)


class Session:
    def __init__(self, ws, mic: MicStream, *, index: int, clock=time.perf_counter) -> None:
        self._ws = ws
        self.mic = mic
        self.index = index
        self._clock = clock
        self.turn: TurnRecord | None = None
        self.bot_ready = asyncio.Event()
        self.turn_done = asyncio.Event()
        self.answer_started = asyncio.Event()
        self.closed_reason: str | None = None
        # A server that marks answer audio is trusted exclusively: without the
        # marker, audio after bot-llm-started may still be the hold line.
        self.markers_supported = False

    async def receive(self) -> None:
        import pipecat.frames.protobufs.frames_pb2 as pb

        try:
            async for raw in self._ws:
                now = self._clock()
                if isinstance(raw, str):
                    continue
                frame = pb.Frame.FromString(raw)
                which = frame.WhichOneof("frame")
                if which == "audio":
                    self._on_audio(now)
                elif which == "message":
                    try:
                        self._on_message(now, json.loads(frame.message.data))
                    except ValueError:
                        continue
        except Exception as exc:  # noqa: BLE001 — a closed socket ends the run
            self.closed_reason = f"{type(exc).__name__}"
        finally:
            self.turn_done.set()
            self.bot_ready.set()

    def _on_audio(self, now: float) -> None:
        turn = self.turn
        if turn is None or now < turn.t_speech_end:
            return
        turn._last_audio = now
        if turn.first_audio_ms is None:
            turn.first_audio_ms = turn.rel(now)
            if not turn._llm_seen and not turn.answer_marker:
                turn.hold_audio = True
        is_answer = turn.answer_marker if self.markers_supported else turn._llm_seen
        if not turn._answer_seen and is_answer:
            turn._answer_seen = True
            turn.answer_audio_ms = turn.rel(now)
            self.answer_started.set()

    def _on_message(self, now: float, msg: dict) -> None:
        kind = msg.get("type")
        data = msg.get("data") or {}
        if kind == "bot-ready":
            self.bot_ready.set()
            return
        turn = self.turn
        if turn is None:
            return
        if kind == "user-started-speaking":
            turn.user_started_msgs += 1
        elif kind == "user-stopped-speaking":
            turn.user_stopped_msgs += 1
            if turn.user_stopped_ms is None and now >= turn.t_speech_start:
                turn.user_stopped_ms = turn.rel(now)
        elif kind == "user-transcription" and data.get("final"):
            turn._finals.append(str(data.get("text") or ""))
            if turn.final_transcript_ms is None:
                turn.final_transcript_ms = turn.rel(now)
        elif kind == "bot-llm-started" and now >= turn.t_speech_end:
            turn._llm_seen = True
            if turn.llm_started_ms is None:
                turn.llm_started_ms = turn.rel(now)
        elif kind == "bot-llm-text" and turn._llm_seen and turn.llm_first_text_ms is None:
            turn.llm_first_text_ms = turn.rel(now)
        elif kind == "bot-stopped-speaking" and turn._answer_seen:
            turn.answer_end_ms = turn.rel(now)
            self.turn_done.set()
        elif kind == "bot-interrupted" and turn.barge_in and turn.interrupted_audio_stop_ms is None:
            turn.interrupted_audio_stop_ms = round((now - turn.t_speech_start) * 1000, 1)
        elif kind == "server-message":
            self._on_server_message(now, data if isinstance(data, dict) else {})

    def _on_server_message(self, now: float, data: dict) -> None:
        if data.get("type") == "voice_turn":
            self.markers_supported = True
        turn = self.turn
        if turn is None or data.get("type") != "voice_turn":
            return
        if data.get("event") == "user_turn_started" and turn.server_turn_index is None:
            index = data.get("turn_index")
            turn.server_turn_index = index if isinstance(index, int) else None
        elif data.get("event") == "answer_audio_start" and now >= turn.t_speech_end:
            turn.answer_marker = True


async def _run_turn(
    session: Session,
    record: TurnRecord,
    pcm: bytes,
    *,
    timeout_s: float,
    reference: str,
) -> TurnRecord:
    start_s, end_s = speech_bounds(pcm)
    session.turn_done.clear()
    session.answer_started.clear()
    offset = session.mic.enqueue(pcm)
    bps = SAMPLE_RATE * SAMPLE_WIDTH
    record.t_speech_start = session.mic.wall_time(offset + int(start_s * bps))
    record.t_speech_end = session.mic.wall_time(offset + int(end_s * bps))
    session.turn = record
    try:
        await asyncio.wait_for(session.turn_done.wait(), timeout=timeout_s)
        record.status = "ok" if record.answer_end_ms is not None else (
            session.closed_reason or "no_answer"
        )
    except asyncio.TimeoutError:
        record.status = "timeout"
    record.wer = word_error_rate(reference, " ".join(record._finals))
    return record


def _routing(prompts: list[Prompt]) -> dict[str, bool]:
    """The server's own deterministic call: does this prompt fetch live data?"""
    from chat.brainstorm.discussion_router import resolve_discussion_tool_selection
    from chat.brainstorm.market_lookup import classify_lookup

    out: dict[str, bool] = {}
    for prompt in prompts:
        tools, _ = resolve_discussion_tool_selection(prompt.text)
        out[prompt.key] = bool(tools) or classify_lookup(prompt.text) is not None
    return out


async def _run_session(args, index: int, script: list[Prompt], audio: dict[str, bytes],
                       routing: dict[str, bool]) -> list[TurnRecord]:
    import websockets

    params = {"mode": args.mode, "voice_session_id": str(uuid.uuid4())}
    token = (os.getenv(args.token_env) or "").strip() if args.token_env else ""
    if token:
        params["token"] = token
    url = f"{args.url}?{urlencode(params)}"
    records: list[TurnRecord] = []
    async with websockets.connect(url, max_size=None, open_timeout=30) as ws:
        mic = MicStream(ws, chunk_ms=args.client_chunk_ms)
        session = Session(ws, mic, index=index)
        receiver = asyncio.create_task(session.receive())
        sender = asyncio.create_task(mic.run())
        try:
            await ws.send(_rtvi_message(
                "client-ready",
                {"version": "2.0.0", "about": {"library": "conduence-drive-voice-turns"}},
            ))
            await asyncio.wait_for(session.bot_ready.wait(), timeout=60)
            await asyncio.sleep(args.gap_s)
            for turn_no, prompt in enumerate(script, 1):
                record = TurnRecord(index, turn_no, prompt.key, routing.get(prompt.key, False))
                await _run_turn(session, record, audio[prompt.key],
                                timeout_s=args.turn_timeout_s, reference=prompt.text)
                records.append(record)
                if session.closed_reason:
                    break
                await asyncio.sleep(args.gap_s)
            if args.barge_in and not session.closed_reason:
                records.append(await _barge_in(session, args, audio, routing, len(records) + 1))
        finally:
            sender.cancel()
            receiver.cancel()
            await asyncio.gather(sender, receiver, return_exceptions=True)
    return records


async def _barge_in(session: Session, args, audio: dict[str, bytes], routing: dict[str, bool],
                    turn_no: int) -> TurnRecord:
    """Ask a tool question, then talk over its answer one second in."""
    lead = TurnRecord(session.index, turn_no, "fed_news", routing.get("fed_news", True))
    session.turn_done.clear()
    session.answer_started.clear()
    task = asyncio.create_task(_run_turn(session, lead, audio["fed_news"],
                                         timeout_s=args.turn_timeout_s, reference=""))
    try:
        await asyncio.wait_for(session.answer_started.wait(), timeout=args.turn_timeout_s)
    except asyncio.TimeoutError:
        task.cancel()
        lead.status = "timeout"
        return lead
    await asyncio.sleep(1.0)
    task.cancel()
    record = TurnRecord(session.index, turn_no, BARGE_IN_PROMPT.key,
                        routing.get(BARGE_IN_PROMPT.key, False), barge_in=True)
    return await _run_turn(session, record, audio[BARGE_IN_PROMPT.key],
                           timeout_s=args.turn_timeout_s, reference=BARGE_IN_PROMPT.text)


METRICS = (
    ("user_stopped_ms", "speech end -> user-stopped msg"),
    ("final_transcript_ms", "speech end -> final transcript"),
    ("llm_started_ms", "speech end -> bot-llm-started"),
    ("llm_first_text_ms", "speech end -> first LLM text"),
    ("first_audio_ms", "speech end -> first audio (any, incl. hold)"),
    ("answer_audio_ms", "speech end -> first answer audio"),
    ("answer_end_ms", "speech end -> answer finished"),
    ("interrupted_audio_stop_ms", "barge-in speech start -> bot-interrupted"),
)


def summarize(records: list[TurnRecord]) -> dict:
    groups: dict[str, list[TurnRecord]] = {
        "all": records,
        "tool": [r for r in records if r.tools_expected and not r.barge_in],
        "no_tool": [r for r in records if not r.tools_expected and not r.barge_in],
        "first_turn": [r for r in records if r.turn == 1],
        "later_turn": [r for r in records if r.turn > 1 and not r.barge_in],
    }
    out: dict = {}
    for name, rows in groups.items():
        block: dict = {"n_turns": len(rows),
                       "status": {s: sum(r.status == s for r in rows)
                                  for s in sorted({r.status for r in rows})}}
        for key, _ in METRICS:
            values = [getattr(r, key) for r in rows if getattr(r, key) is not None]
            block[key] = {
                "n": len(values),
                "p50": percentile(values, 50),
                "p95": percentile(values, 95),
                "p99": percentile(values, 99),
            }
        stopped = [r.user_stopped_msgs for r in rows if r.status == "ok"]
        block["user_stopped_msgs_per_turn"] = {
            "mean": round(sum(stopped) / len(stopped), 2) if stopped else None,
            "max": max(stopped) if stopped else None,
        }
        wers = [r.wer for r in rows if r.wer is not None]
        block["wer_mean"] = round(sum(wers) / len(wers), 3) if wers else None
        block["hold_audio_turns"] = sum(r.hold_audio for r in rows)
        out[name] = block
    return out


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:,.0f}"


def render(summary: dict) -> str:
    lines = []
    for group, block in summary.items():
        if not block["n_turns"]:
            continue
        lines.append(f"\n### {group} (turns={block['n_turns']}, status={block['status']}, "
                     f"hold_audio_turns={block['hold_audio_turns']}, "
                     f"user_stopped_msgs/turn={block['user_stopped_msgs_per_turn']}, "
                     f"wer_mean={block['wer_mean']})")
        lines.append("| metric | n | p50 ms | p95 ms | p99 ms |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for key, label in METRICS:
            cell = block[key]
            if not cell["n"]:
                continue
            lines.append(f"| {label} | {cell['n']} | {_fmt(cell['p50'])} | "
                         f"{_fmt(cell['p95'])} | {_fmt(cell['p99'])} |")
    return "\n".join(lines)


def _git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                                       text=True).strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--url", default="ws://127.0.0.1:8765/ws/voice")
    parser.add_argument("--mode", choices=("brainstorm", "shape"), default="brainstorm")
    parser.add_argument("--sessions", type=int, default=6)
    parser.add_argument("--client-chunk-ms", type=int, default=16,
                        help="mic chunk size; the browser default is 16 ms (512 bytes)")
    parser.add_argument("--token-env", default="",
                        help="env var holding a signed-in token; unset runs a guest session")
    parser.add_argument("--label", default="run")
    parser.add_argument("--gap-s", type=float, default=1.5)
    parser.add_argument("--turn-timeout-s", type=float, default=90.0)
    parser.add_argument("--barge-in", action="store_true",
                        help="end each session with one turn that talks over the answer")
    args = parser.parse_args(argv)

    script = list(SHAPE_SCRIPT if args.mode == "shape" else BRAINSTORM_SCRIPT)
    prompts = [*script, BARGE_IN_PROMPT] if args.barge_in else script
    routing = _routing(prompts)
    voice_id = (os.getenv("CARTESIA_VOICE_ID") or os.getenv("CARTESIA_MODEL") or "").strip()
    model = (os.getenv("CARTESIA_TTS_MODEL") or "sonic-3.5").strip()
    out_dir = BENCH_DIR / "drive"
    plan = {
        "url": args.url,
        "mode": args.mode,
        "sessions": args.sessions,
        "turns_per_session": len(script) + (1 if args.barge_in else 0),
        "client_chunk_ms": args.client_chunk_ms,
        "auth": "token" if args.token_env and os.getenv(args.token_env) else "guest",
        "prompts": [{"key": p.key, "tools_expected": routing[p.key],
                     "cached": _cache_path(p.text, voice_id, model).is_file()} for p in prompts],
        "CARTESIA_API_KEY_set": bool((os.getenv("CARTESIA_API_KEY") or "").strip()),
        "CARTESIA_VOICE_ID_set": bool(voice_id),
        "output": str(out_dir),
    }
    print(json.dumps(plan, indent=2))
    if args.dry_run:
        return 0
    if args.mode == "shape" and plan["auth"] == "guest":
        raise SystemExit("Shape voice needs --token-env with a signed-in token")
    if not voice_id:
        raise SystemExit("CARTESIA_VOICE_ID is required to synthesize prompts")
    audio = {p.key: lead_in(synthesize_pcm(p.text, voice_id=voice_id, model=model))
             for p in prompts}

    started = datetime.now(timezone.utc)
    records: list[TurnRecord] = []
    for index in range(1, args.sessions + 1):
        try:
            records.extend(asyncio.run(_run_session(args, index, script, audio, routing)))
        except Exception as exc:  # noqa: BLE001 — report and keep the other sessions
            print(f"session {index} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"session {index}/{args.sessions} done ({len(records)} turns so far)",
              file=sys.stderr)

    summary = summarize(records)
    result = {
        "label": args.label,
        "started_utc": started.isoformat(),
        "git_sha": _git_sha(),
        "server_host": urlparse(args.url).netloc,
        "mode": args.mode,
        "client_chunk_ms": args.client_chunk_ms,
        "platform": platform.platform(),
        "summary": summary,
        "turns": [{k: v for k, v in asdict(r).items() if not k.startswith("_")}
                  for r in records],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{args.label}-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(render(summary))
    print(f"\nwrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
