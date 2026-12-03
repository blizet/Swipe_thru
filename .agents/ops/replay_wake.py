"""Replay an agent's recorded wakes through other models, in-process.

Before switching an agent's model, or a model's reasoning effort: pull the
agent's recorded wakes from ``orchestrator_runs``, rebuild each one's event
exactly as the sandbox worker does (``worker._wake_event_and_trigger``) and
the agent's config the way the control plane snapshots it
(``agents.lifecycle.config_snapshot``), and run ``run_wake_loop`` with the
agent bound to each ``--model``. Model calls go through the real
``core.llm.generate_reply`` with the binding's per-stage effort, so a replay
sends what production would.

Per model call the report records stage, effort, outcome (or the exception
and ``failure_kind``), duration, input / cached / output / reasoning tokens
and whether the reply parses with its stage's required key; per tool call,
whether it succeeded. Per wake it records time against the wake deadline, call and repair counts, the skip
reason, CP at the billing rate card, and the decision next to the one the
recorded run made. ``report.json`` and ``report.md`` go to a fresh directory
under the system temp dir; model text is never written.

Live by design: tools are the agent's Unified MCP data tools (all read-only)
and their data is today's, not the original wake's. The operator's memory is
read from Zep as the worker reads it (an agent with a bound graph enforces
memory scope, and without memory a research wake skips before research);
nothing is written to Zep. ``--no-memory`` sets the memory kill switch
(``ORCHESTRATOR_MEMORY_PIN=0``) in this process only, so every wake reaches
reasoning and decision -- a model comparison, not a replay of the gate. The
paused status of a stored agent is lifted for the replay only.

``--effort low|medium|high`` replays the agent at that reasoning effort for
Reasoning and Decision, whether or not the model offers it yet: in this process
only, the model is given ``--think-budget`` thinking tokens at that level
(default 32,000, generous on purpose, so the report shows how much the model
thinks when it is not cut off). This is how the per-model budgets in
``contracts.agent.model_profiles`` are measured.

Idempotent and read-only: Supabase is only read, nothing is committed,
POSTed or flushed, and no row is written. ``--dry-run`` lists the chosen runs
and which env vars are present, and calls nothing. CI must not run this: it
spends Foundry and MCP budget.
"""
from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=False)
for _src in (
    "app",
    "packages/contracts/src",
    "packages/formatting/src",
    "packages/vendors/src",
    "services/unified-mcp/src",
    "services/orchestrator-worker/src",
):
    if str(ROOT / _src) not in sys.path:
        sys.path.insert(0, str(ROOT / _src))

REQUIRED_ENV = (
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "AZURE_AI_FOUNDRY_ENDPOINT",
    "AZURE_AI_FOUNDRY_API_KEY",
    "UNIFIED_MCP_URL",
    "ZEP_API_KEY",
)
_RUN_FIELDS = (
    "run_id,event_id,trigger_id,kind,status,action,condition_id,slug,side,"
    "estimated_prob,stake_usd,wake_duration_ms,started_at,event_details,"
    "context_snapshot->llm_call_trail"
)
# The key each stage's reply must carry to be usable (complete_json's
# required_key, and the narrative the reasoning step reads).
_REQUIRED_KEY = {"load_context": "plan", "reasoning": "narrative", "decision": "act"}

_calls: contextvars.ContextVar[list[dict[str, Any]]] = contextvars.ContextVar("replay_calls")
_tools: contextvars.ContextVar[list[dict[str, Any]]] = contextvars.ContextVar("replay_tools")


