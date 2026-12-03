"""Benchmark how well the orchestrator loop's stage prompts cache, and gate a change.

Before changing the loop doctrine or the layout of a stage prompt
(``orchestrator/loop/prompts.py``), measure what the change does to the provider's
prompt cache. A prompt that reads 90% from cache costs a tenth of one that reads 0%.

For each model this builds the real planner and reasoner system blocks from the
``prompts`` module of the revision under test, in the loop's own layout (identity and
memory group, then the stage's doctrine, a cache breakpoint after each), and sends each
stage ``--calls`` times with the same prefix and a different user turn, ``--gap``
seconds apart, through ``core.llm.generate_reply``, the transport the loop uses. The
measure is the share of input tokens read back from cache on the 2nd and the 3rd+
identical call.

Identity, memory and evidence are synthetic (no user data leaves the machine); only the
repo's own doctrine text is real. Each run uses a fresh nonce, so runs never read each
other's cache. Results (counts and shares, no prompt text) go to one JSON under the
system temp dir.

Compare two revisions by running this twice, each in its own process, because both
define the same ``orchestrator`` package. Extract the baseline without touching the
repo's git state::

    git archive HEAD services/orchestrator-worker/src | tar -x -C <dir>
    python .agents/ops/bench_loop_prompt_cache.py --src <dir>/services/orchestrator-worker/src --label base
    python .agents/ops/bench_loop_prompt_cache.py --label new
    python .agents/ops/bench_loop_prompt_cache.py --compare base new

``--compare`` exits 1 when the new revision's steady-state read share (3rd+ call) is
more than ``--tolerance`` points below the baseline for any model and stage, or when
gpt-6-sol's cache write is the whole prompt instead of the prefix (the signature of
breakpoints being ignored).

Idempotent: re-running asks the same questions again. ``--dry-run`` prints block
counts, breakpoints and approximate prefix sizes, and sends nothing. CI must not run
this: it spends Foundry budget. Provider caching is best-effort, so read the result as
"no measurable difference", not "identical": see docs/TESTING.md (Tier 4).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=False)
OUT_DIR = Path(tempfile.gettempdir()) / "conduence-llm-bench"
DEFAULT_SRC = ROOT / "services" / "orchestrator-worker" / "src"
DEFAULT_MODELS = "gpt-6-sol,DeepSeek-V4.1-Flash"
# The efforts the orchestrator binds per model (contracts.agent.model_profiles); low
# keeps the probe cheap, and the cache does not depend on it.
EFFORT = {"gpt-6-sol": "low", "grok-4.7": "low", "DeepSeek-V4.1-Flash": None}


def _use_paths(src: Path) -> None:
    for rel in (
        "app",
        "packages/contracts/src",
        "packages/formatting/src",
        "packages/vendors/src",
        "services/unified-mcp/src",
    ):
        sys.path.insert(0, str(ROOT / rel))
    sys.path.insert(0, str(src))


def _memory_text(P, nonce: str) -> str:
    facts = "\n".join(
        f"  [f-{i}] [n-{i}] Synthetic entity {i} ({nonce}) reinforces [n-{i + 1}]; "
        f"confidence 0.{50 + i % 40}; horizon 30d."
        for i in range(60)
    )
    teachings = "\n".join(
        f"  [m-{i}] Operator note {i}: when an event touches entity {i}, check linked contracts."
        for i in range(12)
    )
    rules = P.OPERATOR_MEMORY_DOCTRINE
    if hasattr(P, "wrap_block"):  # the sectioned layout wraps the rules in a tag
        rules = P.wrap_block("memory_rules", rules)
    return f"{rules}\n\n<operator_memory>\nTeachings:\n{teachings}\nFacts:\n{facts}\n</operator_memory>"


def _user_turn(stage: str, call: int) -> str:
    return (
        f"Current UTC: 2026-11-20T10:{call:02d}:00Z\n\nCACHE BENCH ({stage}, call {call}). "
        "Ignore the task; reply with the shortest valid JSON object you can.\n\n"
        + "\n".join(f"  [ev-{i}] synthetic evidence line {i} for call {call}." for i in range(40))
    )


def build_stages(P, output_contract_block, agent_tool_catalog, normal_tools, nonce: str) -> dict:
    """The (shared group, stage group) block lists of each stage, from the real prompts."""
    config = SimpleNamespace(
        name=f"bench-{nonce}",
        user_prompt="Trade macro and geopolitical prediction markets; never exceed the policy ceiling.",
        scoring_policy=None,
        venues=None,
    )
    shared = [
        {"text": P.agent_identity_block(config), "role": "agent_identity"},
        {"text": _memory_text(P, nonce), "role": "operator_memory"},
    ]
    tradeability = (
        P.tradeability_doctrine_block()
        if hasattr(P, "tradeability_doctrine_block")
        else P._TRADEABILITY_DOCTRINE
    )
    catalog = agent_tool_catalog(sorted(normal_tools))
    return {
        "planner": (
            shared,
            [
                {"text": P.planner_system("unified"), "role": "planner_doctrine"},
                {"text": tradeability, "role": "tradeability_doctrine"},
                {"text": P.tool_catalog_block(catalog), "role": "tool_catalog"},
                output_contract_block(P.planner_contract_format(memory_pinned=True), role="planner_contract"),
            ],
        ),
        "reasoner": (
            shared,
            [
                {"text": P.reasoner_system("unified"), "role": "reasoner_doctrine"},
                {"text": P.holdings_doctrine_block("unified"), "role": "holdings_doctrine"},
                {"text": P.judgement_doctrine_block("unified"), "role": "judgement_doctrine"},
                output_contract_block(P.REASONING_RESPONSE_FORMAT, role="reasoning_contract"),
            ],
        ),
    }


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def summarize(rows: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for key in sorted({(r["model"], r["stage"]) for r in rows}):
        group = [r for r in rows if (r["model"], r["stage"]) == key and not r.get("error") and r.get("input")]
        if not group:
            continue  # every call errored: the compare gate reports the missing key

        def share(rs: list[dict]) -> float:
            return _mean([100.0 * r["read"] / r["input"] for r in rs])

        first = [r for r in group if r["call"] == 1]
        out["|".join(key)] = {
            "input_tokens": round(_mean([r["input"] for r in first])),
            "second_call_read_pct": round(share([r for r in group if r["call"] == 2]), 1),
            "steady_read_pct": round(share([r for r in group if r["call"] >= 3]), 1),
            "write_pct_of_input": round(_mean([100.0 * r["write"] / r["input"] for r in first]), 1),
            "n": len(group),
        }
    return out


def run(args: argparse.Namespace) -> int:
    _use_paths(Path(args.src))
    from core.config import Settings
    from core.llm import generate_reply, output_contract_block
    from orchestrator.loop import prompts as P
    from orchestrator.loop.llm import _orchestrator_cache_key
    from unified_mcp.manifest import NORMAL_TOOLS, agent_tool_catalog

    if not str(Path(P.__file__).resolve()).lower().startswith(str(Path(args.src).resolve()).lower()):
        raise SystemExit(f"imported prompts from {P.__file__}, not --src {args.src}")
    fmt = {
        "planner": P.planner_contract_format(memory_pinned=True),
        "reasoner": P.REASONING_RESPONSE_FORMAT,
    }
    stages = [s.strip() for s in args.stages.split(",") if s.strip()]
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    key_env = ("AZURE_AI_FOUNDRY_API_KEY", "AZURE_AI_FOUNDRY_ENDPOINT")
    if not args.dry_run and not all(os.environ.get(k) for k in key_env):
        raise SystemExit(f"missing {', '.join(key_env)} in the environment or .env")

    rows: list[dict] = []
    print(f"revision: {P.LOOP_DOCTRINE_VERSION}  src: {args.src}")
    for model in models:
        settings = None
        if not args.dry_run:
            settings = Settings(
                zep_api_key="bench",
                llm_provider="foundry",
                model=model,
                azure_api_key=os.environ[key_env[0]],
                azure_endpoint=os.environ[key_env[1]],
            )
        for run_no in range(args.runs):
            nonce = uuid.uuid4().hex[:10]
            built = build_stages(P, output_contract_block, agent_tool_catalog, NORMAL_TOOLS, nonce)
            for stage in stages:
                blocks = P.with_group_breakpoints(list(built[stage]), enabled=True)
                chars = sum(len(b["text"]) for b in blocks)
                cache_key = _orchestrator_cache_key(
                    SimpleNamespace(user_id="bench", run_id=nonce),
                    provider="foundry", model=model, system_blocks=blocks,
                )
                if args.dry_run:
                    print(
                        f"  {model} run {run_no} {stage}: {len(blocks)} blocks, "
                        f"{sum(1 for b in blocks if b.get('cache'))} breakpoints, ~{chars // 4} prefix tokens"
                    )
                    continue
                for call in range(1, args.calls + 1):
                    if call > 1 or rows:
                        time.sleep(args.gap)
                    usage: dict = {}
                    row = {"model": model, "stage": stage, "run": run_no, "call": call}
                    try:
                        generate_reply(
                            settings, system_prompt="", system_blocks=blocks,
                            messages=[{"role": "user", "content": _user_turn(stage, call)}],
                            max_tokens=300, reasoning_max_tokens=1500,
                            reasoning_effort=EFFORT.get(model), response_format=fmt[stage],
                            append_utc=False, prompt_cache=cache_key is not None,
                            prompt_cache_key=cache_key, on_usage=usage.update,
                        )
                    except Exception as exc:  # noqa: BLE001 - recorded, the run goes on
                        row["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                    row.update(
                        input=int(usage.get("input_tokens") or 0),
                        read=int(usage.get("cache_read_tokens") or 0),
                        write=int(usage.get("cache_creation_tokens") or 0),
                        mode=str(usage.get("prompt_cache_mode") or ""),
                    )
                    rows.append(row)
                    print(json.dumps(row), flush=True)
    if args.dry_run:
        return 0
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"loop-cache-{args.label}.json"
    # Rows first: a paid run's raw results must survive any summary problem.
    out.write_text(json.dumps({"label": args.label, "rows": rows}, indent=1), encoding="utf-8")
    summary = summarize(rows)
    out.write_text(
        json.dumps({"label": args.label, "version": P.LOOP_DOCTRINE_VERSION, "rows": rows, "summary": summary}, indent=1),
        encoding="utf-8",
    )
    if not summary:
        print("every call failed: see the rows in", out)
        return 1
    print(json.dumps(summary, indent=1))
    print(f"wrote {out}")
    return 0


def compare(base_label: str, new_label: str, tolerance: float) -> int:
    base = json.loads((OUT_DIR / f"loop-cache-{base_label}.json").read_text(encoding="utf-8"))
    new = json.loads((OUT_DIR / f"loop-cache-{new_label}.json").read_text(encoding="utf-8"))
    print(f"{base['version']} ({base_label}) -> {new['version']} ({new_label}); tolerance {tolerance} points")
    print(f"{'model|stage':34} {'input':>13} {'2nd call':>14} {'steady':>14}  gate")
    missing = sorted(set(base["summary"]) ^ set(new["summary"]))
    for key in missing:
        print(f"{key:34} present in only one run: every call of the other failed  FAIL")
    failed = bool(missing)
    for key in sorted(set(base["summary"]) & set(new["summary"])):
        b, n = base["summary"][key], new["summary"][key]
        steady_ok = n["steady_read_pct"] >= b["steady_read_pct"] - tolerance
        # gpt-6-sol writes the prefix at its breakpoints; a write of ~the whole
        # prompt means the breakpoints were ignored.
        whole = key.startswith("gpt-") and n["write_pct_of_input"] > 99.0
        ok = steady_ok and not whole
        failed |= not ok
        print(
            f"{key:34} {b['input_tokens']:>6}->{n['input_tokens']:<6} "
            f"{b['second_call_read_pct']:>5}->{n['second_call_read_pct']:<6} "
            f"{b['steady_read_pct']:>5}->{n['steady_read_pct']:<6}  "
            + ("PASS" if ok else "FAIL" + (" (whole prompt written)" if whole else ""))
        )
    print("GATE:", "FAIL" if failed else "PASS")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--src", default=str(DEFAULT_SRC), help="orchestrator-worker src dir to test")
    ap.add_argument("--label", default="run", help="name of this run's result file")
    ap.add_argument("--models", default=DEFAULT_MODELS)
    ap.add_argument("--stages", default="planner,reasoner")
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--calls", type=int, default=3)
    ap.add_argument("--gap", type=int, default=12, help="seconds between calls")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--compare", nargs=2, metavar=("BASE", "NEW"), help="compare two result labels")
    ap.add_argument("--tolerance", type=float, default=3.0)
    args = ap.parse_args()
    if args.compare:
        return compare(args.compare[0], args.compare[1], args.tolerance)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
