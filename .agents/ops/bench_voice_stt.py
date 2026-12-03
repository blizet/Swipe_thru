"""A/B Deepgram Flux and Nova-3 + Silero turn detection on one synthetic corpus.

Each utterance is synthesized once from a fixed script (Cartesia TTS, cached
under the system temp dir; never recorded or private audio) and streamed in
real time through an in-process Pipecat pipeline built like production:

    [server chunker?] -> STT -> user aggregator (turn strategies) -> recorder

Flux runs with the voice agent's own Flux settings and external turn
strategies; Nova-3 with the same settings and Silero VAD the Nova fallback
uses. Arms cross the STT with the chunk sizes that reach it:

    A  client 16 ms, no server batching (today's browser default)
    B  client 16 ms, server batching to 80 ms
    C  client 80 ms, no server batching (Deepgram's recommendation for Flux)
    D  client 80 ms, server batching to 80 ms (detects double buffering)

Per utterance and arm it records, on one monotonic clock from the known
speech offsets of the synthesized audio: speech onset -> first interim,
speech end -> final transcript, speech end -> turn finalized (the context
frame the LLM would receive), false termination (a turn finalized inside a
designed mid-sentence pause), failure to terminate (no turn within 6 s of the
end), word error rate against the script, and provider errors. Categories:
short commands, long analytical questions, mid-sentence pauses, a late
finisher, numbers, tickers, company names, alternate-accent voices, and
mixed synthetic noise. Barge-in is measured by ``drive_voice_turns.py``.

Idempotent: synthesis is cached and reused; each run writes one JSON of
timings (no transcript text) under the system temp dir. ``--dry-run`` prints
the plan, corpus and cache state and opens no connection. CI must not run
this: it spends Deepgram and Cartesia budget.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=False)
for _root in ("services/unified-mcp/src", "packages/vendors/src", "packages/formatting/src",
              "packages/contracts/src", "app"):
    sys.path.insert(0, str(ROOT / _root))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from drive_voice_turns import (  # noqa: E402 — same-directory helper, after path setup
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    percentile,
    speech_bounds,
    synthesize_pcm,
    word_error_rate,
)

OUT_DIR = Path(tempfile.gettempdir()) / "conduence-voice-bench" / "stt"
WARMUP_S = 1.5
TAIL_S = 6.0
NOISE_SNR_DB = 15.0


@dataclass(frozen=True)
class Script:
    key: str
    category: str
    segments: tuple[str, ...]
    pause_s: float = 0.0


SCRIPTS = (
    Script("short_go_on", "short", ("Go on.",)),
    Script("short_again", "short", ("Say that again.",)),
    Script("short_thanks", "short", ("Thanks, that helps.",)),
    Script("short_price", "short", ("What's the price now?",)),
    Script("long_fed", "long", ("If the Fed holds rates in December but signals two cuts next year, "
                                "how should I think about the odds on the March meeting market?",)),
    Script("long_ceasefire", "long", ("Walk me through why the ceasefire market moved eight points "
                                      "overnight when the headlines barely changed.",)),
    Script("long_smart_money", "long", ("Compare the smart money positioning on the election market "
                                        "with what the order book is showing right now.",)),
    Script("pause_mispriced", "mid_pause", ("I think the market is mispriced",
                                            "because the vote was delayed last week."), 1.2),
    Script("pause_gold", "mid_pause", ("What would make you change",
                                       "your view on gold this quarter?"), 1.0),
    Script("late_oil", "late_finisher", ("My thesis is that oil stays above eighty dollars until",
                                         "the summer driving season ends."), 2.0),
    Script("numbers_inflation", "numbers", ("Is two point five percent inflation already priced "
                                            "into the ten year at four point three percent?",)),
    Script("tickers_earnings", "tickers", ("How did NVDA, TSLA and AAPL react after earnings?",)),
    Script("companies_week", "companies", ("What are people saying about Anthropic, OpenAI and "
                                           "Nvidia this week?",)),
)
ARMS = {
    "flux-c16": ("flux", 16, 0),
    "flux-c16-s80": ("flux", 16, 80),
    "flux-c80": ("flux", 80, 0),
    "flux-c80-s80": ("flux", 80, 80),
    "nova-c16": ("nova", 16, 0),
    "nova-c80": ("nova", 80, 0),
}


@dataclass
class Utterance:
    key: str
    category: str
    reference: str
    pcm: bytes
    speech_start_s: float
    speech_end_s: float
    pause_window: tuple[float, float] | None
    voice: str


@dataclass
class Result:
    arm: str
    key: str
    category: str
    voice: str
    first_interim_ms: float | None = None
    final_ms: float | None = None
    turn_ms: float | None = None
    false_termination: bool = False
    failed_to_terminate: bool = False
    wer: float | None = None
    errors: int = 0
    turns: int = 0
    _finals: list[str] = field(default_factory=list, repr=False)


# ── corpus ──────────────────────────────────────────────────────────────────


def _silence(seconds: float) -> bytes:
    return bytes(int(SAMPLE_RATE * seconds) * SAMPLE_WIDTH)


def _accent_voices(limit: int = 2) -> list[str]:
    """Up to ``limit`` English Cartesia voices described with an accent."""
    import httpx

    key = (os.getenv("CARTESIA_API_KEY") or "").strip()
    if not key:
        return []
    cache = OUT_DIR.parent / "corpus" / "accent_voices.json"
    if cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8"))[:limit]
    try:
        response = httpx.get("https://api.cartesia.ai/voices",
                             headers={"X-API-Key": key, "Cartesia-Version": "2026-03-01"},
                             params={"limit": 100}, timeout=30)
        response.raise_for_status()
        body = response.json()
        voices = body.get("data", body) if isinstance(body, dict) else body
    except Exception:  # noqa: BLE001 — accents are optional variety
        return []
    cues = ("british", "indian", "australian", "irish", "scottish", "southern", "accent")
    picked = [v["id"] for v in voices if isinstance(v, dict)
              and str(v.get("language", "en")).startswith("en")
              and any(c in f"{v.get('name', '')} {v.get('description', '')}".lower() for c in cues)]
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(picked[:6]), encoding="utf-8")
    return picked[:limit]


def _with_noise(pcm: bytes, seed: int) -> bytes:
    """Mix pink-ish noise at NOISE_SNR_DB over the speech level (deterministic)."""
    import numpy as np

    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    rng = np.random.default_rng(seed)
    white = rng.standard_normal(len(samples)).astype(np.float32)
    pink = np.convolve(white, np.ones(16, dtype=np.float32) / 16, mode="same")
    speech_rms = float(np.sqrt(np.mean(samples[np.abs(samples) > 200] ** 2))) if samples.size else 0
    noise_rms = float(np.sqrt(np.mean(pink ** 2))) or 1.0
    scale = speech_rms / (10 ** (NOISE_SNR_DB / 20)) / noise_rms
    mixed = np.clip(samples + pink * scale, -32768, 32767).astype(np.int16)
    return mixed.tobytes()


def build_corpus(*, voice_id: str, model: str, accents: list[str]) -> list[Utterance]:
    bps = SAMPLE_RATE * SAMPLE_WIDTH
    out: list[Utterance] = []

    def assemble(script: Script, voice: str, tag: str, noisy: bool = False) -> Utterance:
        parts = [_silence(WARMUP_S)]
        offset_s = WARMUP_S
        bounds = []
        for i, text in enumerate(script.segments):
            pcm = synthesize_pcm(text, voice_id=voice, model=model)
            start, end = speech_bounds(pcm)
            bounds.append((offset_s + start, offset_s + end))
            parts.append(pcm)
            offset_s += len(pcm) / bps
            if i < len(script.segments) - 1:
                parts.append(_silence(script.pause_s))
                offset_s += script.pause_s
        parts.append(_silence(TAIL_S))
        pcm = b"".join(parts)
        if noisy:
            pcm = _with_noise(pcm, seed=len(out))
        window = (bounds[0][1], bounds[1][0]) if len(bounds) > 1 else None
        return Utterance(
            key=f"{script.key}{tag}", category=script.category if not tag else f"{script.category}{tag}",
            reference=" ".join(script.segments), pcm=pcm, speech_start_s=bounds[0][0],
            speech_end_s=bounds[-1][1], pause_window=window, voice=voice[:8],
        )

    for script in SCRIPTS:
        out.append(assemble(script, voice_id, ""))
    for script in SCRIPTS:
        if script.category in ("short", "long"):
            out.append(assemble(script, voice_id, "+noise", noisy=True))
            for accent in accents:
                out.append(assemble(script, accent, "+accent"))
    return out


# ── pipeline ────────────────────────────────────────────────────────────────


def _stt(kind: str):
    from pipecat.services.deepgram.stt import DeepgramSTTService

    from chat.voice import voice_agent

    key = os.environ["DEEPGRAM_API_KEY"]
    if kind == "flux":
        from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService

        return DeepgramFluxSTTService(
            api_key=key,
            settings=DeepgramFluxSTTService.Settings(
                model=os.getenv("DEEPGRAM_FLUX_MODEL", "flux-general-en").strip() or "flux-general-en",
                keyterm=voice_agent._stt_keyterms(),
                eot_threshold=float(os.getenv("DEEPGRAM_EOT_THRESHOLD", "0.7")),
                eot_timeout_ms=int(os.getenv("DEEPGRAM_EOT_TIMEOUT_MS", "3500")),
            ),
        )
    return DeepgramSTTService(
        api_key=key,
        settings=DeepgramSTTService.Settings(
            model=os.getenv("DEEPGRAM_MODEL", "nova-3-general"),
            language=os.getenv("DEEPGRAM_LANGUAGE", "en"),
            punctuate=True,
            smart_format=True,
            interim_results=True,
            keyterm=voice_agent._stt_keyterms(),
        ),
    )


async def run_one(arm: str, utterance: Utterance) -> Result:
    from pipecat.frames.frames import (
        EndFrame,
        ErrorFrame,
        InputAudioRawFrame,
        InterimTranscriptionFrame,
        LLMContextFrame,
        TranscriptionFrame,
    )
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.worker import PipelineParams, PipelineWorker
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
    from pipecat.workers.runner import WorkerRunner

    from chat.voice import voice_agent

    kind, client_ms, server_ms = ARMS[arm]
    result = Result(arm=arm, key=utterance.key, category=utterance.category, voice=utterance.voice)
    events: list[tuple[str, float]] = []

    class Tap(FrameProcessor):
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            now = time.perf_counter()
            if isinstance(frame, InterimTranscriptionFrame):
                events.append(("interim", now))
            elif isinstance(frame, TranscriptionFrame):
                events.append(("final", now))
                result._finals.append(frame.text or "")
            elif isinstance(frame, LLMContextFrame):
                events.append(("turn", now))
            elif isinstance(frame, ErrorFrame):
                result.errors += 1
            await self.push_frame(frame, direction)

    stt = _stt(kind)
    strategies = voice_agent._user_turn_strategies(stt) if kind == "flux" else {}
    if kind == "flux" and not strategies:
        from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies

        strategies = {"user_turn_strategies": ExternalUserTurnStrategies()}
    vad = None if kind == "flux" else voice_agent._get_vad_analyzer()
    user, _assistant = LLMContextAggregatorPair(
        LLMContext(messages=[{"role": "system", "content": "sys"}]),
        user_params=LLMUserAggregatorParams(vad_analyzer=vad, audio_idle_timeout=0.35,
                                            user_turn_stop_timeout=2.5, **strategies),
    )
    stages = [*([voice_agent.AudioChunkAggregator(server_ms)] if server_ms else []),
              stt, Tap(), user, Tap()]
    worker = PipelineWorker(Pipeline(stages), cancel_on_idle_timeout=False,
                            params=PipelineParams(audio_in_sample_rate=SAMPLE_RATE))
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    run_task = asyncio.create_task(runner.run())
    await asyncio.sleep(0.5)

    chunk_bytes = int(SAMPLE_RATE * client_ms / 1000) * SAMPLE_WIDTH
    pcm = utterance.pcm
    chunk_s = client_ms / 1000
    t0 = time.perf_counter()
    for k in range(0, len(pcm) // chunk_bytes):
        target = t0 + (k + 1) * chunk_s
        delay = target - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        await worker.queue_frame(InputAudioRawFrame(
            audio=pcm[k * chunk_bytes:(k + 1) * chunk_bytes], sample_rate=SAMPLE_RATE, num_channels=1))
    await worker.queue_frame(EndFrame())
    try:
        await asyncio.wait_for(run_task, timeout=15)
    except asyncio.TimeoutError:
        await worker.cancel()

    onset = t0 + utterance.speech_start_s
    end = t0 + utterance.speech_end_s
    interims = [t for kind_, t in events if kind_ == "interim" and t >= onset]
    finals = [t for kind_, t in events if kind_ == "final" and t >= end - 0.5]
    turns = [t for kind_, t in events if kind_ == "turn"]
    result.turns = len(turns)
    if interims:
        result.first_interim_ms = round((interims[0] - onset) * 1000, 1)
    if finals:
        result.final_ms = round((finals[0] - end) * 1000, 1)
    after = [t for t in turns if t >= end - 0.3]
    if after and after[0] - end <= TAIL_S:
        result.turn_ms = round((after[0] - end) * 1000, 1)
    else:
        result.failed_to_terminate = True
    if utterance.pause_window:
        lo, hi = (t0 + utterance.pause_window[0], t0 + utterance.pause_window[1])
        result.false_termination = any(lo <= t <= hi + 0.3 for t in turns)
    else:
        result.false_termination = any(t < end - 0.3 for t in turns)
    result.wer = word_error_rate(utterance.reference, " ".join(result._finals))
    return result


def summarize(results: list[Result]) -> list[dict]:
    rows = []
    for arm in sorted({r.arm for r in results}):
        for category in ["all", *sorted({r.category for r in results})]:
            group = [r for r in results if r.arm == arm and (category == "all" or r.category == category)]
            if not group:
                continue
            row = {"arm": arm, "category": category, "n": len(group),
                   "false_termination": sum(r.false_termination for r in group),
                   "failed_to_terminate": sum(r.failed_to_terminate for r in group),
                   "errors": sum(r.errors for r in group)}
            for key in ("first_interim_ms", "final_ms", "turn_ms"):
                values = [getattr(r, key) for r in group if getattr(r, key) is not None]
                row[key] = {"n": len(values), "p50": percentile(values, 50),
                            "p95": percentile(values, 95), "p99": percentile(values, 99)}
            wers = [r.wer for r in group if r.wer is not None]
            row["wer_mean"] = round(sum(wers) / len(wers), 3) if wers else None
            rows.append(row)
    return rows


def render(rows: list[dict]) -> str:
    def f(v):
        return "-" if v is None else f"{v:,.0f}"

    lines = ["| arm | category | n | speech end -> turn p50/p95/p99 ms | speech end -> final p50/p95 | "
             "onset -> first interim p50 | false term | no term | WER | errors |",
             "| --- | --- | ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for r in rows:
        t, fi, ii = r["turn_ms"], r["final_ms"], r["first_interim_ms"]
        lines.append(f"| {r['arm']} | {r['category']} | {r['n']} | {f(t['p50'])}/{f(t['p95'])}/"
                     f"{f(t['p99'])} | {f(fi['p50'])}/{f(fi['p95'])} | {f(ii['p50'])} | "
                     f"{r['false_termination']} | {r['failed_to_terminate']} | {r['wer_mean']} | "
                     f"{r['errors']} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--synthesize-only", action="store_true")
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--limit", type=int, default=0, help="first N utterances only")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--label", default="stt")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    arms = [a for a in args.arms.split(",") if a in ARMS]
    voice_id = (os.getenv("CARTESIA_VOICE_ID") or os.getenv("CARTESIA_MODEL") or "").strip()
    model = (os.getenv("CARTESIA_TTS_MODEL") or "sonic-3.5").strip()
    plan = {"arms": arms, "scripts": [s.key for s in SCRIPTS],
            "variants": "base + noise and accent copies of short/long scripts",
            "concurrency": args.concurrency,
            "DEEPGRAM_API_KEY_set": bool((os.getenv("DEEPGRAM_API_KEY") or "").strip()),
            "CARTESIA_API_KEY_set": bool((os.getenv("CARTESIA_API_KEY") or "").strip()),
            "output": str(OUT_DIR)}
    print(json.dumps(plan, indent=2))
    if args.dry_run:
        return 0
    if not voice_id:
        raise SystemExit("CARTESIA_VOICE_ID is required to synthesize the corpus")
    corpus = build_corpus(voice_id=voice_id, model=model, accents=_accent_voices())
    if args.limit:
        corpus = corpus[: args.limit]
    print(f"corpus: {len(corpus)} utterances", file=sys.stderr)
    if args.synthesize_only:
        return 0

    async def run_all() -> list[Result]:
        semaphore = asyncio.Semaphore(max(1, args.concurrency))
        results: list[Result] = []

        async def guarded(arm: str, utterance: Utterance) -> None:
            async with semaphore:
                try:
                    results.append(await run_one(arm, utterance))
                except Exception as exc:  # noqa: BLE001 — count, keep going
                    print(f"{arm}/{utterance.key} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                    results.append(Result(arm=arm, key=utterance.key, category=utterance.category,
                                          voice=utterance.voice, errors=1, failed_to_terminate=True))

        await asyncio.gather(*[guarded(arm, u) for u in corpus for arm in arms])
        return results

    started = datetime.now(timezone.utc)
    results = asyncio.run(run_all())
    rows = summarize(results)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"{args.label}-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps({"plan": plan, "summary": rows,
                                "results": [{k: v for k, v in asdict(r).items() if not k.startswith("_")}
                                            for r in results]}, indent=2), encoding="utf-8")
    print(render([r for r in rows if r["category"] == "all"]))
    print()
    print(render([r for r in rows if r["category"] != "all"]))
    print(f"\nwrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