def _supabase_get(table: str, params: dict[str, str]) -> list[dict[str, Any]]:
    import httpx

    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    response = httpx.get(
        f"{os.environ['SUPABASE_URL'].rstrip('/')}/rest/v1/{table}",
        params=params,
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def _pick_runs(agent_id: str, *, entries: int, ignores: int, run_ids: list[str]) -> list[dict[str, Any]]:
    """The newest completed wakes, one per event: ``entries`` that entered and
    ``ignores`` that ignored, or exactly ``run_ids``."""
    base = {"select": _RUN_FIELDS, "agent_id": f"eq.{agent_id}", "order": "started_at.desc"}
    if run_ids:
        return _supabase_get("orchestrator_runs", {**base, "run_id": f"in.({','.join(run_ids)})"})
    picked: list[dict[str, Any]] = []
    seen_events: set[str] = set()
    for action, want in (("enter_position", entries), ("ignore_event", ignores)):
        rows = _supabase_get(
            "orchestrator_runs",
            {**base, "status": "eq.completed", "action": f"eq.{action}", "limit": "100"},
        )
        taken = 0
        for row in rows:
            event = str(row.get("event_id") or "").split(":")[0]
            if taken >= want or event in seen_events:
                continue
            seen_events.add(event)
            picked.append(row)
            taken += 1
    return picked


def _agent_snapshot(agent_id: str) -> tuple[dict[str, Any], str]:
    """The agent's config as the control plane snapshots it for a wake."""
    from agents.lifecycle import config_snapshot
    from agents.store import get_store

    rows = _supabase_get("agent_registry", {"select": "user_id", "agent_id": f"eq.{agent_id}"})
    if not rows:
        raise SystemExit(f"agent {agent_id} not found in agent_registry")
    user_id = str(rows[0]["user_id"])
    # The store's load only selects; AgentRegistry.list_agents would re-sync
    # open markets and can write.
    config = next((c for c in get_store().load(user_id) if c.agent_id == agent_id), None)
    if config is None:
        raise SystemExit(f"agent {agent_id} has no stored config for user {user_id}")
    return config_snapshot(config), user_id


def _envelope(run: dict[str, Any], *, user_id: str, agent_id: str) -> dict[str, Any]:
    """The wake envelope the dispatcher sent, rebuilt from the run's ledger copy."""
    details = run.get("event_details") or {}
    payload: dict[str, Any] = {
        key: details[key]
        for key in ("headline", "summary", "heading", "raw", "source_url")
        if details.get(key)
    }
    trigger_id = str(run.get("trigger_id") or "")
    if trigger_id:
        payload["local_trigger_id"] = trigger_id
    return {
        "version": 1,
        "event_id": str(run.get("event_id") or ""),
        "kind": str(run.get("kind") or "trigger"),
        "user_id": user_id,
        "agent_id": agent_id,
        "source": str(details.get("source") or "replay"),
        "payload": payload,
    }


def _install_recorder() -> None:
    """Wrap the loop's one model entry point so every call is recorded."""
    import orchestrator.loop.llm as loop_llm
    from core.llm import generate_reply
    from formatting.json import parse_json_object

    def recording_generate_reply(settings: Any, **kwargs: Any) -> str:
        meta = kwargs.get("context_meta") or {}
        step = str(meta.get("loop_step") or "")
        stage = step.removesuffix("_repair")
        usage: dict[str, Any] = {}
        downstream = kwargs.get("on_usage")

        def on_usage(payload: dict[str, Any]) -> None:
            usage.update(payload)
            if downstream is not None:
                downstream(payload)

        kwargs["on_usage"] = on_usage
        record: dict[str, Any] = {
            "step": step,
            "round": meta.get("loop_round"),
            "model": settings.model,
            "effort": kwargs.get("reasoning_effort") or "omit",
            "effort_explicit": bool(kwargs.get("reasoning_effort_explicit")),
            "max_tokens": kwargs.get("max_tokens"),
            "reasoning_max_tokens": kwargs.get("reasoning_max_tokens"),
        }
        started = time.monotonic()
        try:
            text = generate_reply(settings, **kwargs)
            parsed = parse_json_object(text)
            key = _REQUIRED_KEY.get(stage, "")
            record["ok"] = True
            record["parsed"] = isinstance(parsed, dict) and (
                not key or bool(str(parsed.get(key) or "").strip())
            )
            return text
        except Exception as exc:  # noqa: BLE001 - recorded, then re-raised unchanged
            record["ok"] = False
            record["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            raise
        finally:
            record["duration_s"] = round(time.monotonic() - started, 1)
            for field in (
                "input_tokens",
                "output_tokens",
                "reasoning_tokens",
                "cache_read_tokens",
                "retries",
                "failure_kind",
            ):
                if usage.get(field) not in (None, ""):
                    record[field] = usage[field]
            _calls.get().append(record)

    loop_llm.generate_reply = recording_generate_reply

    import orchestrator.loop.executor as loop_executor

    call_agent_tool = loop_executor.call_agent_tool

    async def recording_call_agent_tool(tool: str, args: Any, **kwargs: Any) -> Any:
        # Live tool data decides whether a wake reaches a market at all, so a
        # failed or empty tool call has to be visible next to the model calls.
        started = time.monotonic()
        result = await call_agent_tool(tool, args, **kwargs)
        ok = bool(result.get("success", True)) if isinstance(result, dict) else True
        record = {"tool": tool, "ok": ok, "seconds": round(time.monotonic() - started, 1)}
        if not ok:
            record["error"] = str(result.get("error") or result.get("status") or "")[:200]
        _tools.get().append(record)
        return result

    loop_executor.call_agent_tool = recording_call_agent_tool


def _summarise_decision(state: Any) -> dict[str, Any]:
    decision = getattr(state, "decision", None)
    entries = list(getattr(decision, "kept_entries", None) or []) if decision else []
    first = entries[0] if entries else None
    return {
        "action": state.final_action,
        "skip_reason": str(getattr(decision, "skip_reason", "") or ""),
        "parse_failed": bool(getattr(decision, "parse_failed", False)),
        "condition_id": str(getattr(first, "condition_id", "") or ""),
        "slug": str(getattr(first, "slug", "") or ""),
        "side": str(getattr(first, "side", "") or ""),
        "estimated_prob": getattr(first, "estimated_probability", None),
        "stake_usd": getattr(first, "stake_usd", None),
        "entries": len(entries),
        "error": str(getattr(state, "error", "") or ""),
    }


async def _replay_one(
    run: dict[str, Any], *, model: str, snapshot: dict[str, Any], user_id: str, agent_id: str
) -> dict[str, Any]:
    import worker
    from core.config import Settings
    from graph.zep_client import build_client
    from orchestrator.loop.run import run_wake_loop

    calls: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []
    _calls.set(calls)
    _tools.set(tools)
    snap = {**snapshot, "model": model, "status": "Active", "trading_mode": "paper"}
    config = worker._config_from_snap(snap, user_id=user_id, agent_id=agent_id)
    settings = Settings(
        zep_api_key=os.environ["ZEP_API_KEY"],
        llm_provider=config.llm_provider,
        model=config.model,
        azure_api_key=os.environ["AZURE_AI_FOUNDRY_API_KEY"],
        azure_endpoint=os.environ["AZURE_AI_FOUNDRY_ENDPOINT"],
    )
    envelope = _envelope(run, user_id=user_id, agent_id=agent_id)
    event, trigger = worker._wake_event_and_trigger(
        envelope, wake_role="research", user_id=user_id, agent_id=agent_id
    )
    result: dict[str, Any] = {"run_id": run["run_id"], "model": config.model}
    # The worker mints one per wake (worker._ensure_capability_token). Without
    # it the client falls back to the service token in Authorization alone,
    # which the Blaxel gateway strips, and every tool call is a 401.
    from contracts.security.capability_tokens import remint_capability_token

    capability_token = remint_capability_token(
        agent_id=agent_id, tool_catalog=sorted({*config.tool_catalog, "find_markets"})
    )
    started = time.monotonic()
    try:
        state = await run_wake_loop(
            settings=settings,
            config=config,
            event=event,
            goal=event.goal_text(config),
            trigger=trigger,
            open_positions=[],
            zep=build_client(settings),
            monitor_results=False,
            wake_role="research",
            capability_token=capability_token,
        )
        result.update(ok=True, **_summarise_decision(state))
    except Exception as exc:  # noqa: BLE001 - a failed wake is a result here
        result.update(ok=False, action="", error=f"{type(exc).__name__}: {str(exc)[:300]}")
    result["wake_s"] = round(time.monotonic() - started, 1)
    result["calls"] = calls
    result["tools"] = tools
    return result


def _cp(calls: list[dict[str, Any]]) -> float:
    from billing.rates import MILLICP_PER_CP, millicp_for_tokens

    millicp = sum(
        millicp_for_tokens(
            input_tokens=int(c.get("input_tokens") or 0),
            output_tokens=int(c.get("output_tokens") or 0),
            cache_read_tokens=int(c.get("cache_read_tokens") or 0),
        )
        for c in calls
    )
    return millicp / MILLICP_PER_CP


def _baseline(run: dict[str, Any]) -> dict[str, Any]:
    trail = run.get("llm_call_trail") or []
    return {
        "action": run.get("action"),
        "condition_id": run.get("condition_id") or "",
        "slug": run.get("slug") or "",
        "side": run.get("side") or "",
        "estimated_prob": run.get("estimated_prob"),
        "stake_usd": run.get("stake_usd"),
        "wake_s": round(float(run.get("wake_duration_ms") or 0) / 1000.0, 1),
        "model": next((t.get("model") for t in trail if t.get("model")), ""),
        "calls": len(trail),
        "input_tokens": sum(int(t.get("input_tokens") or 0) for t in trail),
        "output_tokens": sum(int(t.get("output_tokens") or 0) for t in trail),
    }


def _report_md(results: list[dict[str, Any]], runs: dict[str, dict[str, Any]], deadline_s: int) -> str:
    lines = [f"# Wake replay ({datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC)", ""]
    lines += [
        f"Wake deadline: {deadline_s}s. CP at the billing rate card (hidden reasoning included).",
        "",
        "| model | wakes ok | in deadline | wake s p50 / max | calls | failed calls | unparsed | "
        "input tok | output tok | reasoning tok | CP / wake | same action as recorded |",
        "| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for model in dict.fromkeys(r["model"] for r in results):
        rows = [r for r in results if r["model"] == model]
        calls = [c for r in rows for c in r["calls"]]
        times = sorted(r["wake_s"] for r in rows)
        same = sum(1 for r in rows if r.get("action") == runs[r["run_id"]]["baseline"]["action"])
        lines.append(
            f"| {model} | {sum(r['ok'] for r in rows)}/{len(rows)} "
            f"| {sum(1 for r in rows if r['ok'] and r['wake_s'] <= deadline_s)}/{len(rows)} "
            f"| {times[len(times) // 2]} / {times[-1]} | {len(calls)} "
            f"| {sum(1 for c in calls if not c.get('ok'))} "
            f"| {sum(1 for c in calls if c.get('ok') and not c.get('parsed'))} "
            f"| {sum(int(c.get('input_tokens') or 0) for c in calls):,} "
            f"| {sum(int(c.get('output_tokens') or 0) for c in calls):,} "
            f"| {sum(int(c.get('reasoning_tokens') or 0) for c in calls):,} "
            f"| {_cp(calls) / max(1, len(rows)):.1f} | {same}/{len(rows)} |"
        )
    lines += ["", "## Per wake", ""]
    lines += [
        "| event | recorded (model, action, market, p) | replay model | replay action, market, p | wake s | calls | tools ok | errors |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | --- |",
    ]
    for r in results:
        run = runs[r["run_id"]]
        base = run["baseline"]
        headline = str((run.get("event_details") or {}).get("headline") or run["event_id"])[:60]
        errors = "; ".join(
            f"{c['step']}: {c.get('failure_kind') or c.get('error', '')[:60]}" for c in r["calls"] if not c.get("ok")
        ) or (r.get("error", "")[:80] if not r["ok"] else "")
        lines.append(
            f"| {headline} | {base['model']}, {base['action']}, {base['slug'] or '-'}, {base['estimated_prob']} "
            f"| {r['model']} | {r.get('action') or 'FAILED'}, {r.get('slug') or '-'}, {r.get('estimated_prob')} "
            f"{('(skip: ' + r['skip_reason'] + ')') if r.get('skip_reason') else ''} "
            f"| {r['wake_s']} | {len(r['calls'])} "
            f"| {sum(1 for t in r['tools'] if t['ok'])}/{len(r['tools'])} | {errors or '-'} |"
        )
    lines += ["", "## Failed tool calls", ""]
    failed = [(r, t) for r in results for t in r["tools"] if not t["ok"]]
    lines += [f"- {r['model']} `{r['run_id']}` {t['tool']}: {t.get('error', '')}" for r, t in failed] or ["- none"]
    lines += ["", "## Per call (model, step: seconds, tokens in/out/reasoning, parsed)", ""]
    for r in results:
        lines.append(f"- **{r['model']}** `{r['run_id']}`: " + "; ".join(
            f"{c['step']}[{c['effort']}] {c['duration_s']}s "
            f"{c.get('input_tokens', 0)}/{c.get('output_tokens', 0)}/{c.get('reasoning_tokens', 0)} "
            f"{'ok' if c.get('parsed') else ('UNPARSED' if c.get('ok') else 'FAILED')}"
            for c in r["calls"]
        ))
    return "\n".join(lines) + "\n"


async def _replay(args: argparse.Namespace, runs: list[dict[str, Any]], snapshot: dict[str, Any], user_id: str) -> list[dict[str, Any]]:
    _install_recorder()
    gate = asyncio.Semaphore(max(1, args.concurrency))

    async def guarded(run: dict[str, Any], model: str) -> dict[str, Any]:
        async with gate:
            result = await _replay_one(run, model=model, snapshot=snapshot, user_id=user_id, agent_id=args.agent_id)
            print(
                f"{model:20} {run['run_id']} -> {result.get('action') or 'FAILED'} "
                f"in {result['wake_s']}s, {len(result['calls'])} calls"
                + (f" [{result['error'][:120]}]" if result.get("error") else ""),
                flush=True,
            )
            return result

    tasks = [guarded(run, model) for model in args.models for run in runs]
    return list(await asyncio.gather(*tasks))


def _offer_effort_for_measurement(models: list[str], level: str, budget: int) -> None:
    """In this process only: let each replayed model run ``level`` with ``budget``."""
    from dataclasses import replace

    from contracts.agent import model_profiles

    wanted = {m.lower() for m in models}
    for key, binding in list(model_profiles.AGENT_MODELS.items()):
        if binding.model.lower() in wanted:
            model_profiles.AGENT_MODELS[key] = replace(binding, think_budgets=((level, budget),))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agent-id", required=True, help="agent whose recorded wakes are replayed")
    parser.add_argument("--model", dest="models", action="append", default=[],
                        help="agent model to replay with (repeatable; default: the agent's own)")
    parser.add_argument("--entries", type=int, default=5, help="newest enter_position wakes to replay")
    parser.add_argument("--ignores", type=int, default=3, help="newest ignore_event wakes to replay")
    parser.add_argument("--run-id", dest="run_ids", action="append", default=[], help="replay exactly these runs")
    parser.add_argument("--concurrency", type=int, default=4, help="wakes replayed at once")
    parser.add_argument("--no-memory", action="store_true",
                        help="turn operator memory (and its scope gate) off for this replay")
    parser.add_argument("--effort", choices=("low", "medium", "high"), default=None,
                        help="replay Reasoning and Decision at this effort (measurement)")
    parser.add_argument("--think-budget", type=int, default=32_000,
                        help="thinking tokens allowed at --effort, on top of each stage's answer budget")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    # Event headlines carry curly quotes; a cp1252 console must not end the run.
    sys.stdout.reconfigure(errors="replace")

    from contracts.agent.model_profiles import normalize_agent_model
    from core.config import orchestrator_wake_deadline_s

    missing = [name for name in REQUIRED_ENV if not os.getenv(name)]
    print("env: " + ", ".join(f"{n}={'set' if os.getenv(n) else 'MISSING'}" for n in REQUIRED_ENV))
    if missing:
        print(f"cannot replay without {', '.join(missing)}")
        return 2

    runs = _pick_runs(args.agent_id, entries=args.entries, ignores=args.ignores, run_ids=args.run_ids)
    snapshot, user_id = _agent_snapshot(args.agent_id)
    requested = args.models or [str(snapshot.get("model") or "")]
    args.models = [normalize_agent_model(m) for m in requested]
    if not all(args.models):
        print(f"unknown agent model in {requested}")
        return 2
    print(f"agent {args.agent_id} ({snapshot.get('name')}), recorded model {snapshot.get('model')}; "
          f"replaying {len(runs)} wakes x {args.models}")
    for run in runs:
        headline = str((run.get("event_details") or {}).get("headline") or "")[:80]
        print(f"  {run['run_id']} {run['started_at'][:16]} {run['action']:15} {headline}")
    if args.dry_run:
        return 0
    if args.no_memory:
        os.environ["ORCHESTRATOR_MEMORY_PIN"] = "0"
    if args.effort:
        _offer_effort_for_measurement(args.models, args.effort, args.think_budget)
        snapshot = {**snapshot, "reasoning_effort": args.effort}
        print(f"effort {args.effort} for reasoning+decision, think budget {args.think_budget}")

    by_id = {run["run_id"]: {**run, "baseline": _baseline(run)} for run in runs}
    results = asyncio.run(_replay(args, runs, snapshot, user_id))
    out_dir = Path(tempfile.gettempdir()) / "conduence-replay" / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(
        {"agent_id": args.agent_id, "models": args.models, "memory": not args.no_memory,
         "effort": args.effort or "default",
         "think_budget": args.think_budget if args.effort else None,
         "baseline": {k: v["baseline"] for k, v in by_id.items()}, "results": results},
        indent=2, default=str,
    ))
    report = _report_md(results, by_id, orchestrator_wake_deadline_s())
    (out_dir / "report.md").write_text(report, encoding="utf-8")
    print(report)
    print(f"wrote {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
