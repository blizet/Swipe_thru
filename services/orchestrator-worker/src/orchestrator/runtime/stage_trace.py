"""Bounded per-stage run ledger for the Stage reasoning UI section."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def _utc_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def clip_text(value: Any, n: int = 400) -> str:
    text = str(value or "").strip()
    if len(text) <= n:
        return text
    return text[: n - 1] + "…"


def append_stage(
    stages: list[dict[str, Any]] | None,
    *,
    stage: str,
    status: str = "ok",
    started_at: str = "",
    completed_at: str = "",
    duration_ms: float | None = None,
    considered: dict[str, Any] | None = None,
    reasoning: str = "",
    planned_tools: list[dict[str, Any]] | None = None,
    results: dict[str, Any] | None = None,
    error: str = "",
    rounds: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return a new stage_trace list with one bounded entry appended."""
    out = list(stages or [])
    entry: dict[str, Any] = {
        "stage": str(stage or "").strip(),
        "status": str(status or "ok").strip() or "ok",
        "started_at": started_at or "",
        "completed_at": completed_at or _utc_iso(),
        "duration_ms": duration_ms,
        "considered": considered if isinstance(considered, dict) else {},
        # Keep full stage reasoning for the Trace UI (was clipped to 600 chars).
        "reasoning": str(reasoning or "").strip(),
        "planned_tools": list(planned_tools or [])[:12],
        "results": results if isinstance(results, dict) else {},
        "error": clip_text(error, 300),
    }
    if rounds:
        entry["rounds"] = list(rounds)[:16]
    out.append(entry)
    return out


def research_rounds_from_audit(
    audit: dict[str, Any] | None,
    trail: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Nest research_audit rounds with matched trail result previews."""
    audit = audit if isinstance(audit, dict) else {}
    trail = [t for t in (trail or []) if isinstance(t, dict)]
    rounds_out: list[dict[str, Any]] = []
    for rnd in (audit.get("rounds") or [])[:16]:
        if not isinstance(rnd, dict):
            continue
        round_no = int(rnd.get("round") or 0)
        plan = rnd.get("assistant_plan_json")
        if not isinstance(plan, dict):
            plan = {}
        calls = [
            c for c in (rnd.get("calls") or []) if isinstance(c, dict)
        ][:8]
        matched = [
            {
                "tool": t.get("tool"),
                "success": t.get("success"),
                "latency_ms": t.get("latency_ms"),
                "error": clip_text(t.get("error"), 160),
                "result_preview": clip_text(t.get("result_preview"), 500),
                "skip_reason": t.get("skip_reason"),
            }
            for t in trail
            if int(t.get("round") or 0) == round_no
        ][:8]
        reasoning = (
            clip_text(
                plan.get("notes")
                or plan.get("reasoning")
                or plan.get("reply")
                or plan.get("thesis"),
                1200,
            )
        )
        evidence_review = plan.get("evidence_review")
        if evidence_review is not None:
            evidence_review = clip_text(evidence_review, 1200)
        else:
            evidence_review = None
        finalized_via = plan.get("finalized_via") or rnd.get("finalized_via")
        if finalized_via is not None:
            finalized_via = str(finalized_via).strip() or None
        rounds_out.append(
            {
                "round": round_no,
                "plan": {
                    "action": plan.get("action"),
                    "calls": calls,
                    "forced": bool(plan.get("forced")),
                },
                "reasoning": reasoning,
                "evidence_review": evidence_review,
                "finalized_via": finalized_via,
                "planned_tools": calls,
                "results": matched,
                "skipped_calls": list(rnd.get("skipped_calls") or [])[:8],
                "failures": dict(rnd.get("failures") or {}),
            }
        )
    return rounds_out
