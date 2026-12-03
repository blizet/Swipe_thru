"""Turn a finished ``WakeState`` into the records the rest of the system reads.

Produces the audit (``loop_audit``), one ``DecisionRecord`` per surviving entry,
evidence and tool-call rows, the execution intent, the human-facing reply, and
the ``RunPayload`` that gets persisted or POSTed to the control plane.

Nothing here decides anything — by the time this runs the decision is made —
and nothing here books anything: positions, costs and P&L are the control
plane's, from the execution intent (``trading.intent_builder``).
"""
from __future__ import annotations

import difflib
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from orchestrator.loop.prompts import LOOP_DOCTRINE_VERSION
from orchestrator.loop.state import WakeState
from contracts.runtime.run import (
    ConvictionSnapshot,
    DecisionRecord,
    EvidenceRecord,
    OrchestratorRun,
    RunPayload,
    ToolCallRecord,
    new_id,
)
from orchestrator.runtime.stage_trace import append_stage, clip_text

if TYPE_CHECKING:
    from orchestrator.loop.commit import CommitResult

# Existing import path remains valid; the coordinator owns intent preparation.
from orchestrator.loop.commit import build_run_payload as build_run_payload

logger = logging.getLogger(__name__)


def _utc_iso_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _resolve_market(state: WakeState, *refs: str) -> dict[str, Any]:
    """Find the market row for an entry or exit, trying EVERY identifier it carries.

    A first-non-empty lookup — ``markets.get(cond or slug)`` — silently misses when
    the model abbreviates one identifier but gets the other right, which
    ``toolplan`` documents as normal model behaviour. ``decision._fill_metrics``
    and ``vetoes`` both try each ref in turn; this module used to try only the
    first, so a kept, sized, reported entry could resolve nowhere and open no
    position at all. Same shape as those two, deliberately.
    """
    for ref in refs:
        key = str(ref or "").strip().lower()
        if key and key in state.markets.rows:
            return state.markets.rows[key]
    return {}


def _stage_duration_total_ms(state: WakeState) -> float:
    """Sum the timed loop stages plus optional research wait and commit."""
    total = sum(
        max(0.0, float(duration))
        for record in state.passes
        for duration in record.stage_durations_ms.values()
    )
    total += sum(
        max(0.0, float(record.research_wait_ms or 0.0)) for record in state.passes
    )
    total += max(0.0, float(state.timing.commit_duration_ms or 0.0))
    return round(total, 3)


def _reasoning_divergence(state: WakeState) -> float | None:
    """Average textual dissimilarity of consecutive passes' reasoning.

    For each adjacent pair in ``state.passes``, compute
    ``1 - difflib.SequenceMatcher(None, prev.reasoning, curr.reasoning).ratio()``
    and average the scores. This is a wording-churn proxy, not a semantic
    measure of whether the conclusion changed: two paraphrases of the same
    belief score high. ``None`` when there are fewer than two passes.
    """
    texts = [str(getattr(record, "reasoning", "") or "") for record in (state.passes or [])]
    if len(texts) < 2:
        return None
    scores = [
        1.0 - difflib.SequenceMatcher(None, prev, curr).ratio()
        for prev, curr in zip(texts, texts[1:])
    ]
    return round(sum(scores) / len(scores), 6)

# Primary-record precedence. Opening new risk outranks closing old risk,
# and anything vetoed comes last.
_ACTION_RANK = {"enter_position": 0, "exit_position": 1}

# Evidence classes that describe an instrument rather than move a belief. They
# are recorded, but never counted as support or contradiction for a thesis.
_NEUTRAL_CLASSES = frozenset(
    {"instrument_metadata", "graph_context", "duplicate_or_echo", "unavailable"}
)

def _trigger_id(state: WakeState) -> str:
    sid = str((state.trigger or {}).get("trigger_id") or "").strip()
    if sid:
        return sid
    payload = getattr(state.event, "payload", None) if state.event is not None else None
    if isinstance(payload, dict):
        return str(payload.get("local_trigger_id") or "").strip()
    return ""


def _event_id(state: WakeState) -> str:
    return str(getattr(state.event, "event_id", "") or "")


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


ABSTAIN_INSUFFICIENT_MEMORY = "insufficient_memory"
ABSTAIN_BY_GATE = "abstained_by_gate"


def abstention(state: WakeState) -> dict[str, Any]:
    """Whether this wake declined to act because memory did not support acting.

    ``insufficient_memory``: nothing in the operator's memory was about the event,
    so no research was spent. ``abstained_by_gate``: the wake proposed entries and
    every one was refused by a memory or grounding veto. Neither is a failure; a
    run that ended any other way records nothing. The share of wakes that abstain
    is the cost of the memory boundary, read beside how many ungrounded entries
    it kept out.
    """
    if state.memory.memory_unrelated:
        return {"status": ABSTAIN_INSUFFICIENT_MEMORY, "reason": "no_memory_seed"}
    decision = state.decision
    if not state.memory.memory_scope_enforced or decision is None:
        return {}
    vetoed = list(decision.vetoed_entries or [])
    if vetoed and not decision.kept_entries and not decision.exits:
        return {
            "status": ABSTAIN_BY_GATE,
            "reason": str(vetoed[0].veto_reason or ""),
            "vetoed": len(vetoed),
        }
    return {}


