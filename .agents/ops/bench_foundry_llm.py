"""Benchmark Foundry chat deployments: answer latency and stream liveness.

Streams chat completions from the Azure AI Foundry endpoint every LLM caller
uses (AZURE_AI_FOUNDRY_ENDPOINT / _API_KEY) and reads the raw SSE lines, so
every byte the provider sends -- data chunks and ``:`` keep-alive comments --
is timed on one monotonic clock. Per request: response headers, first chunk,
first output (content, tool-call or reasoning delta), first text, first
speakable segment, total, the longest silence between any two lines and
between two data lines, keep-alive count, whether reasoning streams, whether
usage arrived, finish reason and errors.

The silence numbers set the per-model stall budgets in ``core.llm``
(``_llm_stall_timeout_s``). A call is cut only after that long with no bytes,
so a model that reasons without streaming anything needs a budget above its
longest silence -- for such a model the budget is in effect a cap on
reasoning time.

Every prompt is generated here from fixed synthetic text (made-up markets, no
user data), so runs are comparable and nothing private leaves the machine.
The voice shapes (small, medium, tool_turn, large) vary the system prompt
size, history length and live-data block; ``wake`` is orchestrator-sized
(about 8.4k system tokens plus an evidence block in the user turn).
``--json-schema`` asks for a strict decision-like JSON object of roughly 850
output tokens, as a wake step does. ``--with-tools`` adds the voice Shape
``query_graph`` function so tool/reasoning-effort compatibility is visible.
Token limits come from ``core.llm._openai_token_limit_kwargs`` so each model
gets the parameter production sends; ``--efforts omit`` matches the
orchestrator, which sends no reasoning effort.

``--probe`` only checks that each ``--models`` deployment exists, with one
minimal request each. ``--show-answers`` prints answers to the terminal for a
manual quality read; they are never written to disk. Results (timings,
counts, error classes) go to one JSON under the system temp dir.

Idempotent: re-running asks the same questions again. ``--dry-run`` prints
the plan, prompt sizes and env presence, and sends nothing. CI must not run
this: it spends Foundry budget.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=False)
if str(ROOT / "app") not in sys.path:
    sys.path.insert(0, str(ROOT / "app"))

from core.llm import _openai_token_limit_kwargs  # noqa: E402

OUT_DIR = Path(tempfile.gettempdir()) / "conduence-llm-bench"
SPEAKABLE_CHARS = 24
BOUNDARY = ".!?;:\n"

_FILLER = (
    "Market Alpha resolves on a published index print; the desk weighs base rates, "
    "liquidity and the spread before any view. Market Beta tracks a scheduled vote "
    "with thin order books. Analysts note that headline risk dominates the final week. "
)
_QUESTIONS = (
    "Give me the short version of what matters for Market Alpha this week.",
    "Why would the odds on Market Beta move before the vote?",
    "What would change your mind about the view we discussed?",
    "Compare the two markets in two sentences.",
    "What should I watch first tomorrow morning?",
)
_QUERY_GRAPH_TOOL = {
    "type": "function",
    "function": {
        "name": "query_graph",
        "description": "Search the user's memory graph for a topic.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "What to look up."}},
            "required": ["query"],
        },
    },
}
# A wake's decision step answers in one strict object with a long free-text
# field; this one asks for roughly the 850 output tokens a wake call produced.
_DECISION_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "bench_decision",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "analysis": {"type": "string"},
                "estimated_probability": {"type": "number"},
                "action": {"type": "string", "enum": ["ignore_event", "watch", "open", "close"]},
                "confidence": {"type": "number"},
                "evidence_used": {"type": "array", "items": {"type": "string"}},
            },
            "required": [
                "analysis", "estimated_probability", "action", "confidence", "evidence_used",
            ],
        },
    },
}
SHAPES = {
    # name: (system chars, history turns, live-data chars)
    "small": (1500, 0, 0),
    "medium": (6000, 6, 0),
    "tool_turn": (6000, 6, 4000),
    "large": (14000, 12, 4000),
    # Orchestrator-sized: the evidence block rides in the user turn.
    "wake": (34000, 0, 8000),
}


def _text(chars: int) -> str:
    return (_FILLER * (chars // len(_FILLER) + 1))[:chars]


def build_messages(shape: str, question: str, *, json_schema: bool = False) -> list[dict]:
    system_chars, turns, live_chars = SHAPES[shape]
    if shape == "wake":
        system = (
            "You are the decision step of an event-driven prediction-market agent. "
            "Weigh the event against the evidence and the open markets, then answer "
            "in the requested JSON.\n" + _text(system_chars)
        )
        user = (
            "EVENT: A scheduled vote on Market Beta was moved forward by one week.\n"
            "<evidence>\n" + _text(live_chars) + "\n</evidence>\n"
            "Write an analysis of 500 to 700 words, then decide."
        )
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]
    system = ("You are a voice assistant. Speak briefly.\n" + _text(system_chars)).strip()
    if live_chars:
        system += "\n<live_data>\n" + _text(live_chars) + "\n</live_data>"
    messages = [{"role": "system", "content": system}]
    for i in range(turns):
        messages.append({"role": "user", "content": f"Earlier question {i + 1} about Market Alpha?"})
        messages.append({"role": "assistant", "content": _text(320)})
    content = question
    if json_schema:
        content += " Answer in the requested JSON, with an analysis of 500 to 700 words."
    messages.append({"role": "user", "content": content})
    return messages


@dataclass
class Sample:
    model: str
    effort: str
    tools: bool
    shape: str
    ok: bool
    error: str = ""
    headers_ms: float | None = None
    first_chunk_ms: float | None = None
    first_output_ms: float | None = None
    first_text_ms: float | None = None
    first_speakable_ms: float | None = None
    total_ms: float | None = None
    # Longest silence between any two SSE lines (keep-alives included) and
    # between two data lines, both counted from the response headers.
    max_gap_ms: float | None = None
    max_data_gap_ms: float | None = None
    keepalive_lines: int = 0
    saw_reasoning_stream: bool = False
    usage_present: bool = False
    finish_reason: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    answer_chars: int = 0
    tool_call: bool = False


def percentile(values: list[float], q: float) -> float | None:
    data = sorted(v for v in values if v is not None and math.isfinite(v))
    if not data:
        return None
    pos = (len(data) - 1) * q / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    return data[lo] + (data[hi] - data[lo]) * (pos - lo)


def _client():
    import httpx
    from openai import AsyncOpenAI

    key = (os.getenv("AZURE_AI_FOUNDRY_API_KEY") or "").strip()
    endpoint = (os.getenv("AZURE_AI_FOUNDRY_ENDPOINT") or "").strip().rstrip("/")
    if not key or not endpoint:
        raise SystemExit("AZURE_AI_FOUNDRY_API_KEY and AZURE_AI_FOUNDRY_ENDPOINT are required")
    # No SDK retries: a retried request would hide the silence being measured.
    return AsyncOpenAI(
        api_key=key,
        base_url=endpoint,
        max_retries=0,
        timeout=httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0),
    )


def _apply_chunk(sample: Sample, chunk: dict, now: float, text: list[str]) -> None:
    usage = chunk.get("usage")
    if usage:
        sample.usage_present = True
        sample.prompt_tokens = usage.get("prompt_tokens")
        sample.completion_tokens = usage.get("completion_tokens")
        details = usage.get("completion_tokens_details") or {}
        sample.reasoning_tokens = details.get("reasoning_tokens")
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        output = False
        if delta.get("tool_calls"):
            sample.tool_call = True
            output = True
        if delta.get("reasoning_content") or delta.get("reasoning"):
            sample.saw_reasoning_stream = True
            output = True
        piece = delta.get("content") or ""
        if piece:
            output = True
            if sample.first_text_ms is None:
                sample.first_text_ms = round(now, 1)
            text.append(piece)
            joined_len = sum(len(t) for t in text)
            if (sample.first_speakable_ms is None and joined_len >= SPEAKABLE_CHARS
                    and any(ch in piece for ch in BOUNDARY)):
                sample.first_speakable_ms = round(now, 1)
        if output and sample.first_output_ms is None:
            sample.first_output_ms = round(now, 1)
        if choice.get("finish_reason"):
            sample.finish_reason = choice["finish_reason"]


async def one_request(client, *, model: str, effort: str, tools: bool, shape: str,
                      question: str, max_tokens: int, json_schema: bool, show: bool) -> Sample:
    sample = Sample(model=model, effort=effort, tools=tools, shape=shape, ok=False)
    kwargs: dict = {
        "model": model,
        "messages": build_messages(shape, question, json_schema=json_schema),
        "stream": True,
        "stream_options": {"include_usage": True},
        **_openai_token_limit_kwargs(model, max_tokens=max_tokens),
    }
    if effort != "omit":
        kwargs["reasoning_effort"] = effort
    if tools:
        kwargs["tools"] = [_QUERY_GRAPH_TOOL]
    if json_schema:
        kwargs["response_format"] = _DECISION_SCHEMA
    start = time.perf_counter()
    text: list[str] = []
    try:
        async with client.chat.completions.with_streaming_response.create(**kwargs) as raw:
            headers_at = (time.perf_counter() - start) * 1000
            sample.headers_ms = round(headers_at, 1)
            last_line = last_data = headers_at
            max_gap = max_data_gap = 0.0
            async for line in raw.iter_lines():
                now = (time.perf_counter() - start) * 1000
                max_gap = max(max_gap, now - last_line)
                last_line = now
                if line.startswith(":"):
                    sample.keepalive_lines += 1
                    continue
                if not line.startswith("data:"):
                    continue
                max_data_gap = max(max_data_gap, now - last_data)
                last_data = now
                payload = line[len("data:"):].strip()
                if payload == "[DONE]":
                    continue
                if sample.first_chunk_ms is None:
                    sample.first_chunk_ms = round(now, 1)
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if chunk.get("error"):
                    raise RuntimeError(f"in-stream error: {str(chunk['error'])[:200]}")
                _apply_chunk(sample, chunk, now, text)
            sample.max_gap_ms = round(max_gap, 1)
            sample.max_data_gap_ms = round(max_data_gap, 1)
        sample.total_ms = round((time.perf_counter() - start) * 1000, 1)
        sample.ok = True
    except Exception as exc:  # noqa: BLE001 — the error class is the result
        status = getattr(exc, "status_code", "")
        sample.error = f"{type(exc).__name__}{f':{status}' if status else ''}"
        if show:
            print(f"  error {sample.error}: {str(exc)[:300]}", file=sys.stderr)
    answer = "".join(text)
    sample.answer_chars = len(answer)
    if show and answer:
        print(f"\n--- {model} effort={effort} tools={tools} shape={shape}\n{answer}\n", file=sys.stderr)
    return sample


async def probe(models: list[str]) -> int:
    client = _client()
    failed = 0
    listed: set[str] = set()
    try:
        listed = {m.id async for m in client.models.list()}
    except Exception as exc:  # noqa: BLE001 — Foundry may not list deployments
        print(f"models.list unavailable ({type(exc).__name__}); probing with one request each")
    for model in models:
        if listed and model in listed:
            print(f"{model}: listed")
            continue
        sample = await one_request(client, model=model, effort="omit", tools=False, shape="small",
                                   question=_QUESTIONS[0], max_tokens=64, json_schema=False,
                                   show=True)
        print(f"{model}: {'reachable' if sample.ok else 'FAILED ' + sample.error}")
        failed += 0 if sample.ok else 1
    return 1 if failed else 0


_TIMED = (
    "headers_ms", "first_chunk_ms", "first_output_ms", "first_text_ms", "first_speakable_ms",
    "total_ms", "max_gap_ms", "max_data_gap_ms", "prompt_tokens", "completion_tokens",
    "reasoning_tokens",
)


def summarize(samples: list[Sample]) -> list[dict]:
    groups: dict[tuple, list[Sample]] = {}
    for s in samples:
        groups.setdefault((s.model, s.effort, s.tools, s.shape), []).append(s)
    rows = []
    for (model, effort, tools, shape), group in sorted(groups.items()):
        ok = [s for s in group if s.ok]
        row = {"model": model, "effort": effort, "tools": tools, "shape": shape,
               "n": len(group), "errors": len(group) - len(ok),
               "error_classes": sorted({s.error for s in group if s.error}),
               "finish_length": sum(s.finish_reason == "length" for s in ok),
               "tool_calls": sum(s.tool_call for s in ok),
               "keepalive_lines": sum(s.keepalive_lines for s in ok),
               "reasoning_streamed": sum(s.saw_reasoning_stream for s in ok),
               "usage_present": sum(s.usage_present for s in ok)}
        for key in _TIMED:
            values = [getattr(s, key) for s in ok if getattr(s, key) is not None]
            row[key] = {"n": len(values), "p50": percentile(values, 50),
                        "p95": percentile(values, 95), "p99": percentile(values, 99),
                        "max": max(values) if values else None}
        rows.append(row)
    return rows


def render(rows: list[dict]) -> str:
    def f(v):
        return "-" if v is None else f"{v:,.0f}"

    def trio(stat):
        return f"{f(stat['p50'])}/{f(stat['p95'])}/{f(stat['max'])}"

    lines = ["| model | effort | tools | shape | n | err | first text p50/p95/p99 ms | "
             "first speakable p50/p95 ms | total p50/p95 ms | prompt tok p50 | reasoning tok p50 |",
             "| --- | --- | --- | --- | ---: | ---: | --- | --- | --- | ---: | ---: |"]
    for r in rows:
        ft, fs, tt = r["first_text_ms"], r["first_speakable_ms"], r["total_ms"]
        lines.append(
            f"| {r['model']} | {r['effort']} | {r['tools']} | {r['shape']} | {r['n']} | "
            f"{r['errors']}{' ' + ','.join(r['error_classes']) if r['error_classes'] else ''} | "
            f"{f(ft['p50'])}/{f(ft['p95'])}/{f(ft['p99'])} | {f(fs['p50'])}/{f(fs['p95'])} | "
            f"{f(tt['p50'])}/{f(tt['p95'])} | {f(r['prompt_tokens']['p50'])} | "
            f"{f(r['reasoning_tokens']['p50'])} |")
    lines += ["", "Stream liveness (p50/p95/max ms) -- the stall budget must exceed max silence:",
              "| model | effort | shape | n | headers | first chunk | first output | "
              "max silence (any line) | max silence (data) | total | keep-alives | "
              "reasoning streamed | usage |",
              "| --- | --- | --- | ---: | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: |"]
    for r in rows:
        ok_n = r["n"] - r["errors"]
        lines.append(
            f"| {r['model']} | {r['effort']} | {r['shape']} | {r['n']} | "
            f"{trio(r['headers_ms'])} | {trio(r['first_chunk_ms'])} | "
            f"{trio(r['first_output_ms'])} | {trio(r['max_gap_ms'])} | "
            f"{trio(r['max_data_gap_ms'])} | {trio(r['total_ms'])} | {r['keepalive_lines']} | "
            f"{r['reasoning_streamed']}/{ok_n} | {r['usage_present']}/{ok_n} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--models", default="gpt-6-sol,gpt-6-luna")
    parser.add_argument("--efforts", default="low,none",
                        help="comma list; 'omit' sends no reasoning_effort (the orchestrator's shape)")
    parser.add_argument("--shapes", default="small,tool_turn")
    parser.add_argument("--with-tools", action="store_true",
                        help="also run every config with the query_graph tool attached")
    parser.add_argument("--json-schema", action="store_true",
                        help="ask for the strict decision-like JSON object a wake step returns")
    parser.add_argument("--n", type=int, default=10, help="requests per configuration")
    parser.add_argument("--max-tokens", type=int, default=1280)
    parser.add_argument("--show-answers", action="store_true")
    parser.add_argument("--label", default="llm")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    efforts = [e.strip() for e in args.efforts.split(",") if e.strip()]
    shapes = [s.strip() for s in args.shapes.split(",") if s.strip() in SHAPES]
    tool_modes = [False, True] if args.with_tools else [False]
    configs = [(m, e, t, s) for m in models for e in efforts for t in tool_modes for s in shapes]
    plan = {
        "models": models, "efforts": efforts, "shapes": shapes, "with_tools": args.with_tools,
        "json_schema": args.json_schema,
        "requests": len(configs) * args.n,
        "prompt_chars": {
            s: len(json.dumps(build_messages(s, _QUESTIONS[0], json_schema=args.json_schema)))
            for s in shapes
        },
        "token_kwargs": {m: _openai_token_limit_kwargs(m, max_tokens=args.max_tokens)
                         for m in models},
        "AZURE_AI_FOUNDRY_ENDPOINT_set": bool((os.getenv("AZURE_AI_FOUNDRY_ENDPOINT") or "").strip()),
        "AZURE_AI_FOUNDRY_API_KEY_set": bool((os.getenv("AZURE_AI_FOUNDRY_API_KEY") or "").strip()),
        "output": str(OUT_DIR),
    }
    print(json.dumps(plan, indent=2))
    if args.dry_run:
        return 0
    if args.probe:
        return asyncio.run(probe(models))

    async def run() -> list[Sample]:
        client = _client()
        samples = []
        # Round-robin across configs so drift over time does not favour one.
        for i in range(args.n):
            for model, effort, tools, shape in configs:
                samples.append(await one_request(
                    client, model=model, effort=effort, tools=tools, shape=shape,
                    question=_QUESTIONS[i % len(_QUESTIONS)], max_tokens=args.max_tokens,
                    json_schema=args.json_schema, show=args.show_answers))
            print(f"round {i + 1}/{args.n} done", file=sys.stderr)
        return samples

    started = datetime.now(timezone.utc)
    samples = asyncio.run(run())
    rows = summarize(samples)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"{args.label}-{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps({"plan": plan, "summary": rows,
                                "samples": [asdict(s) for s in samples]}, indent=2),
                    encoding="utf-8")
    print(render(rows))
    print(f"\nwrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
