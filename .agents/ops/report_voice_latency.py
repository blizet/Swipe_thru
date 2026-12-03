"""Percentile report over the content-free voice session logs.

Reads every ``session-*.jsonl`` under ``VOICE_METRICS_LOG_DIR`` (default
``data/logs/voice``) and prints p50/p95/p99 with the sample count for each
stage of the voice turn, overall and sliced by mode, tool vs no-tool, first vs
later turn, STT model, LLM model, TTS provider, fallback, region, status,
chunk arm and hold policy. Hold-line audio is never mixed into answer
latency. Cells with too few samples say so instead of implying a p95/p99.

Schema-2 records (``turn_summary`` and friends, written by
``chat.voice.turn_trace``) are the primary input. Older logs (no ``schema``
field) are read into a separate, labelled legacy table: in those, the
first-audio figure can be the hold line rather than the answer.

``--compare-drive BEFORE.json AFTER.json`` instead diffs two runs of
``drive_voice_turns.py``.

Read-only and idempotent: ``--dry-run`` is the same report. ``--format json``
writes the computed numbers under the system temp dir, never into the repo.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = Path(tempfile.gettempdir()) / "conduence-voice-bench" / "reports"
MIN_N_P95 = 20
MIN_N_P99 = 100

#: (field, label) in pipeline order. Fields are keys of a flattened turn row.
STAGE_METRICS = (
    ("eot_audio_lag_ms", "STT speech end -> EndOfTurn (audio timeline)"),
    ("browser_speech_end_to_eot_ms", "STT speech end -> EndOfTurn (browser clock)"),
    ("start_to_first_interim_ms", "STT start of turn -> first interim"),
    ("eot_to_finalized_ms", "EndOfTurn -> user turn finalized"),
    ("guardrail_ms", "guardrail duration"),
    ("guardrail_end_to_llm_start_ms", "guardrail end -> LLM request"),
    ("prep_ms", "voice preparation"),
    ("stage_tool_planner_ms_sum", "tool planner"),
    ("stage_graph_retrieval_ms_sum", "graph retrieval"),
    ("stage_market_data_ms_sum", "market data"),
    ("stage_tool_ms_max", "slowest tool"),
    ("prompt_ms", "prompt/context assembly"),
    ("llm_first_text_ms", "LLM request -> first text"),
    ("llm_first_speakable_ms", "LLM request -> first speakable segment"),
    ("llm_total_ms", "LLM total"),
    ("tts_text_to_first_audio_ms", "TTS answer text -> first answer audio"),
    ("tts_audio_to_sent_ms", "TTS first answer audio -> sent to browser"),
    ("answer_waited_for_hold_ms", "answer queued behind hold line"),
    ("answer_backend_to_browser_ms", "answer sent -> browser received"),
    ("browser_receive_to_playback_ms", "browser received -> playback start"),
    ("eot_to_hold_sent_ms", "EndOfTurn -> hold line sent (hold only)"),
    ("eot_to_answer_sent_ms", "EndOfTurn -> answer sent"),
    ("eot_to_answer_sent_ex_guardrail_ms", "EndOfTurn -> answer sent, ex guardrail"),
    ("guardrail_end_to_llm_first_text_ms", "guardrail end -> LLM first text"),
    ("guardrail_end_to_answer_sent_ms", "guardrail end -> answer sent"),
    ("browser_speech_end_to_playback_ms", "speech end -> answer playback (browser)"),
    ("browser_speech_end_to_playback_ex_guardrail_ms",
     "speech end -> answer playback, ex guardrail"),
    ("metric_est_input_tokens", "LLM input tokens (est.)"),
    ("metric_prompt_tokens", "LLM prompt tokens (reported)"),
    ("metric_total_input_chars", "LLM input chars"),
)
#: Metrics repeated in every slice table.
SLICE_METRICS = (
    "eot_audio_lag_ms",
    "guardrail_ms",
    "guardrail_end_to_llm_start_ms",
    "prep_ms",
    "llm_first_text_ms",
    "tts_text_to_first_audio_ms",
    "eot_to_answer_sent_ex_guardrail_ms",
    "browser_speech_end_to_playback_ex_guardrail_ms",
)
SLICES = (
    ("mode", "mode"),
    ("tools", "tool vs no-tool"),
    ("position", "first vs later turn"),
    ("stt_model", "STT model"),
    ("llm_model", "LLM model"),
    ("tts_provider", "TTS provider"),
    ("fallback", "fallback"),
    ("client_region", "client region"),
    ("status", "status"),
    ("answer_source", "answer source"),
    ("chunk_arm", "chunk arm"),
    ("hold_policy", "hold policy"),
)
#: (metric, slice filter, p50 target, p95 target, p99 target). From the brief
#: plus the split targets in the plan; all exclude the guardrail span.
SLOS = (
    ("eot_audio_lag_ms", None, 400, 800, 1200),
    ("guardrail_end_to_llm_first_text_ms", ("tools", "no_tool"), 1500, 3000, None),
    ("tts_text_to_first_audio_ms", None, 250, 700, None),
    ("guardrail_end_to_answer_sent_ms", ("tools", "no_tool"), 2500, 4500, None),
    ("browser_speech_end_to_playback_ex_guardrail_ms", ("tools", "no_tool"), 500, 1200, None),
)


def percentile(values: list[float], q: float) -> float | None:
    data = sorted(v for v in values if isinstance(v, (int, float)) and math.isfinite(v))
    if not data:
        return None
    if len(data) == 1:
        return float(data[0])
    pos = (len(data) - 1) * q / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    return data[lo] + (data[hi] - data[lo]) * (pos - lo)


def stats(values: list[float]) -> dict:
    n = len(values)
    return {
        "n": n,
        "p50": percentile(values, 50),
        "p95": percentile(values, 95) if n >= MIN_N_P95 else None,
        "p99": percentile(values, 99) if n >= MIN_N_P99 else None,
        "p95_raw": percentile(values, 95),
        "p99_raw": percentile(values, 99),
    }


def _log_dir(arg: str | None) -> Path:
    if arg:
        return Path(arg).expanduser().resolve()
    configured = (os.getenv("VOICE_METRICS_LOG_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return ROOT / "data" / "logs" / "voice"


def load_records(log_dir: Path, *, since: datetime | None, session: str | None) -> list[dict]:
    records: list[dict] = []
    for path in sorted(log_dir.glob("session-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if session and rec.get("session_id") != session:
                continue
            if since is not None:
                try:
                    if datetime.fromisoformat(rec["timestamp_utc"]) < since:
                        continue
                except (KeyError, ValueError):
                    continue
            records.append(rec)
    return records


# ── schema 2 ────────────────────────────────────────────────────────────────


def turn_rows(records: list[dict]) -> list[dict]:
    """One flat row per turn: dims, flags, durations, stage totals, metrics."""
    rows: dict[tuple[str, str], dict] = {}
    for rec in records:
        if rec.get("schema") != 2 or rec.get("event") != "turn_summary":
            continue
        key = (rec["session_id"], rec.get("turn_id", ""))
        row = {k: v for k, v in rec.items() if not isinstance(v, dict)}
        row.update(rec.get("durations_ms") or {})
        row.update({f"stage_{k}": v for k, v in (rec.get("stages") or {}).items()})
        row.update({f"metric_{k}": v for k, v in (rec.get("metrics") or {}).items()})
        row.update({f"count_{k}": v for k, v in (rec.get("counters") or {}).items()})
        if "eot_audio_lag_ms" in (rec.get("metrics") or {}):
            row["eot_audio_lag_ms"] = rec["metrics"]["eot_audio_lag_ms"]
        row["tools"] = (
            "tool" if rec.get("tools_required") else
            "no_tool" if rec.get("tools_required") is False else "unknown"
        )
        row["position"] = "first" if rec.get("first_turn") else "later"
        row["fallback"] = "fallback" if rec.get("fallback") else "normal"
        rows[key] = row
    for rec in records:
        if rec.get("schema") == 2 and rec.get("event") == "turn_browser_summary":
            row = rows.get((rec["session_id"], rec.get("turn_id", "")))
            if row is not None:
                row.update(rec.get("durations_ms") or {})
    return list(rows.values())


def tool_stage_rows(records: list[dict]) -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for rec in records:
        if rec.get("schema") == 2 and rec.get("event") == "turn_stage":
            out[(rec.get("kind", "?"), rec.get("name", "?"))].append(rec)
    return out


def session_rows(records: list[dict]) -> list[dict]:
    sessions: dict[str, dict] = {}
    for rec in records:
        if rec.get("schema") != 2:
            continue
        sid = rec["session_id"]
        row = sessions.setdefault(sid, {"session_id": sid, "mode": rec.get("mode"),
                                        "llm_model": rec.get("llm_model")})
        event = rec.get("event")
        if event == "session_ended":
            row.update({f"c_{k}": v for k, v in (rec.get("counters") or {}).items()})
            row["status"] = rec.get("status")
            row["lag_ms"] = (rec.get("metrics") or {}).get("lag_ms")
        elif event == "turn_summary":
            row["turns"] = row.get("turns", 0) + 1
    return list(sessions.values())


# ── legacy schema ───────────────────────────────────────────────────────────


def legacy_rows(records: list[dict]) -> tuple[list[dict], dict[str, list[float]], dict]:
    turns = [r for r in records if "schema" not in r and r.get("event") == "turn_first_audio"]
    browser: dict[str, list[float]] = defaultdict(list)
    for rec in records:
        if "schema" not in rec and rec.get("event") == "browser_latency":
            browser[str(rec.get("metric"))].append(float(rec.get("latency_ms") or 0))
    ws = defaultdict(int)
    for rec in records:
        if "schema" not in rec and rec.get("event") == "ws_connected":
            ws[rec["session_id"]] += 1
    sessions = {r["session_id"] for r in records if "schema" not in r}
    return turns, browser, {"sessions": len(sessions), "ws_connected_per_session": dict(ws)}


# ── rendering ───────────────────────────────────────────────────────────────


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:,.0f}"


def _cell(s: dict) -> str:
    p95 = _fmt(s["p95"]) if s["p95"] is not None else (
        f"({_fmt(s['p95_raw'])})" if s["p95_raw"] is not None else "-")
    p99 = _fmt(s["p99"]) if s["p99"] is not None else (
        f"({_fmt(s['p99_raw'])})" if s["p99_raw"] is not None else "-")
    return f"{s['n']} | {_fmt(s['p50'])} | {p95} | {p99}"


def _values(rows: list[dict], key: str) -> list[float]:
    return [r[key] for r in rows if isinstance(r.get(key), (int, float))]


def render_schema2(rows: list[dict], records: list[dict]) -> tuple[str, dict]:
    out: list[str] = []
    data: dict = {"overall": {}, "slices": {}, "tools": {}, "sessions": [], "slo": []}
    out.append(f"## Turns (schema 2): {len(rows)} turns, "
               f"{len({r['session_id'] for r in rows})} sessions")
    out.append(f"p95 needs n >= {MIN_N_P95}, p99 needs n >= {MIN_N_P99}; "
               "values in parentheses are below that and only indicative.\n")
    out.append("| stage | n | p50 ms | p95 ms | p99 ms |")
    out.append("| --- | ---: | ---: | ---: | ---: |")
    for key, label in STAGE_METRICS:
        values = _values(rows, key)
        if not values:
            continue
        s = stats(values)
        data["overall"][key] = s
        out.append(f"| {label} | {_cell(s)} |")

    for dim, title in SLICES:
        groups: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            groups[str(row.get(dim) or "unknown")].append(row)
        if len(groups) < 2 and dim not in ("tools", "position"):
            continue
        out.append(f"\n### By {title}")
        out.append("| metric | " + " | ".join(f"{g} (n/p50/p95/p99)" for g in sorted(groups)) + " |")
        out.append("| --- |" + " --- |" * len(groups))
        data["slices"][dim] = {}
        for key in SLICE_METRICS:
            cells = []
            for group in sorted(groups):
                values = _values(groups[group], key)
                s = stats(values)
                data["slices"][dim].setdefault(group, {})[key] = s
                cells.append(_cell(s).replace(" | ", "/") if values else "-")
            if any(c != "-" for c in cells):
                label = dict(STAGE_METRICS).get(key, key)
                out.append(f"| {label} | " + " | ".join(cells) + " |")

    stage_rows = tool_stage_rows(records)
    if stage_rows:
        out.append("\n### Preparation stages by tool/provider")
        out.append("| kind | name | n | p50 ms | p95 ms | p99 ms | timeouts | errors | cache hits |")
        out.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for (kind, name), recs in sorted(stage_rows.items()):
            s = stats([r["duration_ms"] for r in recs if "duration_ms" in r])
            outcomes = defaultdict(int)
            for r in recs:
                outcomes[r.get("outcome", "ok")] += 1
            data["tools"][f"{kind}:{name}"] = {**s, **outcomes}
            out.append(f"| {kind} | {name} | {_cell(s)} | {outcomes['timeout']} | "
                       f"{outcomes['error']} | {outcomes['cache_hit'] + outcomes['inflight_dedup']} |")

    sessions = session_rows(records)
    if sessions:
        keys = ("c_ws_connections", "c_pipeline_creations", "c_stt_connects", "c_stt_reconnects",
                "c_tts_connects", "c_tts_reconnects", "c_tts_fallback", "c_llm_errors",
                "c_duplicate_end_of_turn", "c_duplicate_user_stopped_frames",
                "c_premature_end_of_turn_suspected", "c_turn_resumed", "c_interrupted_bot_turns",
                "c_cancelled_speculative", "c_stale_audio_sent")
        out.append("\n### Sessions: connection and pipeline counts")
        out.append("| session | mode | turns | " + " | ".join(k[2:] for k in keys) + " | loop lag p95 ms |")
        out.append("| --- | --- | ---: |" + " ---: |" * (len(keys) + 1))
        for row in sessions:
            data["sessions"].append(row)
            out.append(f"| {row['session_id'][:8]} | {row.get('mode')} | {row.get('turns', 0)} | "
                       + " | ".join(str(row.get(k, 0)) for k in keys)
                       + f" | {_fmt(row.get('lag_ms'))} |")

    out.append("\n### SLO evaluation (all exclude the guardrail span)")
    out.append("| metric | slice | n | p50 (target) | p95 (target) | p99 (target) | verdict |")
    out.append("| --- | --- | ---: | --- | --- | --- | --- |")
    for key, slice_filter, t50, t95, t99 in SLOS:
        subset = rows if slice_filter is None else [
            r for r in rows if r.get(slice_filter[0]) == slice_filter[1]]
        s = stats(_values(subset, key))
        verdict = "insufficient data"
        if s["n"]:
            checks = [s["p50"] <= t50]
            if t95 is not None and s["p95"] is not None:
                checks.append(s["p95"] <= t95)
            if t99 is not None and s["p99"] is not None:
                checks.append(s["p99"] <= t99)
            enough = s["n"] >= MIN_N_P95
            verdict = ("pass" if all(checks) else "fail") + ("" if enough else " (p50 only)")
        data["slo"].append({"metric": key, "slice": slice_filter, **s, "verdict": verdict})
        label = f"{slice_filter[0]}={slice_filter[1]}" if slice_filter else "all"
        out.append(f"| {key} | {label} | {s['n']} | {_fmt(s['p50'])} ({t50}) | "
                   f"{_fmt(s['p95'])} ({t95 or '-'}) | {_fmt(s['p99'])} ({t99 or '-'}) | {verdict} |")
    return "\n".join(out), data


def render_legacy(records: list[dict]) -> tuple[str, dict]:
    turns, browser, meta = legacy_rows(records)
    if not turns and not browser:
        return "", {}
    out = [f"\n## Legacy logs (no schema field): {meta['sessions']} sessions, "
           f"{len(turns)} first-audio records",
           "Legacy first-audio can be the hold line, not the answer. Diagnostic only.\n",
           "| metric | n | p50 ms | p95 ms | p99 ms |",
           "| --- | ---: | ---: | ---: | ---: |"]
    data: dict = {"meta": meta}
    for key in ("stt_final_to_first_audio_ms", "guardrail_ms", "llm_ttft_ms",
                "tts_text_to_first_audio_ms", "tts_start_to_first_audio_ms"):
        values = [float(t[key]) for t in turns if key in t]
        if values:
            s = stats(values)
            data[key] = s
            out.append(f"| {key} | {_cell(s)} |")
    for metric, values in sorted(browser.items()):
        s = stats(values)
        data[metric] = s
        out.append(f"| {metric} (browser) | {_cell(s)} |")
    out.append(f"\nws_connected per session: {meta['ws_connected_per_session']}")
    return "\n".join(out), data


def compare_drive(before_path: Path, after_path: Path) -> str:
    before = json.loads(before_path.read_text(encoding="utf-8"))
    after = json.loads(after_path.read_text(encoding="utf-8"))
    out = [f"## Drive comparison: {before['label']} ({before.get('git_sha')}) -> "
           f"{after['label']} ({after.get('git_sha')})"]
    for group in ("all", "no_tool", "tool", "first_turn", "later_turn"):
        b, a = before["summary"].get(group), after["summary"].get(group)
        if not b or not a or not a.get("n_turns"):
            continue
        out.append(f"\n### {group} (turns {b['n_turns']} -> {a['n_turns']}; "
                   f"user-stopped msgs/turn {b['user_stopped_msgs_per_turn']['mean']} -> "
                   f"{a['user_stopped_msgs_per_turn']['mean']}; hold turns "
                   f"{b['hold_audio_turns']} -> {a['hold_audio_turns']})")
        out.append("| metric | n before/after | p50 before | p50 after | delta p50 | "
                   "p95 before | p95 after |")
        out.append("| --- | --- | ---: | ---: | ---: | ---: | ---: |")
        for key, cell_b in b.items():
            if not isinstance(cell_b, dict) or "p50" not in cell_b:
                continue
            cell_a = a.get(key) or {}
            if not cell_b.get("n") and not cell_a.get("n"):
                continue
            delta = (None if cell_b.get("p50") is None or cell_a.get("p50") is None
                     else cell_a["p50"] - cell_b["p50"])
            out.append(f"| {key} | {cell_b.get('n')}/{cell_a.get('n')} | {_fmt(cell_b.get('p50'))} | "
                       f"{_fmt(cell_a.get('p50'))} | {_fmt(delta)} | {_fmt(cell_b.get('p95'))} | "
                       f"{_fmt(cell_a.get('p95'))} |")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="same report; never writes")
    parser.add_argument("--log-dir")
    parser.add_argument("--since", help="ISO timestamp; older records are skipped")
    parser.add_argument("--session")
    parser.add_argument("--format", choices=("md", "json"), default="md")
    parser.add_argument("--label", default="report")
    parser.add_argument("--compare-drive", nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if args.compare_drive:
        print(compare_drive(Path(args.compare_drive[0]), Path(args.compare_drive[1])))
        return 0

    since = datetime.fromisoformat(args.since) if args.since else None
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    log_dir = _log_dir(args.log_dir)
    records = load_records(log_dir, since=since, session=args.session)
    print(f"# Voice latency report: {log_dir} ({len(records)} records)\n")
    rows = turn_rows(records)
    text, data = render_schema2(rows, records) if rows else ("No schema-2 turns.", {})
    legacy_text, legacy_data = render_legacy(records)
    print(text)
    if legacy_text:
        print(legacy_text)
    if args.format == "json" and not args.dry_run:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        path = OUT_DIR / f"{args.label}.json"
        path.write_text(json.dumps({"schema2": data, "legacy": legacy_data}, indent=2,
                                   default=str), encoding="utf-8")
        print(f"\nwrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