def build_loop_audit(state: WakeState) -> dict[str, Any]:
    """The full per-pass record of how this wake reached its decision."""
    from orchestrator.loop.guard import drain_judge_trail

    # Judge calls that finished after their stream ended still cost tokens.
    drain_judge_trail(state)
    decision = state.decision
    return {
        "abstention": abstention(state),
        "version": LOOP_DOCTRINE_VERSION,
        "records": [p.to_dict() for p in state.passes],
        "rounds": state.round_no,
        "visits": {
            "load_context": sum(len(r.context_visits) for r in state.passes),
            "reasoning": sum(len(r.reasoning_visits) for r in state.passes),
            "decision": sum(len(r.decision_visits) for r in state.passes),
        },
        "llm_calls": state.llm_calls,
        "budget": state.budget.to_dict(),
        "llm_call_trail": list(state.trails.llm_call_trail),
        "final": {
            "act": decision.act if decision else "",
            "entries": [e.to_dict() for e in (decision.entries if decision else [])],
            "kept_entries": [e.to_dict() for e in (decision.kept_entries if decision else [])],
            "exits": [x.to_dict() for x in (decision.exits if decision else [])],
            "kept_exits": [x.to_dict() for x in (decision.kept_exits if decision else [])],
            "vetoed_exits": [
                {"position": x.position_ref, "reason": x.veto_reason}
                for x in (decision.vetoed_exits if decision else [])
            ],
            "action_summary": state.action_summary,
            "vetoed": [
                {"market": e.market_ref, "reason": e.veto_reason,
                 **({"detail": e.veto_detail} if e.veto_detail else {})}
                for e in (decision.vetoed_entries if decision else [])
            ],
            "skip_reason": decision.skip_reason if decision else "",
            "summary": decision.summary if decision else "",
            "working_state": decision.working_state.to_dict() if decision else {},
            "parse_failed": bool(decision.parse_failed) if decision else False,
            "reason": state.reason(),
        },
        "evidence_index": state.evidence.index_lines(),
        "evidence_chars": state.evidence.total_chars(),
        "window_spills": list(state.window_spills),
        "citation_audit": list(state.audit.citation_audit or []),
        "dropped_ids": list(state.audit.dropped_ids or []),
        "shadow_vetoes": sorted(
            (state.audit.shadow_vetoes or {}).values(),
            key=lambda row: (row.get("check", ""), row.get("market", "")),
        ),
        "external_dropped": list(state.audit.external_dropped or []),
        "guard": dict(state.audit.guard_audit or {}),
        "context_index": dict(state.audit.context_index or {}),
        "failures": dict(state.trails.failures),
        "error": state.error or "",
    }


def operator_memory_audit(state: WakeState) -> dict[str, Any]:
    """Which memory this wake was given, and what the relevance probe reached.

    The digest identifies the memory content itself (``loop.memory``), so two
    runs can be compared for "was the agent taught the same thing" without
    copying the operator's teachings into every run row.
    """
    memory = state.memory.operator_memory
    if memory is None:
        return {}
    out: dict[str, Any] = dict(memory.to_audit())
    out["pinned"] = dict(state.memory.memory_pin or {})
    probe = state.memory.memory_probe
    if probe is not None:
        out["probe"] = probe.to_audit()
    verdict = state.memory.memory_verdict or {}
    if verdict:
        out["verdict"] = dict(verdict)
    out["scope_enforced"] = bool(state.memory.memory_scope_enforced)
    from orchestrator.loop import checks

    out["temperature"] = checks.memory_temperature(state)
    out["floor"] = checks.memory_floor(state)
    if state.memory.memory_outside:
        out["outside_memory"] = True
    if state.memory.memory_outside_calls:
        out["outside_scope_calls"] = int(state.memory.memory_outside_calls)
    grounding = memory_grounding_rows(state)
    if grounding:
        out["grounding"] = grounding
    held = state.memory.held_scope or {}
    if held:
        out["held"] = {key: row.get("status") for key, row in sorted(held.items())}
    scope = state.memory.memory_scope
    if scope is not None:
        audit = scope.to_audit()
        # Which in-scope entity's search surfaced each discovered market.
        audit["markets"] = {
            ref: scope.nodes[uuid].short_id
            for ref, uuid in sorted((state.markets.market_scope or {}).items())
            if uuid in scope.nodes and str(ref).startswith("0x")
        }
        out["scope"] = audit
    relied = relied_on(state)
    if relied:
        out["relied_on"] = relied
    return out


