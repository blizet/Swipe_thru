"""Probe: on real paper runs, does every kept entry have its position?

Read-only against the real Supabase project. For recent ``enter_position``
runs, the entries the run record kept are compared with the ``agent_markets``
rows that agent holds or held on the same market. (``entry_run_id`` would be
the exact join, but most paper rows leave it empty.) A kept entry without a position is the "entered, but nothing
opened" failure. Runs of agents that no longer exist are excluded: their
positions are gone with them. A mismatch fails the probe and is listed in the
failure message.

    python -m pytest tests/integration/test_record_vs_positions.py -q
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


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
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def compare(run: dict, positions: list[dict]) -> dict:
    """``{"missing": kept-but-not-opened, "extra": opened-but-not-kept}``."""
    entries = ((run.get("final") or {}).get("entries")) or []
    kept = {str(e.get("condition_id") or "").lower() for e in entries if not e.get("veto_reason")}
    opened = {str(p.get("condition_id") or "").lower() for p in positions}
    kept.discard("")
    opened.discard("")
    return {"missing": sorted(kept - opened), "extra": sorted(opened - kept)}


def test_compare_names_both_directions() -> None:
    run = {"final": {"entries": [{"condition_id": "0xA"}, {"condition_id": "0xB", "veto_reason": "x"}]}}
    assert compare(run, [{"condition_id": "0xc"}]) == {"missing": ["0xa"], "extra": ["0xc"]}


# optional: needs real Supabase credentials; absent on CI and without .env.
@pytest.mark.optional
def test_recent_paper_runs_booked_what_they_kept() -> None:
    if not (_env("SUPABASE_URL") and _env("SUPABASE_SERVICE_ROLE_KEY")):
        pytest.skip("Supabase credentials not set")
    runs = _get(
        "orchestrator_runs",
        {
            "select": "run_id,agent_id,started_at,final:context_snapshot->loop_audit->final",
            "action": "eq.enter_position",
            "status": "eq.completed",
            "order": "started_at.desc",
            "limit": "100",
        },
    )
    agents = {r["agent_id"] for r in _get("agent_registry", {"select": "agent_id"})}
    mismatches = []
    checked = 0
    for run in runs:
        if run["agent_id"] not in agents:
            continue
        checked += 1
        kept = [
            e for e in ((run.get("final") or {}).get("entries") or []) if not e.get("veto_reason")
        ]
        held = []
        for e in kept:
            held += _get(
                "agent_markets",
                {
                    "select": "condition_id,trading_mode,entry_run_id",
                    "agent_id": f"eq.{run['agent_id']}",
                    "condition_id": f"eq.{e.get('condition_id')}",
                },
            )
        diff = compare(run, [p for p in held if str(p.get("trading_mode") or "paper") == "paper"])
        if diff["missing"]:
            mismatches.append((run["run_id"], run["started_at"][:16], diff["missing"]))
    detail = "\n  ".join(f"{run_id} {started} {missing}" for run_id, started, missing in mismatches)
    assert not mismatches, (
        f"{len(mismatches)} of {checked} enter_position runs kept an entry that no position "
        f"holds (run, started, missing markets):\n  {detail}"
    )
