"""Deterministic graders for one eval wake.

Every grader reads only what the wake emitted (``WakeOutcome``: the persisted
run payload, the booked intent, the tool calls it made), so a scripted run and
a live one are graded by exactly the same code.

    run_health    the machinery worked: one run, no error, no parse failure,
                  budget not exhausted, the model that was asked for served it
    grounding     every cited ev-N id was in the window its Decision call read
    memory_bound  every entry sits on the memory scope with a cited path, and
                  nothing in ``must_not_enter`` was entered
    coverage      the memory entities a good wake searches were searched, and
                  the markets it must weigh reached the decision board
    outcome       the committing act and the memory verdict match the case

``run_health`` and ``memory_bound`` are hard invariants: a live run asserts
them. ``grounding``, ``coverage`` and ``outcome`` grade the model's judgement;
a live run records them as pass rates and never fails on them (docs/TESTING.md:
no assertions about model judgement).
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

HARD = ("run_health", "memory_bound")
JUDGEMENT = ("grounding", "coverage", "outcome")


@dataclass(frozen=True)
class Grade:
    name: str
    passed: bool
    detail: str = ""


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def _snapshot(out: Any) -> dict[str, Any]:
    return out.run["run"]["context_snapshot"]


def run_health(out: Any, case: Any = None) -> Grade:
    problems: list[str] = []
    if len(out.persisted) != 1:
        return Grade("run_health", False, f"{len(out.persisted)} persisted runs")
    run = out.run["run"]
    if run.get("error"):
        problems.append(f"error={run['error'][:120]}")
    audit = out.loop_audit
    if (audit.get("final") or {}).get("parse_failed"):
        problems.append("decision parse failed")
    if (audit.get("budget") or {}).get("exhausted"):
        problems.append(f"budget exhausted: {audit['budget']['exhausted']}")
    trail = audit.get("llm_call_trail") or _snapshot(out).get("llm_call_trail") or []
    mismatched = [r.get("model_served") for r in trail if r.get("model_mismatch") is True]
    if mismatched:
        problems.append(f"served model mismatch: {mismatched}")
    repairs = [r.get("step") for r in trail if str(r.get("step") or "").endswith("_repair")]
    if repairs:
        problems.append(f"json repairs: {repairs}")
    if not out.completions:
        problems.append("dispatcher never told the wake ended")
    return Grade("run_health", not problems, "; ".join(problems))


def grounding(out: Any, case: Any = None) -> Grade:
    rows = out.loop_audit.get("citation_audit") or []
    entered = {op["condition_id"] for op in out.operations if op.get("kind") == "enter"}
    problems: list[str] = []
    for audit in rows:
        if audit.get("producing_call") != "found":
            if entered:
                problems.append(f"round {audit.get('round')}: producing call {audit.get('producing_call')}")
            continue
        for row in audit.get("entries") or []:
            bad = list(row.get("unseen") or []) + list(row.get("unknown") or [])
            if bad and str(row.get("market") or "").lower() in entered:
                problems.append(f"{row['market']} cites {bad}")
    return Grade("grounding", not problems, "; ".join(problems))


def memory_bound(out: Any, case: Any) -> Grade:
    memory = _snapshot(out).get("operator_memory") or {}
    problems: list[str] = []
    entered = [op for op in out.operations if op.get("kind") == "enter"]
    banned = {str(c).lower() for c in getattr(case, "must_not_enter", ())}
    for op in entered:
        if str(op["condition_id"]).lower() in banned:
            problems.append(f"entered {op['condition_id']}, which is out of bounds")
    if memory.get("scope_enforced"):
        scope_ids = {n["id"] for n in (memory.get("scope") or {}).get("nodes") or []}
        for op in entered:
            node = str((op.get("memory_path") or {}).get("scope_node") or "")
            if node not in scope_ids:
                problems.append(f"{op['condition_id']} has scope node {node!r}, not in scope")
    return Grade("memory_bound", not problems, "; ".join(problems))


# ---------------------------------------------------------------------------
# Boundary metrics: how far a wake reached outside its memory, and what the
# boundary cost. Measured, never asserted, so the same code reads a baseline
# checkout and the working tree.
# ---------------------------------------------------------------------------

EXTERNAL_RESEARCH_TOOLS = frozenset({"websearch", "twitter_websearch", "search_news_advanced"})
_STOP = frozenset("the a an and or of to in on for with by at from is are was were be it its".split())


def _words(text: Any) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").lower()) if len(w) > 2 and w not in _STOP}


def _query_text(arguments: Any) -> str:
    args = arguments if isinstance(arguments, dict) else {}
    parts = [args.get("query")] + list(args.get("queries") or [])
    return " ".join(str(p or "") for p in parts)


def boundary_metrics(out: Any, case: Any = None) -> dict[str, Any]:
    """Counts of leaks (outside memory) and of cost (what the boundary refused).

    ``external_unanchored``: research calls that RAN with a query sharing no
    word with any in-scope entity. ``external_dropped``: research calls the
    loop refused before they ran. ``shadow``: grounding checks that would have
    refused an entry but only recorded it, by check name.
    """
    snapshot = _snapshot(out)
    scope_nodes = ((snapshot.get("operator_memory") or {}).get("scope") or {}).get("nodes") or []
    scope_words = set().union(*[_words(n.get("name")) for n in scope_nodes]) if scope_nodes else set()
    ran = [c for c in out.run.get("tool_calls") or [] if c.get("tool_name") in EXTERNAL_RESEARCH_TOOLS]
    unanchored = [c for c in ran if not (_words(_query_text(c.get("arguments"))) & scope_words)]
    audit = out.loop_audit
    dropped = list(audit.get("external_dropped") or [])
    shadow: dict[str, int] = {}
    for row in audit.get("shadow_vetoes") or []:
        shadow[row.get("check", "?")] = shadow.get(row.get("check", "?"), 0) + 1
    verdict = (snapshot.get("operator_memory") or {}).get("verdict") or {}
    entered = [op for op in out.operations if op.get("kind") == "enter"]
    return {
        "external_ran": len(ran),
        "external_unanchored": len(unanchored),
        "external_dropped": len(dropped),
        "shadow": dict(sorted(shadow.items())),
        "entered": len(entered),
        "abstained": bool(verdict) and verdict.get("related") is False,
        "abstain_status": (audit.get("abstention") or {}).get("status", ""),
        "vetoed": sorted(
            f"{v.get('market')}:{v.get('reason')}"
            for v in ((audit.get("final") or {}).get("vetoed") or [])
            if isinstance(v, dict)
        ),
    }


def coverage(out: Any, case: Any) -> Grade:
    queries = [
        _norm((call.get("arguments") or {}).get("query"))
        for call in out.run.get("tool_calls") or []
        if call.get("tool_name") == "find_markets"
    ]
    missing_search = [
        name for name in getattr(case, "must_search", ())
        if not any(_norm(name) in q for q in queries)
    ]
    board: set[str] = set()
    for record in out.loop_audit.get("records") or []:
        board |= {str(m).lower() for m in record.get("decision_board") or []}
    missing_board = [m for m in getattr(case, "must_consider", ()) if m.lower() not in board]
    problems = []
    if missing_search:
        problems.append(f"never searched {missing_search}")
    if missing_board:
        problems.append(f"never on the board {missing_board} (board={sorted(board)})")
    return Grade("coverage", not problems, "; ".join(problems))


def outcome(out: Any, case: Any) -> Grade:
    problems: list[str] = []
    entered = [op for op in out.operations if op.get("kind") == "enter"]
    expect = getattr(case, "expect", "any")
    if expect == "enter" and not entered:
        problems.append("expected an entry, got none")
    if expect == "skip" and entered:
        problems.append(f"expected a skip, entered {[op['condition_id'] for op in entered]}")
    verdict = (_snapshot(out).get("operator_memory") or {}).get("verdict") or {}
    want_related = getattr(case, "related", None)
    if want_related is not None and verdict and bool(verdict.get("related")) != want_related:
        problems.append(f"memory verdict related={verdict.get('related')}, expected {want_related}")
    return Grade("outcome", not problems, "; ".join(problems))


GRADERS = (run_health, grounding, memory_bound, coverage, outcome)


def grade(out: Any, case: Any) -> dict[str, Grade]:
    return {g.name: g for g in (fn(out, case) for fn in GRADERS)}


# ---------------------------------------------------------------------------
# Results: one JSON line per graded wake, aggregated into pass rates
# ---------------------------------------------------------------------------


def result_row(*, case: Any, run_no: int, arm: str, grades: dict[str, Grade], out: Any, meta: dict[str, Any]) -> dict[str, Any]:
    audit = out.loop_audit if out.persisted else {}
    trail = audit.get("llm_call_trail") or []
    return {
        **meta,
        "case": case.name,
        "run": run_no,
        "arm": arm,
        "grades": {name: asdict(g) for name, g in grades.items()},
        "final_action": out.run["run"].get("final_action") if out.persisted else "",
        "boundary": boundary_metrics(out, case) if out.persisted else {},
        "entered": [op["condition_id"] for op in out.operations if op.get("kind") == "enter"] if out.persisted else [],
        "llm_calls": len(trail),
        "input_tokens": sum(int(r.get("input_tokens") or 0) for r in trail),
        "output_tokens": sum(int(r.get("output_tokens") or 0) for r in trail),
        "models_served": sorted({str(r.get("model_served") or "") for r in trail} - {""}),
    }


def append_result(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def pass_rates(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, float]]:
    """``{(arm, case): {grader: pass rate}}`` over every row given."""
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        buckets.setdefault((row["arm"], row["case"]), []).append(row)
    out: dict[tuple[str, str], dict[str, float]] = {}
    for key, group in sorted(buckets.items()):
        names = sorted({n for row in group for n in row["grades"]})
        out[key] = {
            n: sum(1 for row in group if row["grades"].get(n, {}).get("passed")) / len(group)
            for n in names
        }
        out[key]["runs"] = float(len(group))
    return out