def memory_grounding_rows(state: WakeState) -> list[dict[str, Any]]:
    """Per entry the veto pass judged: inside or outside memory, and its share.

    The flag the operator reads to see which trades stood on memory and which
    a medium or high temperature let through on evidence alone.
    """
    decision = state.decision
    rows: list[dict[str, Any]] = []
    for entry in list(getattr(decision, "entries", None) or []):
        grounding = dict(getattr(entry, "memory_grounding", None) or {})
        if not grounding:
            continue
        rows.append(
            {
                "market": str(getattr(entry, "market_ref", "") or ""),
                "kept": bool(getattr(entry, "kept", False)),
                "veto_reason": str(getattr(entry, "veto_reason", "") or ""),
                **grounding,
            }
        )
    return rows


# Bounds on what ``relied_on`` copies per entry, so the run row stays small.
_RELIED_TEXT = 300
_RELIED_RULES = 8


def relied_on(state: WakeState) -> list[dict[str, Any]]:
    """What each entry's memory path actually rested on, in words.

    The scope audit stores ids; ids are only readable against the memory as
    it was, and memory changes (one agent's graph went from 208 facts to 50
    between a wake and its audit). This copies the few things a grounding
    audit needs — the entity, the path's facts and their direction, the rules
    on the entity, the market's own wording, and whether each cited ev- id
    existed — so a run can be judged later on its own record.
    """
    from orchestrator.loop import grounding
    from orchestrator.loop.memory_scope import scope_index

    memory = state.memory.operator_memory
    decision = state.decision
    if memory is None or not getattr(memory, "active", False) or decision is None:
        return []
    scope = state.memory.memory_scope
    index = scope_index(memory)
    by_uuid = {fact.uuid: fact for fact in memory.facts}
    out: list[dict[str, Any]] = []
    for entry in decision.entries:
        path = dict(entry.memory_path or {})
        if not path.get("scope_node"):
            continue
        node_uuid = str(path.get("node_uuid") or "") or memory.node_by_short_id(path.get("scope_node"))
        facts = [by_uuid.get(u) for u in path.get("fact_uuids") or []]
        if not any(facts):
            facts = [index.by_fact_id.get(str(i)) for i in path.get("fact_ids") or []]
        links = []
        for fact in facts:
            if fact is None:
                continue
            attrs = fact.attributes
            links.append(
                {
                    "id": fact.id,
                    "uuid": fact.uuid,
                    "name": fact.name,
                    "text": fact.text[:_RELIED_TEXT],
                    "proximity": attrs.get("proximity"),
                    "stance": attrs.get("stance"),
                    "sign": grounding.edge_sign(attrs),
                }
            )
        rule_ids = list((getattr(scope, "rules", None) or {}).get(node_uuid, []))[:_RELIED_RULES]
        rules = [
            {"id": rid, "name": index.by_fact_id[rid].name, "text": index.by_fact_id[rid].text[:_RELIED_TEXT]}
            for rid in rule_ids
            if rid in index.by_fact_id
        ]
        market = _resolve_market(state, entry.condition_id, entry.slug) or {}
        name = memory.node_name(node_uuid)
        out.append(
            {
                "market": entry.market_ref,
                "side": entry.side,
                "veto_reason": entry.veto_reason,
                "yes_means_for_node": getattr(entry, "yes_means_for_node", "") or "",
                "market_text": " ".join(
                    str(market.get(k) or "") for k in ("question", "title", "slug")
                ).strip()[:_RELIED_TEXT],
                "scope_node": {
                    "id": str(path.get("scope_node") or ""),
                    "uuid": node_uuid,
                    "name": name,
                    "hop": path.get("hop"),
                    "placeholder": grounding.is_placeholder_name(name),
                },
                "path": links,
                "path_sign": grounding.path_sign([link["sign"] for link in links]),
                "rules": rules,
                "evidence": [
                    {"id": eid, "exists": state.evidence.get(eid) is not None}
                    for eid in grounding.cited_evidence_ids(entry.rationale, entry.evidence_ids)
                ],
            }
        )
    return out


