"""Run records — what one wake reports, and the shape the control plane persists.

The sandbox builds a ``RunPayload`` at the end of every wake and POSTs it; the
control plane parses it and writes the ledger. One definition of every record
on that boundary, so a field one side writes is a field the other reads.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


@dataclass
class EvidenceRecord:
    evidence_id: str
    user_id: str
    agent_id: str
    trigger_id: str
    run_id: str
    event_id: str = ""
    polarity: str = "neutral"
    source: str = ""
    tool_name: str = ""
    summary: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    market_ref: str = ""
    entity_ref: str = ""
    reliability: float = 0.5
    observed_at: str = ""
    graph_projected: bool = False
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EvidenceRecord":
        return cls(
            evidence_id=str(raw.get("evidence_id") or new_id("ev")),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
            run_id=str(raw.get("run_id") or ""),
            event_id=str(raw.get("event_id") or ""),
            polarity=str(raw.get("polarity") or "neutral"),
            source=str(raw.get("source") or ""),
            tool_name=str(raw.get("tool_name") or ""),
            summary=str(raw.get("summary") or ""),
            payload=dict(raw.get("payload") or {})
            if isinstance(raw.get("payload"), dict)
            else {},
            market_ref=str(raw.get("market_ref") or ""),
            entity_ref=str(raw.get("entity_ref") or ""),
            reliability=float(raw.get("reliability") if raw.get("reliability") is not None else 0.5),
            observed_at=str(raw.get("observed_at") or ""),
            graph_projected=bool(raw.get("graph_projected")),
            created_at=str(raw.get("created_at") or ""),
        )

@dataclass
class ToolCallRecord:
    tool_call_id: str
    run_id: str
    user_id: str
    agent_id: str
    trigger_id: str
    tool_name: str
    capability: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    success: bool = False
    error: str = ""
    latency_ms: float | None = None
    result_preview: str = ""
    pass_no: int = 0
    round_no: int = 0
    launched_pass: int = 0
    status: str = ""
    skip_reason: str = ""
    resource_usage: dict[str, Any] = field(default_factory=dict)
    #: A memory search's query and Zep hits, for the trace UI (empty otherwise).
    memory_search: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ToolCallRecord":
        return cls(
            tool_call_id=str(raw.get("tool_call_id") or new_id("tc")),
            run_id=str(raw.get("run_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
            tool_name=str(raw.get("tool_name") or ""),
            capability=str(raw.get("capability") or ""),
            arguments=dict(raw.get("arguments") or {})
            if isinstance(raw.get("arguments"), dict)
            else {},
            success=bool(raw.get("success")),
            error=str(raw.get("error") or ""),
            latency_ms=raw.get("latency_ms"),
            result_preview=str(raw.get("result_preview") or ""),
            pass_no=int(raw.get("pass_no") or raw.get("pass") or 0),
            round_no=int(raw.get("round_no") or raw.get("round") or 0),
            launched_pass=int(raw.get("launched_pass") or 0),
            status=str(raw.get("status") or ""),
            skip_reason=str(raw.get("skip_reason") or ""),
            resource_usage=dict(raw.get("resource_usage") or {})
            if isinstance(raw.get("resource_usage"), dict)
            else {},
            memory_search=dict(raw.get("memory_search") or {})
            if isinstance(raw.get("memory_search"), dict)
            else {},
            created_at=str(raw.get("created_at") or ""),
        )

@dataclass
class ConvictionSnapshot:
    snapshot_id: str
    user_id: str
    agent_id: str
    trigger_id: str
    conviction: float
    run_id: str = ""
    event_id: str = ""
    confidence: float | None = None
    estimated_prob: float | None = None
    market_implied_prob: float | None = None
    evidence_summary: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ConvictionSnapshot":
        return cls(
            snapshot_id=str(raw.get("snapshot_id") or new_id("conv")),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
            conviction=float(raw.get("conviction") or 0.0),
            run_id=str(raw.get("run_id") or ""),
            event_id=str(raw.get("event_id") or ""),
            confidence=raw.get("confidence"),
            estimated_prob=raw.get("estimated_prob"),
            market_implied_prob=raw.get("market_implied_prob"),
            evidence_summary=str(raw.get("evidence_summary") or ""),
            created_at=str(raw.get("created_at") or ""),
        )

@dataclass
class DecisionRecord:
    decision_id: str
    run_id: str
    user_id: str
    agent_id: str
    trigger_id: str
    action: str
    event_id: str = ""
    market_ref: str = ""
    condition_id: str = ""
    slug: str = ""
    event_slug: str = ""
    market_url: str | None = None
    title: str = ""
    estimated_prob: float | None = None
    market_implied_prob: float | None = None
    edge: float | None = None
    confidence: float | None = None
    expected_value: float | None = None
    ev_per_dollar: float | None = None
    side: str = "YES"
    stake_usd: float | None = None
    conviction_before: float | None = None
    conviction_after: float | None = None
    active_rule_ids: list[str] = field(default_factory=list)
    supporting_evidence_ids: list[str] = field(default_factory=list)
    contradicting_evidence_ids: list[str] = field(default_factory=list)
    reasoning_summary: str = ""
    position_id: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DecisionRecord":
        market_url_raw = raw.get("market_url")
        market_url = (
            str(market_url_raw).strip()
            if market_url_raw not in (None, "")
            else None
        )
        return cls(
            decision_id=str(raw.get("decision_id") or new_id("dec")),
            run_id=str(raw.get("run_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
            action=str(raw.get("action") or "ignore_event"),
            event_id=str(raw.get("event_id") or ""),
            market_ref=str(raw.get("market_ref") or ""),
            condition_id=str(raw.get("condition_id") or ""),
            slug=str(raw.get("slug") or ""),
            event_slug=str(raw.get("event_slug") or ""),
            market_url=market_url,
            title=str(raw.get("title") or raw.get("question") or ""),
            estimated_prob=raw.get("estimated_prob"),
            market_implied_prob=raw.get("market_implied_prob"),
            edge=raw.get("edge"),
            confidence=raw.get("confidence"),
            expected_value=raw.get("expected_value")
            if raw.get("expected_value") is not None
            else raw.get("ev_per_share"),
            ev_per_dollar=raw.get("ev_per_dollar"),
            side=str(raw.get("side") or "YES"),
            stake_usd=raw.get("stake_usd"),
            conviction_before=raw.get("conviction_before"),
            conviction_after=raw.get("conviction_after"),
            active_rule_ids=[str(x) for x in (raw.get("active_rule_ids") or [])],
            supporting_evidence_ids=[
                str(x) for x in (raw.get("supporting_evidence_ids") or [])
            ],
            contradicting_evidence_ids=[
                str(x) for x in (raw.get("contradicting_evidence_ids") or [])
            ],
            reasoning_summary=str(raw.get("reasoning_summary") or ""),
            position_id=str(raw.get("position_id") or ""),
            created_at=str(raw.get("created_at") or ""),
        )

@dataclass
class OrchestratorRun:
    run_id: str
    user_id: str
    agent_id: str
    trigger_id: str
    event_id: str
    utc_now: str
    kind: str = "trigger"
    source: str = ""
    status: str = "completed"
    thesis_snapshot: str = ""
    context_snapshot: dict[str, Any] = field(default_factory=dict)
    rule_refs: list[str] = field(default_factory=list)
    capability_health: dict[str, Any] = field(default_factory=dict)
    conviction_before: float | None = None
    conviction_after: float | None = None
    final_action: str = "ignore_event"
    market_ref: str = ""
    condition_id: str = ""
    market_id: str = ""
    slug: str = ""
    event_slug: str = ""
    market_url: str | None = None
    estimated_prob: float | None = None
    market_implied_prob: float | None = None
    edge: float | None = None
    confidence: float | None = None
    expected_value: float | None = None
    ev_per_dollar: float | None = None
    side: str = "YES"
    stake_usd: float | None = None
    active_rule_ids: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    event_details: dict[str, Any] = field(default_factory=dict)
    reasoning_summary: str = ""
    error: str = ""
    created_at: str = ""
    completed_at: str | None = None
    wake_duration_ms: float | None = None
    resource_usage: dict[str, Any] = field(default_factory=dict)
    #: One logical wake is ``event_id`` across retries; these say which
    #: delivery attempt (minted by the dispatcher) and which worker process
    #: (minted at boot) produced this row.
    attempt_id: str = ""
    worker_generation: str = ""
    #: Failure class for a non-completed outcome (``timed_out``,
    #: ``interrupted``, a provider class from ``vendors.transport``), not prose.
    error_class: str = ""
    langsmith_trace_id: str = ""
    # Written by the control plane, never trusted from a worker callback.
    execution_outcome: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_db_dict(
        self,
        *,
        evidence: list[EvidenceRecord] | None = None,
        tool_calls: list[ToolCallRecord] | None = None,
        decision: DecisionRecord | None = None,
    ) -> dict[str, Any]:
        ev_rows = [e.to_dict() for e in evidence] if evidence is not None else list(self.evidence)
        tc_rows = [t.to_dict() for t in tool_calls] if tool_calls is not None else list(self.tool_calls)
        # The decision is stored flattened in the ``action`` .. ``stake_usd``
        # columns below, in ``orchestrator_decisions``, and in the run trace.
        # The table's ``decision`` jsonb and ``markets_opened`` uuid[] columns
        # have no writer anywhere in the repo and read as ``{}`` / ``{}`` on
        # every run; do not read an "opened market" from them.
        row: dict[str, Any] = {
            "run_id": self.run_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "trigger_id": self.trigger_id,
            "event_id": self.event_id,
            "kind": self.kind,
            "source": self.source,
            "status": self.status,
            "utc_now": self.utc_now,
            "thesis_snapshot": self.thesis_snapshot,
            "context_snapshot": self.context_snapshot,
            "rule_refs": self.rule_refs,
            "capability_health": self.capability_health,
            "conviction_before": self.conviction_before,
            "conviction_after": self.conviction_after,
            "action": decision.action if decision else self.final_action,
            "market_ref": decision.market_ref if decision else self.market_ref,
            "condition_id": decision.condition_id if decision else self.condition_id,
            "market_id": self.market_id,
            "slug": decision.slug if decision else self.slug,
            "event_slug": decision.event_slug if decision else self.event_slug,
            "market_url": decision.market_url if decision else self.market_url,
            "estimated_prob": decision.estimated_prob if decision else self.estimated_prob,
            "market_implied_prob": decision.market_implied_prob
            if decision
            else self.market_implied_prob,
            "edge": decision.edge if decision else self.edge,
            "confidence": decision.confidence if decision else self.confidence,
            "expected_value": decision.expected_value
            if decision
            else self.expected_value,
            "ev_per_dollar": decision.ev_per_dollar
            if decision
            else self.ev_per_dollar,
            "side": decision.side if decision else self.side,
            "stake_usd": decision.stake_usd if decision else self.stake_usd,
            "active_rule_ids": decision.active_rule_ids if decision else self.active_rule_ids,
            "evidence": ev_rows,
            "tool_calls": tc_rows,
            "event_details": self.event_details if isinstance(self.event_details, dict) else {},
            "reasoning_summary": (
                decision.reasoning_summary if decision and decision.reasoning_summary else self.reasoning_summary
            ),
            "error": self.error,
            "created_at": self.created_at,
            "completed_at": self.completed_at,
            "wake_duration_ms": self.wake_duration_ms,
            "resource_usage": self.resource_usage,
            # The row is written once, after the wake has already finished, so
            # the column default ('processing') is never the truth -- and no
            # code anywhere updates it afterwards, which left every run on
            # record permanently mid-flight.
            "run_status": "failed" if str(self.error or "").strip() else "completed",
        }
        # The trace id had a column all along and was dropped here, so every
        # stored run read NULL. The identity columns are newer: sent only when
        # set, so a database without the migration still takes ordinary runs.
        for key in ("langsmith_trace_id", "attempt_id", "worker_generation", "error_class"):
            value = str(getattr(self, key) or "").strip()
            if value:
                row[key] = value
        # started_at defaults to now() at INSERT, which is after the wake ended
        # -- that is what made completed_at read as earlier than started_at.
        # created_at is the wake's own start stamp (see loop/record.py), so send
        # it; omit the key entirely when unset so the default still applies
        # rather than sending an empty string to a NOT NULL timestamptz.
        if str(self.created_at or "").strip():
            row["started_at"] = self.created_at
        return row

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "OrchestratorRun":
        evidence_raw = raw.get("evidence") or []
        tool_calls_raw = raw.get("tool_calls") or []
        event_details_raw = raw.get("event_details") or {}
        return cls(
            run_id=str(raw.get("run_id") or new_id("run")),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
            event_id=str(raw.get("event_id") or ""),
            utc_now=str(raw.get("utc_now") or now_iso()),
            kind=str(raw.get("kind") or "trigger"),
            source=str(raw.get("source") or ""),
            status=str(raw.get("status") or "completed"),
            thesis_snapshot=str(raw.get("thesis_snapshot") or ""),
            context_snapshot=dict(raw.get("context_snapshot") or {})
            if isinstance(raw.get("context_snapshot"), dict)
            else {},
            rule_refs=[str(x) for x in (raw.get("rule_refs") or [])],
            capability_health=dict(raw.get("capability_health") or {})
            if isinstance(raw.get("capability_health"), dict)
            else {},
            conviction_before=raw.get("conviction_before"),
            conviction_after=raw.get("conviction_after"),
            final_action=str(raw.get("final_action") or raw.get("action") or "ignore_event"),
            market_ref=str(raw.get("market_ref") or ""),
            condition_id=str(raw.get("condition_id") or ""),
            market_id=str(raw.get("market_id") or ""),
            slug=str(raw.get("slug") or ""),
            event_slug=str(raw.get("event_slug") or ""),
            market_url=(
                str(raw.get("market_url")).strip()
                if raw.get("market_url") not in (None, "")
                else None
            ),
            estimated_prob=raw.get("estimated_prob"),
            market_implied_prob=raw.get("market_implied_prob"),
            edge=raw.get("edge"),
            confidence=raw.get("confidence"),
            expected_value=raw.get("expected_value")
            if raw.get("expected_value") is not None
            else raw.get("ev_per_share"),
            ev_per_dollar=raw.get("ev_per_dollar"),
            side=str(raw.get("side") or "YES"),
            stake_usd=raw.get("stake_usd"),
            active_rule_ids=[str(x) for x in (raw.get("active_rule_ids") or [])],
            evidence=[e for e in evidence_raw if isinstance(e, dict)],
            tool_calls=[t for t in tool_calls_raw if isinstance(t, dict)],
            event_details=dict(event_details_raw)
            if isinstance(event_details_raw, dict)
            else {},
            reasoning_summary=str(raw.get("reasoning_summary") or ""),
            error=str(raw.get("error") or ""),
            created_at=str(raw.get("created_at") or ""),
            completed_at=raw.get("completed_at"),
            wake_duration_ms=raw.get("wake_duration_ms"),
            resource_usage=dict(raw.get("resource_usage") or {})
            if isinstance(raw.get("resource_usage"), dict)
            else {},
            attempt_id=str(raw.get("attempt_id") or ""),
            worker_generation=str(raw.get("worker_generation") or ""),
            error_class=str(raw.get("error_class") or ""),
            langsmith_trace_id=str(raw.get("langsmith_trace_id") or ""),
            execution_outcome=dict(raw.get("execution_outcome") or {}) if isinstance(raw.get("execution_outcome"), dict) else {},
        )

    def decision_record(self) -> DecisionRecord:
        supporting: list[str] = []
        contradicting: list[str] = []
        for item in self.evidence:
            eid = str(item.get("evidence_id") or "")
            polarity = str(item.get("polarity") or "")
            if not eid:
                continue
            if polarity == "supporting":
                supporting.append(eid)
            elif polarity == "contradicting":
                contradicting.append(eid)
        return DecisionRecord(
            decision_id=self.run_id,
            run_id=self.run_id,
            user_id=self.user_id,
            agent_id=self.agent_id,
            trigger_id=self.trigger_id,
            action=self.final_action,
            event_id=self.event_id,
            market_ref=self.market_ref,
            condition_id=self.condition_id,
            slug=self.slug,
            event_slug=self.event_slug,
            market_url=self.market_url,
            estimated_prob=self.estimated_prob,
            market_implied_prob=self.market_implied_prob,
            edge=self.edge,
            confidence=self.confidence,
            expected_value=self.expected_value,
            ev_per_dollar=self.ev_per_dollar,
            side=self.side,
            stake_usd=self.stake_usd,
            conviction_before=self.conviction_before,
            conviction_after=self.conviction_after,
            active_rule_ids=list(self.active_rule_ids),
            supporting_evidence_ids=supporting,
            contradicting_evidence_ids=contradicting,
            reasoning_summary=self.reasoning_summary,
            created_at=self.created_at,
        )

@dataclass
class RunPayload:
    """Sandbox → control-plane callback body (no DB credentials in sandbox)."""

    run: OrchestratorRun
    evidence: list[EvidenceRecord] = field(default_factory=list)
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    # ``decision`` is the primary (highest-confidence) entry; ``decisions`` holds
    # every entry the wake produced, since one wake may enter several markets.
    # Single-decision readers keep working off ``decision``.
    decision: DecisionRecord | None = None
    decisions: list[DecisionRecord] = field(default_factory=list)
    conviction: ConvictionSnapshot | None = None
    # A high-level execution request, paper or live. The control plane owns
    # every position write: a paper intent was already booked at commit through
    # /api/internal/trading/paper-intents and is only recorded here; a live one
    # is queued for the venue. The worker never supplies executable CLOB
    # parameters.
    execution_intent: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run": self.run.to_dict(),
            "evidence": [e.to_dict() for e in self.evidence],
            "tool_calls": [t.to_dict() for t in self.tool_calls],
            "decision": self.decision.to_dict() if self.decision else None,
            "decisions": [d.to_dict() for d in self.decisions],
            "conviction": self.conviction.to_dict() if self.conviction else None,
            "execution_intent": dict(self.execution_intent)
            if self.execution_intent is not None
            else None,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RunPayload":
        run_raw = raw.get("run") if isinstance(raw.get("run"), dict) else {}
        decision_raw = raw.get("decision")
        conviction_raw = raw.get("conviction")
        return cls(
            run=OrchestratorRun.from_dict(run_raw),
            evidence=[
                EvidenceRecord.from_dict(e)
                for e in (raw.get("evidence") or [])
                if isinstance(e, dict)
            ],
            tool_calls=[
                ToolCallRecord.from_dict(t)
                for t in (raw.get("tool_calls") or [])
                if isinstance(t, dict)
            ],
            decision=DecisionRecord.from_dict(decision_raw)
            if isinstance(decision_raw, dict)
            else None,
            decisions=[
                DecisionRecord.from_dict(d)
                for d in (raw.get("decisions") or [])
                if isinstance(d, dict)
            ],
            conviction=ConvictionSnapshot.from_dict(conviction_raw)
            if isinstance(conviction_raw, dict)
            else None,
            execution_intent=dict(raw["execution_intent"])
            if isinstance(raw.get("execution_intent"), dict)
            else None,
        )

#: How bad an execution outcome is, worst last. A run's overall status is derived
#: from every intent that executed for it, never from whichever wrote last.
EXECUTION_STATUSES = ("processed", "partially_rejected", "rejected")
_INTENT_OUTCOME_KEYS = ("status", "error", "rejections", "updated_at")


def merge_execution_outcome(existing: Any, new: dict[str, Any]) -> dict[str, Any]:
    """Fold one intent's execution outcome into the run's stored outcome.

    One wake can queue several intents under one ``run_id`` (the mid-wake book
    and resolution flushes, then the final one). Each is recorded under its own
    ``intents[intent_id]`` entry, so a later clean intent can never erase an
    earlier refusal, and recording the same intent twice is idempotent.

    The top-level ``status`` is ``rejected`` only when EVERY intent was refused;
    any mix of refusals and successes is ``partially_rejected``; ``error`` joins
    each distinct refusal. Rows stored before this merge held a single flat
    outcome; it is folded in under its own ``intent_id`` rather than dropped.
    """
    old = dict(existing) if isinstance(existing, dict) else {}
    intents: dict[str, dict[str, Any]] = {
        str(key): dict(value)
        for key, value in (old.get("intents") or {}).items()
        if isinstance(value, dict)
    }
    if not intents and old.get("intent_id"):
        intents[str(old["intent_id"])] = {k: old[k] for k in _INTENT_OUTCOME_KEYS if k in old}
    intent_id = str(new.get("intent_id") or "")
    intents[intent_id] = {k: new[k] for k in _INTENT_OUTCOME_KEYS if k in new}

    statuses = [str(entry.get("status") or "processed") for entry in intents.values()]
    if all(status == "rejected" for status in statuses):
        status = "rejected"
    elif any(status in ("rejected", "partially_rejected") for status in statuses):
        status = "partially_rejected"
    else:
        status = "processed"
    errors = dict.fromkeys(
        str(entry["error"]) for entry in intents.values() if entry.get("error")
    )
    rejections = [
        row for entry in intents.values() for row in (entry.get("rejections") or [])
    ]
    return {
        "intent_id": intent_id,
        "status": status,
        "error": "; ".join(errors),
        "rejections": rejections,
        "updated_at": str(new.get("updated_at") or now_iso()),
        "intents": intents,
    }

