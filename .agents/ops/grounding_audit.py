"""Audit recorded wakes: were the markets an agent entered grounded in its memory?

Read-only against Supabase (``orchestrator_runs``); nothing is written, no model
is called. For each recent ``enter_position`` run it reads what the entry's
memory path rested on (``context_snapshot.operator_memory.relied_on``, recorded
since the grounding work) and judges it with the same rules the live gate uses
(``orchestrator.loop.grounding.classify_entry``):

- placeholder_entity    the scope entity is a role name ("named exchange")
- market_not_about_entity  the market's wording shares nothing with the entity
- wrong_side / direction_unstated  the side contradicts, or ignores, the direction
                        memory gives the entity
- evidence_missing      a cited ev- id never existed in that wake
- path_not_recorded     a deeper entry whose path facts were not kept

Runs written before ``relied_on`` existed cannot be judged and are counted as
``unverifiable``, never as grounded. It also reports, per agent, how often scope-
enforced wakes ended ``memory_unrelated`` (the empty-scope rate: a gate that
refuses everything looks healthy until that number is read).

    python .agents/ops/grounding_audit.py [--limit 200] [--agent-id ID]

``report.json`` and ``report.md`` go to a fresh directory under the system temp
dir. The shadow baseline for each new check is its share in this report.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _src in ("packages/contracts/src", "packages/formatting/src", "services/orchestrator-worker/src"):
    if str(ROOT / _src) not in sys.path:
        sys.path.insert(0, str(ROOT / _src))


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    env = ROOT / ".env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _get(table: str, params: dict[str, str]) -> list[dict]:
    import httpx

    key = _env("SUPABASE_SERVICE_ROLE_KEY")
    response = httpx.get(
        f"{_env('SUPABASE_URL').rstrip('/')}/rest/v1/{table}",
        params=params,
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
        timeout=90,
    )
    response.raise_for_status()
    return response.json()


def audit_entries(runs: list[dict]) -> list[dict]:
    """One row per kept entry: ``{"run_id", "agent_id", "market", "issues"}``."""
    from orchestrator.loop.grounding import classify_entry

    rows: list[dict] = []
    for run in runs:
        memory = run.get("mem") or {}
        relied = {str(r.get("market") or "").lower(): r for r in memory.get("relied_on") or []}
        kept = [
            e for e in ((run.get("final") or {}).get("entries") or []) if not e.get("veto_reason")
        ]
        for entry in kept:
            market = str(entry.get("condition_id") or entry.get("slug") or "").lower()
            record = relied.get(market)
            rows.append(
                {
                    "run_id": run.get("run_id"),
                    "agent_id": run.get("agent_id"),
                    "market": market,
                    "issues": classify_entry(record) if record is not None else None,
                }
            )
    return rows


def empty_scope_rates(runs: list[dict]) -> dict[str, dict]:
    """Per agent: scope-enforced wakes, and how many skipped as memory_unrelated."""
    out: dict[str, dict] = defaultdict(lambda: {"enforced": 0, "memory_unrelated": 0})
    for run in runs:
        memory = run.get("mem") or {}
        if not memory.get("scope_enforced"):
            continue
        bucket = out[str(run.get("agent_id"))]
        bucket["enforced"] += 1
        if str(((run.get("final") or {}).get("skip_reason")) or "") == "memory_unrelated":
            bucket["memory_unrelated"] += 1
    return dict(out)


def report_md(summary: dict, rates: dict[str, dict], rows: list[dict]) -> str:
    lines = [f"# Grounding audit ({datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC)", ""]
    lines += [
        f"Entries: {summary['entries']} · judged: {summary['judged']} · "
        f"unverifiable (predate relied_on): {summary['unverifiable']} · "
        f"grounded: {summary['grounded']} · ungrounded: {summary['ungrounded']}",
        "",
        "## Ungrounded, by reason",
        "",
    ]
    lines += [f"- {issue}: {n}" for issue, n in summary["by_issue"].items()] or ["- none"]
    lines += ["", "## Empty-scope rate by agent (scope-enforced wakes)", ""]
    for agent, r in sorted(rates.items()):
        share = r["memory_unrelated"] / r["enforced"] if r["enforced"] else 0.0
        lines.append(f"- {agent}: {r['memory_unrelated']}/{r['enforced']} memory_unrelated ({share:.0%})")
    if not rates:
        lines.append("- no scope-enforced wakes in range")
    lines += ["", "## Ungrounded entries", ""]
    bad = [r for r in rows if r["issues"]]
    lines += [f"- `{r['run_id']}` {r['market'][:18]}…: {', '.join(r['issues'])}" for r in bad] or ["- none"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=200, help="newest completed runs to read")
    parser.add_argument("--agent-id", default="", help="only this agent")
    args = parser.parse_args(argv)
    if not (_env("SUPABASE_URL") and _env("SUPABASE_SERVICE_ROLE_KEY")):
        print("cannot audit without SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY")
        return 2
    from orchestrator.loop.grounding import summarize_audit

    select = (
        "run_id,agent_id,action,started_at,"
        "mem:context_snapshot->operator_memory,final:context_snapshot->loop_audit->final"
    )

    def fetch(extra: dict[str, str]) -> list[dict]:
        params = {
            "select": select,
            "status": "eq.completed",
            "order": "started_at.desc",
            "limit": str(max(1, args.limit)),
            **extra,
        }
        if args.agent_id:
            params["agent_id"] = f"eq.{args.agent_id}"
        return _get("orchestrator_runs", params)

    # Filtered on the server: the newest runs are mostly skips, and entries and
    # scope-enforced wakes are the two populations this audit is about.
    entered = fetch({"action": "eq.enter_position"})
    scoped = fetch({"context_snapshot->operator_memory->>scope_enforced": "eq.true"})
    rows = audit_entries(entered)
    summary = summarize_audit(rows)
    rates = empty_scope_rates(list(scoped))
    out_dir = Path(tempfile.gettempdir()) / "conduence-grounding-audit" / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(
        json.dumps({"summary": summary, "empty_scope": rates, "entries": rows}, indent=2, default=str)
    )
    report = report_md(summary, rates, rows)
    (out_dir / "report.md").write_text(report, encoding="utf-8")
    print(report)
    print(f"read {len(entered)} entered and {len(scoped)} scope-enforced runs; wrote {out_dir}")
    skips = Counter(
        (r.get("final") or {}).get("skip_reason", "")[:40] for r in scoped if r.get("action") != "enter_position"
    )
    print("scope-enforced skip reasons:", dict(skips.most_common(5)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