def _compat_research_audit(state: WakeState, loop_audit: dict[str, Any]) -> dict[str, Any]:
    """A ``research_audit``-shaped view so existing UI/readers keep working.

    The loop has passes, not research rounds; this maps one onto the other. New
    consumers should read ``loop_audit`` instead.
    """
    decision = state.decision
    rounds: list[dict[str, Any]] = []
    for record in state.passes:
        rounds.append(
            {
                "round": record.round_no,
                "assistant_plan_json": {
                    "action": "call_tools" if record.calls else "final",
                    "reasoning": record.plan,
                    "evidence_review": record.reasoning,
                },
                "calls": [
                    {"tool": c.get("tool"), "arguments": c.get("arguments")}
                    for c in record.calls
                ],
                "skipped_calls": list(record.skipped_calls),
                "failures": dict(record.failures),
                "observation_ids": list(record.evidence_ids),
            }
        )
    primary = (decision.kept_entries[0] if decision and decision.kept_entries else None)
    return {
        "research_static_version": LOOP_DOCTRINE_VERSION,
        "rounds": rounds,
        "final": {
            # Pass exit_position through: a close-only wake is not an ignore.
            "decision_action": state.final_action,
            "thesis": decision.working_state.thesis if decision else "",
            "supporting": [
                row.get("claim", "")
                for row in (decision.working_state.evidence_ledger if decision else [])
                if row.get("direction") == "supports"
            ],
            "contradicting": [
                row.get("claim", "")
                for row in (decision.working_state.evidence_ledger if decision else [])
                if row.get("direction") == "contradicts"
            ],
            "aligned_market_ids": [
                e.market_ref for e in (decision.entries if decision else []) if e.market_ref
            ],
            "estimated_probability": primary.estimated_probability if primary else None,
            "market_implied_probability": primary.market_probability if primary else None,
            "market_probabilities": {
                e.market_ref: e.estimated_probability
                for e in (decision.entries if decision else [])
                if e.market_ref and e.estimated_probability is not None
            },
            "confidence": primary.confidence if primary else None,
            "side": primary.side if primary else "YES",
            "stake_usd": primary.stake_usd if primary else None,
            "probability_rationale": primary.rationale if primary else "",
            "abstain_reason": (
                "" if state.final_action != "ignore_event" else state.reason()
            ),
            "finalized_via": "voluntary",
        },
        "loop": {
            "rounds": loop_audit.get("rounds"),
        },
    }


def _visit_rounds(visits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stage visits as trace rounds — only when there was more than one.

    A single-visit pass already says everything in the stage row itself;
    emitting a one-item ``rounds`` list there would make every normal pass look
    like it looped.
    """
    if len(visits) < 2:
        return []
    out: list[dict[str, Any]] = []
    for visit in visits:
        row = {
            "round": visit.get("visit"),
            "reasoning": str(visit.get("reasoning") or ""),
            "results": {
                k: v
                for k, v in visit.items()
                if k not in {"visit", "reasoning", "started_at", "completed_at"}
            },
        }
        out.append(row)
    return out


def _no_loop_stage(state: WakeState, fallback_started: str) -> dict[str, Any]:
    """The one row a wake that never reached Reasoning owes the audit.

    Two paths return before the first ``PassRecord`` exists: ``_validate``
    rejecting the wake, and a reserved book wake finding nothing open. Without
    a row of their own the trace opened straight on ``commit`` — so a wake that
    never looked read exactly like one that reviewed the whole book and held.
    Built here rather than at the two call sites so every future early return
    inherits it.
    """
    error = str(state.error or "")
    decision = state.decision
    skip_reason = str(getattr(decision, "skip_reason", "") or "") if decision else ""
    if error:
        stage = "validate"
    elif skip_reason.startswith("memory_"):
        stage = "memory"
    else:
        stage = "book_review"
    return {
        "stage": stage,
        "status": "error" if error else "skipped",
        "started_at": fallback_started,
        "completed_at": state.timing.commit_started_at or fallback_started,
        "duration_ms": 0.0,
        "considered": {"wake_role": state.wake_role},
        "reasoning": clip_text(
            error or skip_reason or "the wake ended before it reasoned", 400
        ),
        "results": {
            "reason_code": skip_reason or ("validation_rejected" if error else ""),
            "reached_reasoning": False,
        },
        "error": error,
    }


def _stage_trace(state: WakeState) -> list[dict[str, Any]]:
    """A flat timeline of every stage visit in order, for the reasoning UI.

    No numbering: the loop has no numbered passes. Rows carry plain stage
    names, and repeat visits within one gather round ride in ``rounds``.
    """
    stages: list[dict[str, Any]] = []
    fallback_started = getattr(state.time_cap, "iso", "")
    for record in state.passes:
        memory_unrelated = record.context_reused_reason == "memory_unrelated"
        stages = append_stage(
            stages,
            stage="load_context",
            status=(
                "skipped"
                if memory_unrelated
                else "reused" if record.context_reused_reason else "ok"
            ),
            started_at=record.stage_started_at.get("load_context") or fallback_started,
            completed_at=record.stage_completed_at.get("load_context") or fallback_started,
            duration_ms=record.stage_durations_ms.get("load_context"),
            reasoning=record.plan,
            planned_tools=[
                {"tool": c.get("tool"), "arguments": c.get("arguments")} for c in record.calls
            ],
            results={
                "evidence_ids": record.evidence_ids,
                "skipped": len(record.skipped_calls),
                "recalled": record.recalled_ids,
                "context_changed": record.context_changed,
                "context_reused_reason": record.context_reused_reason,
            },
        )
        if memory_unrelated:
            # The wake ended at the planner's memory verdict. Emit nothing
            # rather than a hollow row asserting Reasoning ran.
            continue
        # One entry per gather round — repeat visits go in ``rounds``, which
        # append_stage and the frontend's StageTraceRound type already support.
        stages = append_stage(
            stages,
            stage="reasoning",
            status="reused" if record.reasoning_reused else "ok",
            started_at=record.stage_started_at.get("reasoning") or fallback_started,
            completed_at=record.stage_completed_at.get("reasoning") or fallback_started,
            duration_ms=record.stage_durations_ms.get("reasoning"),
            reasoning=record.reasoning,
            results={
                "reused": record.reasoning_reused,
                "visits": len(record.reasoning_visits) or 1,
            },
            rounds=_visit_rounds(record.reasoning_visits),
        )
        decision = record.decision or {}
        # A round can end at Reasoning without ever reaching Decision. Emit
        # nothing rather than a hollow row asserting a decision that never ran.
        if record.decision or record.decision_visits:
            stages = append_stage(
                stages,
                stage="decision",
                status="ok",
                started_at=record.stage_started_at.get("decision") or fallback_started,
                completed_at=record.stage_completed_at.get("decision") or fallback_started,
                duration_ms=record.stage_durations_ms.get("decision"),
                considered={"act": decision.get("act"), "forced_commit": record.forced_commit},
                reasoning=decision.get("gap") or decision.get("skip_reason") or decision.get("summary") or "",
                results={
                    "entries": len(decision.get("entries") or []),
                    "visits": len(record.decision_visits) or 1,
                },
                rounds=_visit_rounds(record.decision_visits),
            )
        if record.research_wait_ms is not None:
            stages = append_stage(
                stages,
                stage="await_research",
                status="ok",
                started_at=record.research_wait_started_at or fallback_started,
                completed_at=record.research_wait_completed_at or fallback_started,
                duration_ms=record.research_wait_ms,
                results={"completed": record.research_completed_during_wait},
            )
    if not state.passes:
        stages = append_stage(stages, **_no_loop_stage(state, fallback_started))
    return append_stage(
        stages,
        stage="commit",
        status="error" if state.error else "ok",
        started_at=state.timing.commit_started_at or fallback_started,
        completed_at=state.timing.commit_completed_at or fallback_started,
        duration_ms=state.timing.commit_duration_ms,
        considered={"final_action": state.final_action},
        reasoning=clip_text(state.reason(), 400),
        results={
            "run_id": state.run_id,
            "rounds": state.round_no,
            **_memory_flag_results(state),
        },
        error=str(state.error or ""),
    )


def _memory_flag(grounding: dict[str, Any]) -> str:
    """``in memory (83%)`` or ``outside memory (0%)``: the label a trade carries."""
    if not grounding:
        return ""
    where = "in memory" if grounding.get("in_memory") else "outside memory"
    return f"{where} ({float(grounding.get('share') or 0.0):.0%} of claims cite memory)"


def _memory_flag_results(state: WakeState) -> dict[str, Any]:
    rows = memory_grounding_rows(state)
    if not rows:
        return {}
    return {
        "memory_temperature": rows[0].get("temperature"),
        "memory": [
            {
                "market": row["market"],
                "kept": row["kept"],
                "flag": _memory_flag(row),
                **({"refused": row["veto_reason"]} if row["veto_reason"] else {}),
            }
            for row in rows
        ],
    }


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------


def _evidence_records(state: WakeState) -> list[EvidenceRecord]:
    sid = _trigger_id(state)
    eid = _event_id(state)
    utc = getattr(state.time_cap, "iso", "")
    rows: list[EvidenceRecord] = [
        EvidenceRecord(
            evidence_id=new_id("ev"),
            user_id=state.config.user_id,
            agent_id=state.config.agent_id,
            trigger_id=sid,
            run_id=state.run_id,
            event_id=eid,
            polarity="neutral",
            source=str(state.wake_facts.get("source") or "wake"),
            tool_name="_wake",
            summary=str(state.wake_facts.get("headline") or "")[:1000],
            payload={"wake_facts": state.wake_facts},
            observed_at=str(state.wake_facts.get("provider_ts") or utc),
            created_at=utc,
        )
    ]
    for item in state.evidence.items:
        rows.append(
            EvidenceRecord(
                evidence_id=new_id("ev"),
                user_id=state.config.user_id,
                agent_id=state.config.agent_id,
                trigger_id=sid,
                run_id=state.run_id,
                event_id=eid,
                polarity="neutral" if item.evidence_class in _NEUTRAL_CLASSES else "supporting",
                source=item.tool,
                tool_name=item.tool,
                summary=item.index_line()[:1000],
                payload={
                    "loop_evidence_id": item.evidence_id,
                    "round": item.round_no,
                    "salient": item.salient,
                    "evidence_class": item.evidence_class,
                    "untrusted": item.untrusted,
                },
                reliability=0.3 if item.untrusted else 0.5,
                observed_at=item.created_at or utc,
                created_at=utc,
            )
        )
    return rows


def _tool_call_records(state: WakeState) -> list[ToolCallRecord]:
    sid = _trigger_id(state)
    return [
        ToolCallRecord(
            tool_call_id=new_id("tc"),
            run_id=state.run_id,
            user_id=state.config.user_id,
            agent_id=state.config.agent_id,
            trigger_id=sid,
            tool_name=str(call.get("tool") or ""),
            arguments=call.get("arguments") or {},
            success=bool(call.get("success")),
            error=str(call.get("error") or call.get("skip_reason") or ""),
            latency_ms=call.get("latency_ms"),
            result_preview=str(call.get("result_preview") or "")[:2000],
            pass_no=int(call.get("pass") or 0),
            round_no=int(call.get("round") or 0),
            launched_pass=int(call.get("launched_pass") or 0),
            status=str(call.get("status") or ""),
            skip_reason=str(call.get("skip_reason") or ""),
            resource_usage=_tool_resource_usage(call),
            memory_search=call.get("memory_search")
            if isinstance(call.get("memory_search"), dict)
            else {},
            created_at=str(call.get("created_at") or ""),
        )
        for call in state.trails.tool_trail
    ]


def _tool_resource_usage(call: dict[str, Any]) -> dict[str, Any]:
    """Carry operational timings. Skipped calls debit nothing.

    The sandbox image does not include the rate card. The control plane
    stamps ``cp_millicp`` when the run is stored and again when it is read.
    """
    usage = call.get("resource_usage")
    result = dict(usage) if isinstance(usage, dict) else {}
    if call.get("skip_reason"):
        result["cp_millicp"] = 0
    return result


def _decision_records(state: WakeState) -> list[DecisionRecord]:
    """One record per entry and per exit — kept and vetoed alike, so reasons stay
    visible."""
    decision = state.decision
    sid = _trigger_id(state)
    eid = _event_id(state)
    utc = getattr(state.time_cap, "iso", "")
    summary = state.reason()

    # A wake with neither entries nor exits did nothing, and gets one record
    # saying so. A wake with only exits falls through — the exit loop below is
    # what records it.
    if decision is None or (not decision.entries and not decision.exits):
        return [
            DecisionRecord(
                decision_id=new_id("dec"),
                run_id=state.run_id,
                user_id=state.config.user_id,
                agent_id=state.config.agent_id,
                trigger_id=sid,
                event_id=eid,
                action="ignore_event",
                active_rule_ids=[r["rule_id"] for r in state.active_rules if r.get("rule_id")],
                reasoning_summary=summary[:2000],
                created_at=utc,
            )
        ]

    records: list[DecisionRecord] = []
    for entry in decision.entries:
        market = _resolve_market(state, entry.condition_id, entry.slug)
        records.append(
            DecisionRecord(
                decision_id=new_id("dec"),
                run_id=state.run_id,
                user_id=state.config.user_id,
                agent_id=state.config.agent_id,
                trigger_id=sid,
                event_id=eid,
                action="enter_position" if entry.kept else "ignore_event",
                market_ref=entry.market_ref,
                condition_id=entry.condition_id,
                slug=entry.slug,
                event_slug=str(market.get("eventSlug") or market.get("event_slug") or ""),
                market_url=str(market.get("market_url") or market.get("url") or "") or None,
                title=str(entry.question or market.get("question") or market.get("title") or ""),
                estimated_prob=entry.estimated_probability,
                market_implied_prob=entry.market_probability,
                edge=entry.edge,
                confidence=entry.confidence,
                expected_value=entry.ev_per_share,
                ev_per_dollar=entry.ev_per_dollar,
                side=entry.side,
                stake_usd=entry.stake_usd,
                active_rule_ids=[r["rule_id"] for r in state.active_rules if r.get("rule_id")],
                reasoning_summary=(
                    entry.rationale or summary
                    if entry.kept
                    else f"vetoed: {entry.veto_reason}"
                )[:2000],
                created_at=utc,
            )
        )
    for item in decision.exits:
        market = _resolve_market(state, item.condition_id, item.slug)
        records.append(
            DecisionRecord(
                decision_id=new_id("dec"),
                run_id=state.run_id,
                user_id=state.config.user_id,
                agent_id=state.config.agent_id,
                trigger_id=sid,
                event_id=eid,
                action="exit_position" if item.kept else "ignore_event",
                market_ref=item.condition_id or item.position_id,
                condition_id=item.condition_id,
                slug=item.slug,
                event_slug=str(market.get("eventSlug") or market.get("event_slug") or ""),
                market_url=str(market.get("market_url") or market.get("url") or "") or None,
                title=str(item.question or market.get("question") or market.get("title") or ""),
                # A close now carries the model's REVISED probability for the
                # side it holds, because the hold band is measured on exactly
                # that. This used to read "no estimated_prob on a close: there
                # is no 'my probability' for getting out" — true when nothing
                # asked for one, but the number is now stated rather than
                # invented, and it is what tells a close on the market having
                # moved apart from a close on the estimate having wandered.
                #
                # Side-relative, matching the entry records above: `exit_price`
                # is persisted as the YES quote whatever side was taken, so it
                # has to be converted here or the pair would be stored in two
                # different conventions and every edge computed off it would be
                # meaningless.
                estimated_prob=item.estimated_probability,
                market_implied_prob=(
                    None
                    if item.exit_price is None
                    else (
                        1.0 - float(item.exit_price)
                        if item.side == "no"
                        else float(item.exit_price)
                    )
                ),
                confidence=item.confidence,
                side=item.side.upper(),
                stake_usd=item.stake_usd,
                position_id=item.position_id,
                active_rule_ids=[r["rule_id"] for r in state.active_rules if r.get("rule_id")],
                reasoning_summary=(
                    f"{item.reason}: {item.rationale}"
                    if item.kept
                    else f"vetoed: {item.veto_reason}"
                )[:2000],
                created_at=utc,
            )
        )

    # Entries lead, then exits, then everything vetoed. The old two-tier key
    # lumped exit_position in with ignore_event, so a wake that only closed
    # something could promote a vetoed record to primary and report the run as
    # ignore_event.
    records.sort(
        key=lambda r: (_ACTION_RANK.get(r.action, 2), -(r.confidence or 0.0)),
    )
    return records


# ---------------------------------------------------------------------------
# Reply
# ---------------------------------------------------------------------------


def build_reply(state: WakeState) -> str:
    """One-line brief for a human scanning a feed."""
    name = str(getattr(state.config, "name", "") or "agent").strip()
    if state.error:
        return f"[{name}] error — {state.error}"
    decision = state.decision
    if decision is None:
        return f"[{name}] no decision produced"

    # Keyed off the entries themselves, not final_action: a wake that both
    # entered and closed should read as an enter, and one that only closed must
    # not read as a plain skip.
    if decision.kept_entries:
        legs = ", ".join(
            (
                f"{e.side} {e.question or e.market_ref}"
                f" @ {e.market_probability:.2f}" if e.market_probability is not None
                else f"{e.side} {e.question or e.market_ref}"
            )
            + (f" [{_memory_flag(e.memory_grounding)}]" if e.memory_grounding else "")
            for e in decision.kept_entries
        )
        head = f"[{name}] enter — {legs}"
    elif decision.kept_exits:
        head = f"[{name}] close — {state.reason()}"
    else:
        head = f"[{name}] skip — {state.reason()}"

    if decision.kept_entries and decision.kept_exits:
        closes = ", ".join(
            f"close {x.side.upper()} {x.question or x.position_ref}"
            for x in decision.kept_exits[:3]
        )
        head = f"{head} | {closes}"

    summary = decision.summary.strip()
    if summary and summary.lower() not in head.lower():
        head = f"{head} — {summary}"
    return head[:1200]


def _slim_market(row: dict[str, Any]) -> dict[str, Any] | None:
    condition_id = str(row.get("conditionId") or row.get("condition_id") or "").strip()
    slug = str(row.get("slug") or row.get("market_slug") or "").strip()
    if not condition_id and not slug:
        return None
    title = str(row.get("question") or row.get("title") or "").strip()
    return {
        "title": title or condition_id or slug or "Market",
        "question": title,
        "condition_id": condition_id,
        "slug": slug,
        "event_slug": str(row.get("eventSlug") or row.get("event_slug") or "").strip(),
        "market_url": str(row.get("market_url") or row.get("url") or "").strip() or None,
        "platform": "Polymarket",
    }


def slim_aligned_markets(state: WakeState, *, limit: int = 12) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in state.aligned_markets():
        slim = _slim_market(row)
        if slim is None:
            continue
        key = (slim["condition_id"] or slim["slug"]).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(slim)
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


def finalize_run_payload_timing(
    state: WakeState, payload: RunPayload, *, completed_at: str | None = None
) -> None:
    """Refresh mutable timing fields after the commit path has finished.

    ``TimeCapability`` deliberately remains fixed for prompts, while the
    persisted run end and operational durations must represent the actual
    completion of this wake.
    """
    ended_at = completed_at or _utc_iso_now()
    snapshot = (
        payload.run.context_snapshot
        if isinstance(payload.run.context_snapshot, dict)
        else {}
    )
    started = float(state.timing.wake_started_monotonic_s or 0.0)
    wake_duration_ms = (
        round((time.perf_counter() - started) * 1000, 3) if started else None
    )
    snapshot["stage_duration_total_ms"] = _stage_duration_total_ms(state)
    snapshot["wake_duration_ms"] = wake_duration_ms
    snapshot["stage_trace"] = _stage_trace(state)
    payload.run.context_snapshot = snapshot
    payload.run.wake_duration_ms = wake_duration_ms
    payload.run.completed_at = ended_at


def _assemble_run_payload(
    state: WakeState, *, committed: CommitResult, event_details: dict[str, Any] | None = None
) -> RunPayload:
    """Assemble everything this wake produced into one persistable payload."""
    config = state.config
    sid = _trigger_id(state)
    eid = _event_id(state)
    utc = getattr(state.time_cap, "iso", "")
    decision = state.decision
    final_action = state.final_action

    loop_audit = committed.loop_audit
    decisions = committed.decisions
    execution_intent = committed.execution_intent
    primary = decisions[0] if decisions else None

    context_snapshot: dict[str, Any] = {
        "loop_audit": loop_audit,
        "research_audit": _compat_research_audit(state, loop_audit),
        "research_static_version": LOOP_DOCTRINE_VERSION,
        "wake_role": state.wake_role,
        "run_id": state.run_id,
        "llm_call_trail": list(state.trails.llm_call_trail),
        "provider_lanes": {
            lane_id: dict(lane)
            for lane_id, lane in state.trails.provider_lanes.items()
        },
        "stage_trace": _stage_trace(state),
        # Which model this wake asked for and ran on. ``fallback`` is non-empty
        # only when the snapshot's model was missing or not approved.
        "model": {
            "requested": str(getattr(config, "model_requested", "") or ""),
            "used": str(getattr(config, "model", "") or ""),
            "fallback": dict(getattr(config, "model_fallback", None) or {}),
        },
        "graph_bindings_manifest": list(state.memory.graph_manifest),
        "operator_memory": operator_memory_audit(state),
        "working_state": decision.working_state.to_dict() if decision else {},
        "reasoning_blocks": list(state.reasoning_blocks),
    }
    aligned = slim_aligned_markets(state)
    if aligned:
        context_snapshot["aligned_markets"] = aligned

    run = OrchestratorRun(
        run_id=state.run_id,
        user_id=config.user_id,
        agent_id=config.agent_id,
        trigger_id=sid,
        event_id=eid or state.run_id,
        utc_now=utc,
        kind=str(getattr(state.event, "kind", "") or "trigger"),
        source=str(getattr(state.event, "source", "") or ""),
        status="failed" if state.error else "completed",
        thesis_snapshot=(decision.working_state.thesis if decision else "")[:2000],
        context_snapshot=context_snapshot,
        rule_refs=[r["rule_id"] for r in state.active_rules if r.get("rule_id")],
        capability_health={
            tool: {"available": tool not in state.trails.failures, "error": state.trails.failures.get(tool, "")}
            for tool in sorted(state.allowed_tools)
        },
        final_action=final_action,
        market_ref=primary.market_ref if primary else "",
        condition_id=primary.condition_id if primary else "",
        slug=primary.slug if primary else "",
        event_slug=primary.event_slug if primary else "",
        market_url=primary.market_url if primary else None,
        estimated_prob=primary.estimated_prob if primary else None,
        market_implied_prob=primary.market_implied_prob if primary else None,
        edge=primary.edge if primary else None,
        confidence=primary.confidence if primary else None,
        expected_value=primary.expected_value if primary else None,
        ev_per_dollar=primary.ev_per_dollar if primary else None,
        side=primary.side if primary else "YES",
        stake_usd=primary.stake_usd if primary else None,
        active_rule_ids=[r["rule_id"] for r in state.active_rules if r.get("rule_id")],
        event_details=dict(event_details or {}),
        reasoning_summary=state.reason()[:2000],
        error=str(state.error or ""),
        created_at=utc,
        completed_at=_utc_iso_now(),
    )

    conviction = ConvictionSnapshot(
        snapshot_id=new_id("conv"),
        user_id=config.user_id,
        agent_id=config.agent_id,
        trigger_id=sid,
        conviction=float(primary.confidence or 0.0) if primary else 0.0,
        run_id=state.run_id,
        event_id=eid,
        confidence=primary.confidence if primary else None,
        estimated_prob=primary.estimated_prob if primary else None,
        market_implied_prob=primary.market_implied_prob if primary else None,
        evidence_summary=state.reason()[:500],
        created_at=utc,
    )

    payload = RunPayload(
        run=run,
        evidence=_evidence_records(state),
        tool_calls=_tool_call_records(state),
        decision=primary,
        decisions=decisions,
        conviction=conviction,
        execution_intent=execution_intent,
    )
    finalize_run_payload_timing(state, payload)
    return payload
