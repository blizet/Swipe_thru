"""Supabase + JSON ledger for orchestrator operational records."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any


from core import http_pool
from core.paths import data_dir
from contracts.runtime.run import (
    ConvictionSnapshot,
    DecisionRecord,
    EvidenceRecord,
    OrchestratorRun,
    RunPayload,
    ToolCallRecord,
    merge_execution_outcome,
    new_id,
    now_iso,
)
from persistence.domain import (
    OrchestratorRule,
    PositionEvent,
    TriggerAggregate,
    TriggerState,
    decision_record_from_run,
    evidence_records_from_run,
    trigger_state_from_trigger_row,
    trigger_state_rollup_patch,
)

logger = logging.getLogger(__name__)


class LedgerRowNotMatched(ValueError):
    """A conditional ledger write matched no row."""


_DATA_DIR = data_dir("orchestrator_ledger")

# UI / Overview paths must not pull multi-MB JSON blobs (context_snapshot,
# evidence, tool_calls) — that triggers Postgres statement timeouts (57014).
#: A run the rejected-events panel can show: the agent skipped the event or
#: avoided its market, or the run itself ended ``ignored``. ``list_runs(
#: rejected_only=True)`` applies this before any limit, in both ledgers.
REJECTED_ACTIONS = ("ignore_event", "avoid_market")
REJECTED_STATUS = "ignored"

RUNS_UI_SELECT = (
    "run_id,user_id,agent_id,trigger_id,event_id,kind,source,status,utc_now,"
    "thesis_snapshot,conviction_before,conviction_after,action,market_ref,"
    "condition_id,market_id,slug,event_slug,market_url,estimated_prob,"
    "market_implied_prob,edge,confidence,expected_value,ev_per_dollar,side,"
    "stake_usd,active_rule_ids,event_details,reasoning_summary,error,"
    "created_at,completed_at,wake_duration_ms,execution_outcome"
)

# Full-run reads embed the Phase 1 child tables in one PostgREST round trip.
# Legacy jsonb columns may still be present during dual-write; `_normalize_run_row`
# prefers non-empty child-table payloads and falls back to the jsonb columns.
RUN_EMBED_SELECT = (
    "*,"
    "orchestrator_evidence(*),"
    "orchestrator_tool_calls(*),"
    "orchestrator_run_traces(*),"
    "orchestrator_run_rules(rule_id)"
)

_RULE_LINEAGE_COLUMNS = ("governed_action", "logical_key", "supersedes_rule_id")


def _as_relation_list(value: Any) -> list[dict[str, Any]]:
    """Normalize a PostgREST embed (object, list, or null) into a list of dicts."""
    if value is None:
        return []
    if isinstance(value, list):
        return [r for r in value if isinstance(r, dict)]
    if isinstance(value, dict):
        return [value]
    return []


def _strip_seq(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k != "seq"}


def _price_run_tools(run: OrchestratorRun) -> OrchestratorRun:
    """Fill missing per-tool CP so the trace does not render a blank debit."""
    from billing.meter import attach_tool_call_cp_list

    calls = run.tool_calls or []
    if calls:
        run.tool_calls = attach_tool_call_cp_list(calls)
    return run


def _normalize_run_row(row: dict[str, Any]) -> dict[str, Any]:
    """Reassemble an ``OrchestratorRun.from_dict`` input from embedded children.

    Prefers Phase 1 child tables when they carry rows; otherwise leaves the
    legacy jsonb columns (``evidence`` / ``tool_calls`` / ``context_snapshot`` /
    ``rule_refs`` / ``active_rule_ids``) untouched so dual-write burn-in and
    pre-backfill rows keep working.
    """
    out = dict(row)

    evidence_rows = _as_relation_list(out.pop("orchestrator_evidence", None))
    if evidence_rows:
        evidence_rows.sort(key=lambda r: int(r.get("seq") or 0))
        out["evidence"] = [_strip_seq(r) for r in evidence_rows]

    tool_rows = _as_relation_list(out.pop("orchestrator_tool_calls", None))
    if tool_rows:
        from billing.meter import attach_tool_call_cp_list

        tool_rows.sort(key=lambda r: int(r.get("seq") or 0))
        out["tool_calls"] = attach_tool_call_cp_list(
            [_strip_seq(r) for r in tool_rows]
        )
    elif isinstance(out.get("tool_calls"), list):
        from billing.meter import attach_tool_call_cp_list

        out["tool_calls"] = attach_tool_call_cp_list(out["tool_calls"])

    traces = out.pop("orchestrator_run_traces", None)
    if traces is not None:
        trace_list = _as_relation_list(traces)
        if trace_list:
            snap = trace_list[0].get("context_snapshot")
            if isinstance(snap, dict):
                out["context_snapshot"] = snap

    rule_rows = _as_relation_list(out.pop("orchestrator_run_rules", None))
    if rule_rows:
        rule_ids = [
            str(r.get("rule_id") or "").strip()
            for r in rule_rows
            if str(r.get("rule_id") or "").strip()
        ]
        # Keep insertion order; both fields are the same list today.
        out["rule_refs"] = list(rule_ids)
        out["active_rule_ids"] = list(rule_ids)

    out.pop("orchestrator_decisions", None)
    return out


def _decision_row_from_record(
    decision: DecisionRecord,
    *,
    run: OrchestratorRun,
    is_primary: bool,
) -> dict[str, Any]:
    return {
        "decision_id": decision.decision_id or run.run_id,
        "run_id": run.run_id,
        "user_id": decision.user_id or run.user_id,
        "agent_id": decision.agent_id or run.agent_id,
        "trigger_id": decision.trigger_id or run.trigger_id,
        "event_id": decision.event_id or run.event_id,
        "action": decision.action or run.final_action or "ignore_event",
        "market_ref": decision.market_ref or "",
        "condition_id": decision.condition_id or "",
        "slug": decision.slug or "",
        "event_slug": decision.event_slug or "",
        "market_url": decision.market_url,
        "title": decision.title or "",
        "estimated_prob": decision.estimated_prob,
        "market_implied_prob": decision.market_implied_prob,
        "edge": decision.edge,
        "confidence": decision.confidence,
        "expected_value": decision.expected_value,
        "ev_per_dollar": decision.ev_per_dollar,
        "side": decision.side or "YES",
        "stake_usd": decision.stake_usd,
        "conviction_before": decision.conviction_before
        if decision.conviction_before is not None
        else run.conviction_before,
        "conviction_after": decision.conviction_after
        if decision.conviction_after is not None
        else run.conviction_after,
        "reasoning_summary": decision.reasoning_summary or run.reasoning_summary or "",
        "position_id": decision.position_id or "",
        "is_primary": is_primary,
        "created_at": decision.created_at or run.completed_at or run.created_at,
    }


def _supabase_config() -> tuple[str, str] | None:
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not url or not key:
        return None
    return url, key


#: Bypass env proxies — system HTTP(S)_PROXY can 403 Supabase from local/dev.
#: One keep-alive pool for the process: the ledger is on every page read and
#: every wake, and a client per request meant a TLS handshake per request.
_ledger_pool = http_pool.Pool(trust_env=False, timeout=20.0)


def _httpx_client(**kwargs: Any) -> Any:
    """``with _httpx_client() as client:`` on the shared pool (left open on exit)."""
    return _ledger_pool.session(timeout=kwargs.get("timeout", 20.0))


def _run_row_from_payload(payload: RunPayload) -> dict[str, Any]:
    run = payload.run
    if payload.decision:
        run.market_ref = payload.decision.market_ref or run.market_ref
        run.condition_id = payload.decision.condition_id or run.condition_id
        run.estimated_prob = payload.decision.estimated_prob
        run.market_implied_prob = payload.decision.market_implied_prob
        run.active_rule_ids = list(payload.decision.active_rule_ids or [])
        if payload.decision.reasoning_summary:
            run.reasoning_summary = payload.decision.reasoning_summary
    from billing.meter import attach_tool_call_cp_list

    run.evidence = [e.to_dict() for e in payload.evidence]
    run.tool_calls = attach_tool_call_cp_list(
        [t.to_dict() for t in payload.tool_calls]
    )
    return run.to_dict()


def _resource_usage_column_is_unavailable(exc: BaseException) -> bool:
    """Whether an older Supabase schema rejected the optional CPU field.

    The CPU-accounting migration is additive.  A rolling deploy must not turn
    completed agent wakes into missing run records while a control plane is
    still on the previous schema, so callers retry once without that optional
    field and retain every business record.
    """
    message = str(exc).lower()
    return "resource_usage" in message and (
        "pgrst204" in message
        or "42703" in message
        or "does not exist" in message
        or "could not find" in message
    )


class ChildWriteError(RuntimeError):
    """A run row is stored but some of its child rows are not.

    Raised so the persist route answers 5xx and the worker re-delivers; the
    re-delivery of the same run fills the gaps (every child write is an upsert
    on a stable id), so the run and its children converge.
    """


#: Run columns added after the base schema. A database that has not applied
#: the migration yet rejects them; the write is retried without them rather
#: than losing the run.
_OPTIONAL_RUN_COLUMNS = (
    "resource_usage",
    "attempt_id",
    "worker_generation",
    "error_class",
    "execution_outcome",
)


def _optional_run_column_is_unavailable(exc: BaseException) -> bool:
    message = str(exc)
    return any(name in message for name in _OPTIONAL_RUN_COLUMNS) and (
        "column" in message.lower() or "PGRST204" in message
    )


def _execution_outcome_column_is_unavailable(exc: BaseException) -> bool:
    """Whether a read failed because ``orchestrator_runs.execution_outcome`` is not migrated.

    Same rolling-deploy rule as the other optional run columns: the control plane
    may deploy before the migration runs, and a UI read must not 400 for it.
    """
    message = str(exc).lower()
    return "execution_outcome" in message and (
        "column" in message or "pgrst" in message or "42703" in message
    )


def _without_optional_run_columns(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _OPTIONAL_RUN_COLUMNS}


def _without_resource_usage(row: dict[str, Any]) -> dict[str, Any]:
    fallback = dict(row)
    fallback.pop("resource_usage", None)
    return fallback


def _memory_search_column_is_unavailable(exc: BaseException) -> bool:
    """Whether an older schema rejected the optional memory-search field.

    Same rolling-deploy rule as ``resource_usage``: the trace detail is
    optional, the tool-call row is not.
    """
    message = str(exc).lower()
    return "memory_search" in message and (
        "pgrst204" in message
        or "42703" in message
        or "does not exist" in message
        or "could not find" in message
    )


def _without_memory_search(row: dict[str, Any]) -> dict[str, Any]:
    fallback = dict(row)
    fallback.pop("memory_search", None)
    return fallback


def _conviction_from_run_row(row: dict[str, Any]) -> ConvictionSnapshot | None:
    conviction = row.get("conviction_after")
    if conviction is None:
        return None
    run_id = str(row.get("run_id") or "")
    return ConvictionSnapshot(
        snapshot_id=run_id or new_id("conv"),
        user_id=str(row.get("user_id") or ""),
        agent_id=str(row.get("agent_id") or ""),
        trigger_id=str(row.get("trigger_id") or ""),
        conviction=float(conviction),
        run_id=run_id,
        event_id=str(row.get("event_id") or ""),
        estimated_prob=row.get("estimated_prob"),
        market_implied_prob=row.get("market_implied_prob"),
        created_at=str(row.get("created_at") or ""),
    )


def _conviction_from_trigger_row(row: dict[str, Any]) -> ConvictionSnapshot | None:
    conviction = row.get("conviction")
    if conviction is None:
        return None
    trigger_id = str(row.get("trigger_id") or "")
    last_run_id = str(row.get("last_run_id") or "")
    return ConvictionSnapshot(
        snapshot_id=last_run_id or f"{trigger_id}-conv",
        user_id=str(row.get("user_id") or ""),
        agent_id=str(row.get("agent_id") or ""),
        trigger_id=trigger_id,
        conviction=float(conviction),
        run_id=last_run_id,
        confidence=row.get("confidence"),
        created_at=str(row.get("updated_at") or ""),
    )


class JsonFileLedger:
    def update_run_execution(
        self, user_id: str, agent_id: str, run_id: str, outcome: dict
    ) -> dict:
        """Record one intent's outcome on its run; returns the run's merged outcome.

        Raises ``ValueError`` when the run is not stored (yet), so the caller
        retries instead of treating a lost write as recorded.
        """
        with self._lock:
            rows = self._read("runs")
            for row in rows:
                if (
                    row.get("run_id") == run_id
                    and row.get("user_id") == user_id
                    and row.get("agent_id") == agent_id
                ):
                    merged = merge_execution_outcome(row.get("execution_outcome"), outcome)
                    row["execution_outcome"] = merged
                    self._write("runs", rows)
                    return merged
        raise ValueError("execution outcome has no matching run")

    def __init__(self, root: Path = _DATA_DIR) -> None:
        self._root = root
        self._lock = threading.RLock()
        self._root.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path:
        return self._root / f"{name}.json"

    def _read(self, name: str) -> list[dict[str, Any]]:
        path = self._path(name)
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("ledger read %s failed: %s", name, exc)
            return []
        return [r for r in (raw if isinstance(raw, list) else []) if isinstance(r, dict)]

    def _write(self, name: str, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self._root.mkdir(parents=True, exist_ok=True)
            self._path(name).write_text(
                json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    def upsert_trigger(self, trigger: TriggerAggregate) -> TriggerAggregate:
        trigger.updated_at = now_iso()
        trigger.created_at = trigger.created_at or trigger.updated_at
        rows = [
            r
            for r in self._read("triggers")
            if str(r.get("trigger_id")) != trigger.trigger_id
        ]
        rows.append(trigger.to_dict())
        self._write("triggers", rows)
        return trigger

    def get_trigger(self, trigger_id: str) -> TriggerAggregate | None:
        sid = str(trigger_id or "").strip()
        for row in self._read("triggers"):
            if str(row.get("trigger_id")) == sid:
                return TriggerAggregate.from_dict(row)
        return None

    def list_triggers(
        self, user_id: str, *, agent_id: str = "", lifecycle: str = ""
    ) -> list[TriggerAggregate]:
        out: list[TriggerAggregate] = []
        for row in self._read("triggers"):
            if str(row.get("user_id")) != user_id:
                continue
            if agent_id and str(row.get("agent_id") or "") != agent_id:
                continue
            if lifecycle and str(row.get("lifecycle") or "") != lifecycle:
                continue
            out.append(TriggerAggregate.from_dict(row))
        return out

    def upsert_rule(self, rule: OrchestratorRule) -> OrchestratorRule:
        rule.updated_at = now_iso()
        rule.created_at = rule.created_at or rule.updated_at
        if not rule.rule_id:
            rule.rule_id = new_id("rule")
        rows = [r for r in self._read("rules") if str(r.get("rule_id")) != rule.rule_id]
        rows.append(rule.to_dict())
        self._write("rules", rows)
        return rule

    def list_rules(
        self,
        user_id: str,
        *,
        agent_id: str = "",
        trigger_id: str = "",
        status: str = "active",
    ) -> list[OrchestratorRule]:
        out: list[OrchestratorRule] = []
        for row in self._read("rules"):
            if str(row.get("user_id")) != user_id:
                continue
            if agent_id and str(row.get("agent_id") or "") not in {"", agent_id}:
                continue
            if trigger_id and str(row.get("trigger_id") or "") not in {"", trigger_id}:
                continue
            if status and str(row.get("status") or "") != status:
                continue
            out.append(OrchestratorRule.from_dict(row))
        return out

    def get_rule(self, rule_id: str) -> OrchestratorRule | None:
        rid = str(rule_id or "").strip()
        for row in self._read("rules"):
            if str(row.get("rule_id")) == rid:
                return OrchestratorRule.from_dict(row)
        return None

    def get_latest_conviction(self, trigger_id: str) -> ConvictionSnapshot | None:
        rows = [
            _conviction_from_run_row(r)
            for r in self._read("runs")
            if str(r.get("trigger_id")) == trigger_id and r.get("conviction_after") is not None
        ]
        rows = [r for r in rows if r is not None]
        if rows:
            rows.sort(key=lambda c: c.created_at or "", reverse=True)
            return rows[0]
        for row in self._read("triggers"):
            if str(row.get("trigger_id")) == trigger_id:
                return _conviction_from_trigger_row(row)
        for row in self._read("conviction"):
            if str(row.get("trigger_id")) == trigger_id:
                return ConvictionSnapshot.from_dict(row)
        return None

    def get_run_by_event(self, trigger_id: str, event_id: str) -> OrchestratorRun | None:
        for row in self._read("runs"):
            if (
                str(row.get("trigger_id")) == trigger_id
                and str(row.get("event_id")) == event_id
            ):
                return _price_run_tools(OrchestratorRun.from_dict(row))
        return None

    def get_runs_existing(self, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        """Restart-requeue check: which of these (trigger_id, event_id) pairs
        already have a persisted run. See ``main.py::_requeue_reloaded_envelopes``
        — a sandbox restart must never re-run an event whose decision already
        committed."""
        wanted = {(t, e) for t, e in pairs if e}
        if not wanted:
            return set()
        found: set[tuple[str, str]] = set()
        for row in self._read("runs"):
            key = (str(row.get("trigger_id") or ""), str(row.get("event_id") or ""))
            if key in wanted:
                found.add(key)
        return found

    def get_run_by_id(
        self, user_id: str, agent_id: str, run_id: str
    ) -> OrchestratorRun | None:
        rid = str(run_id or "").strip()
        for row in self._read("runs"):
            if (
                str(row.get("run_id") or "") == rid
                and str(row.get("user_id") or "") == user_id
                and str(row.get("agent_id") or "") == agent_id
            ):
                return _price_run_tools(OrchestratorRun.from_dict(row))
        return None

    def persist_run_payload(self, payload: RunPayload) -> OrchestratorRun:
        existing = self.get_run_by_event(payload.run.trigger_id, payload.run.event_id)
        if existing is not None:
            return existing

        run = payload.run
        run.created_at = run.created_at or now_iso()
        run.completed_at = run.completed_at or now_iso()
        if payload.decision:
            run.final_action = payload.decision.action or run.final_action
        runs = self._read("runs")
        runs.append(_run_row_from_payload(payload))
        self._write("runs", runs)

        self._refresh_trigger_state(payload)
        return run

    def update_run_event_details(
        self, run_id: str, event_details: dict[str, Any]
    ) -> None:
        rid = str(run_id or "").strip()
        if not rid:
            return
        details = dict(event_details) if isinstance(event_details, dict) else {}
        rows = self._read("runs")
        changed = False
        for row in rows:
            if str(row.get("run_id") or "") == rid:
                row["event_details"] = details
                changed = True
                break
        if changed:
            self._write("runs", rows)

    def _refresh_trigger_state(self, payload: RunPayload) -> None:
        run = payload.run
        state = self.get_trigger_state(run.user_id, run.agent_id, run.trigger_id) or TriggerState(
            user_id=run.user_id,
            agent_id=run.agent_id,
            trigger_id=run.trigger_id,
        )
        state.conviction = run.conviction_after
        state.last_run_id = run.run_id
        state.last_action = run.final_action
        state.capability_health = dict(run.capability_health or {})
        if payload.decision:
            state.last_decision_id = payload.decision.decision_id
        if payload.conviction and payload.conviction.confidence is not None:
            state.confidence = payload.conviction.confidence
        state.updated_at = now_iso()
        self.upsert_trigger_state(state)

    def list_runs(
        self,
        user_id: str,
        *,
        agent_id: str = "",
        trigger_id: str = "",
        limit: int | None = 50,
        offset: int = 0,
        slim: bool = False,
        rejected_only: bool = False,
    ) -> list[OrchestratorRun]:
        _ = slim  # JSON ledger already in-memory; no blob cost to avoid
        start = max(0, int(offset or 0))
        rows = [
            OrchestratorRun.from_dict(r)
            for r in self._read("runs")
            if str(r.get("user_id")) == user_id
            and (not agent_id or str(r.get("agent_id")) == agent_id)
            and (not trigger_id or str(r.get("trigger_id")) == trigger_id)
        ]
        if rejected_only:
            # Before the sort and the limit, as the database does: a limit that
            # applied first would count wake runs that are never shown.
            rows = [
                r
                for r in rows
                if str(r.final_action or "").strip().lower() in REJECTED_ACTIONS
                or str(r.status or "").strip().lower() == REJECTED_STATUS
                or r.execution_outcome.get("status") == "rejected"
            ]
        rows.sort(key=lambda r: r.created_at or "", reverse=True)
        if limit is None:
            return rows[start:]
        return rows[start : start + max(0, int(limit))]

    def first_run_created_at_by_trigger(self, user_id: str) -> dict[str, str]:
        """Earliest run timestamp per trigger for this user."""
        out: dict[str, str] = {}
        for raw in self._read("runs"):
            if str(raw.get("user_id") or "") != user_id:
                continue
            tid = str(raw.get("trigger_id") or "").strip()
            ts = str(raw.get("created_at") or raw.get("utc_now") or "").strip()
            if not tid or not ts:
                continue
            prev = out.get(tid)
            if prev is None or ts < prev:
                out[tid] = ts
        return out

    def list_evidence(
        self,
        *,
        run_id: str = "",
        trigger_id: str = "",
        run_ids: list[str] | None = None,
        limit: int = 100,
    ) -> list[EvidenceRecord]:
        wanted = {str(x) for x in (run_ids or []) if str(x).strip()}
        if run_id:
            wanted.add(str(run_id))
        rows: list[EvidenceRecord] = []
        for raw in self._read("runs"):
            rid = str(raw.get("run_id") or "")
            if wanted and rid not in wanted:
                continue
            if trigger_id and str(raw.get("trigger_id")) != trigger_id:
                continue
            rows.extend(evidence_records_from_run(raw))
        if not rows:
            rows = [
                EvidenceRecord.from_dict(r)
                for r in self._read("evidence")
                if (not wanted or str(r.get("run_id")) in wanted)
                and (not trigger_id or str(r.get("trigger_id")) == trigger_id)
            ]
        rows.sort(key=lambda e: e.created_at or "", reverse=True)
        return rows[:limit]

    def list_decisions(
        self,
        user_id: str,
        *,
        agent_id: str = "",
        trigger_id: str = "",
        limit: int = 50,
    ) -> list[DecisionRecord]:
        rows = [
            decision_record_from_run(r)
            for r in self._read("runs")
            if str(r.get("user_id")) == user_id
            and (not agent_id or str(r.get("agent_id")) == agent_id)
            and (not trigger_id or str(r.get("trigger_id")) == trigger_id)
        ]
        if not rows:
            rows = [
                DecisionRecord.from_dict(r)
                for r in self._read("decisions")
                if str(r.get("user_id")) == user_id
                and (not agent_id or str(r.get("agent_id")) == agent_id)
                and (not trigger_id or str(r.get("trigger_id")) == trigger_id)
            ]
        rows.sort(key=lambda d: d.created_at or "", reverse=True)
        return rows[:limit]

    def list_position_events(
        self, *, position_id: str = "", trigger_id: str = "", limit: int = 100
    ) -> list[PositionEvent]:
        rows = [
            PositionEvent.from_dict(r)
            for r in self._read("position_events")
            if (not position_id or str(r.get("position_id")) == position_id)
            and (not trigger_id or str(r.get("trigger_id")) == trigger_id)
        ]
        rows.sort(key=lambda p: p.created_at or "")
        return rows[:limit]

    def get_trigger_state(
        self, user_id: str, agent_id: str, trigger_id: str
    ) -> TriggerState | None:
        for row in self._read("triggers"):
            if (
                str(row.get("user_id")) == user_id
                and str(row.get("agent_id")) == agent_id
                and str(row.get("trigger_id")) == trigger_id
            ):
                return trigger_state_from_trigger_row(row)
        for row in self._read("trigger_state"):
            if (
                str(row.get("user_id")) == user_id
                and str(row.get("agent_id")) == agent_id
                and str(row.get("trigger_id")) == trigger_id
            ):
                return TriggerState.from_dict(row)
        return None

    def list_trigger_states(
        self, user_id: str, *, agent_id: str = ""
    ) -> list[TriggerState]:
        states = [
            trigger_state_from_trigger_row(r)
            for r in self._read("triggers")
            if str(r.get("user_id")) == user_id
            and (not agent_id or str(r.get("agent_id")) == agent_id)
        ]
        if states:
            return states
        return [
            TriggerState.from_dict(r)
            for r in self._read("trigger_state")
            if str(r.get("user_id")) == user_id
            and (not agent_id or str(r.get("agent_id")) == agent_id)
        ]

    def upsert_trigger_state(self, state: TriggerState) -> TriggerState:
        state.updated_at = now_iso()
        patch = trigger_state_rollup_patch(state)
        rows = self._read("triggers")
        found = False
        for row in rows:
            if str(row.get("trigger_id")) == state.trigger_id:
                row.update(patch)
                found = True
                break
        if found:
            self._write("triggers", rows)
            return state

        legacy = [
            r
            for r in self._read("trigger_state")
            if not (
                str(r.get("user_id")) == state.user_id
                and str(r.get("agent_id")) == state.agent_id
                and str(r.get("trigger_id")) == state.trigger_id
            )
        ]
        legacy.append(state.to_dict())
        self._write("trigger_state", legacy)
        return state


def _sanitize_ledger_row(row: dict[str, Any]) -> dict[str, Any]:
    """Drop empty timestamp strings so PostgREST uses column defaults.

    ``EvidenceRecord.to_dict()`` (and similar) emit ``created_at=""`` /
    ``observed_at=""`` when unset. Postgres rejects ``''`` for timestamptz,
    which previously caused silent evidence insert skips.
    """
    clean: dict[str, Any] = {}
    for key, value in row.items():
        if value == "" and (key.endswith("_at") or key in {"utc_now"}):
            continue
        clean[key] = value
    return clean


def _batches_by_columns(
    rows: Iterable[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Split rows so every POST carries one column set.

    PostgREST rejects a bulk write whose objects do not all have the same keys
    (PGRST102 "All object keys must match"), and ``_sanitize_ledger_row`` makes
    that happen: it drops an empty ``created_at`` so the column default applies,
    and a wake's tool trail mixes calls that carry a start time with calls that
    do not. One mixed run failed the whole tool-call write, answered 502 on
    every redelivery, and left the run's trace without its tool calls.
    Grouping keeps the column defaults the sanitizer exists to reach.
    """
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(tuple(sorted(row)), []).append(row)
    return list(groups.values())


class SupabaseLedger:
    def update_run_execution(
        self, user_id: str, agent_id: str, run_id: str, outcome: dict
    ) -> dict:
        """Record one intent's outcome on its run; returns the run's merged outcome.

        Scoped to the owning user and agent, merged with what other intents of the
        same wake already recorded, and raises ``ValueError`` when no such run is
        stored yet. Compare the stored JSON in the PATCH as well as the ownership
        fields: a concurrent writer makes the condition fail, so we re-read and
        merge its outcome rather than overwrite it. This also works across replicas.
        """
        scope = {"run_id": run_id, "user_id": user_id, "agent_id": agent_id}
        for _ in range(8):
            rows = self._get(
                "orchestrator_runs",
                {**{k: f"eq.{v}" for k, v in scope.items()}, "select": "execution_outcome", "limit": "1"},
            )
            if not rows:
                raise ValueError("execution outcome has no matching run")
            previous = rows[0]["execution_outcome"]
            merged = merge_execution_outcome(previous, outcome)
            try:
                self._patch(
                    "orchestrator_runs",
                    {**scope, "execution_outcome": json.dumps(previous, separators=(",", ":"))},
                    {"execution_outcome": merged},
                    require_match=True,
                )
            except LedgerRowNotMatched:
                continue
            return merged
        raise RuntimeError("execution outcome changed during eight consecutive update attempts")

    def __init__(self, base_url: str, service_key: str) -> None:
        self._base = base_url.rstrip("/")
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        }

    def _url(self, table: str) -> str:
        return f"{self._base}/rest/v1/{table}"

    def _get(self, table: str, params: dict[str, str]) -> list[dict[str, Any]]:
        with _httpx_client() as client:
            res = client.get(self._url(table), headers=self._headers, params=params)
        if res.status_code >= 400:
            raise RuntimeError(f"ledger get {table} failed: {res.status_code} {res.text[:300]}")
        rows = res.json() or []
        return [r for r in rows if isinstance(r, dict)]

    def _get_all(self, table: str, params: dict[str, str]) -> list[dict[str, Any]]:
        """Return every matching row, paging past Supabase's response limit."""
        page_size = 1_000
        offset = max(0, int(params.get("offset") or 0))
        rows: list[dict[str, Any]] = []
        while True:
            page = self._get(
                table,
                {
                    **params,
                    "limit": str(page_size),
                    "offset": str(offset),
                },
            )
            rows.extend(page)
            if len(page) < page_size:
                return rows
            offset += page_size

    def _upsert(
        self, table: str, row: dict[str, Any], *, on_conflict: str
    ) -> dict[str, Any]:
        payload = _sanitize_ledger_row(row)
        with _httpx_client() as client:
            res = client.post(
                self._url(table),
                headers={
                    **self._headers,
                    "Prefer": "resolution=merge-duplicates,return=representation",
                },
                params={"on_conflict": on_conflict},
                json=payload,
            )
        if res.status_code >= 400:
            raise RuntimeError(
                f"ledger upsert {table} failed: {res.status_code} {res.text[:300]}"
            )
        data = res.json()
        if isinstance(data, list) and data:
            return data[0]
        return payload

    def _upsert_tool_calls(self, rows: list[dict[str, Any]]) -> None:
        """Write tool-call rows, dropping each optional column an older schema
        rejects (one per retry, as PostgREST names them) instead of the rows."""
        optional = [
            ("resource_usage", _resource_usage_column_is_unavailable, _without_resource_usage),
            ("memory_search", _memory_search_column_is_unavailable, _without_memory_search),
        ]
        while True:
            try:
                self._upsert_many("orchestrator_tool_calls", rows, on_conflict="tool_call_id")
                return
            except Exception as exc:  # noqa: BLE001 — re-raised unless a column explains it
                match = next((o for o in optional if o[1](exc)), None)
                if match is None:
                    raise
                optional.remove(match)
                logger.warning(
                    "orchestrator_tool_calls.%s is not migrated; retrying the "
                    "tool-call write without it",
                    match[0],
                )
                rows = [match[2](row) for row in rows]

    def _upsert_many(
        self, table: str, rows: list[dict[str, Any]], *, on_conflict: str
    ) -> None:
        if not rows:
            return
        with _httpx_client() as client:
            for batch in _batches_by_columns(_sanitize_ledger_row(r) for r in rows):
                res = client.post(
                    self._url(table),
                    headers={
                        **self._headers,
                        "Prefer": "resolution=merge-duplicates,return=minimal",
                    },
                    params={"on_conflict": on_conflict},
                    json=batch,
                )
                if res.status_code >= 400:
                    raise RuntimeError(
                        f"ledger upsert_many {table} failed: {res.status_code} {res.text[:300]}"
                    )

    def _fetch_runs_embedded(self, params: dict[str, str]) -> list[dict[str, Any]]:
        """Fetch runs with Phase 1 children embedded; fall back to bare select=*."""
        embed_params = {**params, "select": RUN_EMBED_SELECT}
        try:
            return [_normalize_run_row(r) for r in self._get("orchestrator_runs", embed_params)]
        except RuntimeError as exc:
            text = str(exc)
            if "PGRST" not in text and "orchestrator_" not in text:
                raise
            logger.warning(
                "orchestrator_runs embed unavailable (%s); falling back to select=*",
                text[:200],
            )
            bare = {**params, "select": "*"}
            return self._get("orchestrator_runs", bare)

    def _insert(
        self, table: str, row: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Insert a row. Returns ``(row, inserted)``.

        On a duplicate/409, returns the losing payload with ``inserted=False``
        so callers can re-fetch the winning row instead of applying side effects
        from the loser.
        """
        payload = _sanitize_ledger_row(row)
        with _httpx_client() as client:
            res = client.post(
                self._url(table),
                headers=self._headers,
                json=payload,
            )
        if res.status_code == 409 or (
            res.status_code >= 400 and "duplicate" in (res.text or "").lower()
        ):
            return payload, False
        if res.status_code >= 400:
            raise RuntimeError(
                f"ledger insert {table} failed: {res.status_code} {res.text[:300]}"
            )
        data = res.json()
        if isinstance(data, list) and data:
            return data[0], True
        return payload, True

    def _patch(
        self,
        table: str,
        filters: dict[str, str],
        row: dict[str, Any],
        *,
        require_match: bool = False,
    ) -> dict[str, Any]:
        payload = _sanitize_ledger_row(row)
        params = {key: f"eq.{value}" for key, value in filters.items()}
        with _httpx_client() as client:
            res = client.patch(
                self._url(table),
                headers={
                    **self._headers,
                    "Prefer": "return=representation",
                },
                params=params,
                json=payload,
            )
        if res.status_code >= 400:
            raise RuntimeError(
                f"ledger patch {table} failed: {res.status_code} {res.text[:300]}"
            )
        data = res.json()
        if isinstance(data, list) and data:
            return data[0]
        if require_match:
            raise LedgerRowNotMatched(f"ledger patch {table} matched no row")
        return payload

    def upsert_trigger(self, trigger: TriggerAggregate) -> TriggerAggregate:
        trigger.updated_at = now_iso()
        trigger.created_at = trigger.created_at or trigger.updated_at
        row = trigger.to_dict()
        saved = self._upsert("triggers", row, on_conflict="trigger_id")
        return TriggerAggregate.from_dict(saved)

    def get_trigger(self, trigger_id: str) -> TriggerAggregate | None:
        rows = self._get(
            "triggers",
            {"trigger_id": f"eq.{trigger_id}", "select": "*", "limit": "1"},
        )
        return TriggerAggregate.from_dict(rows[0]) if rows else None

    def list_triggers(
        self, user_id: str, *, agent_id: str = "", lifecycle: str = ""
    ) -> list[TriggerAggregate]:
        params: dict[str, str] = {
            "user_id": f"eq.{user_id}",
            "select": "*",
            "order": "updated_at.desc",
        }
        if agent_id:
            params["agent_id"] = f"eq.{agent_id}"
        if lifecycle:
            params["lifecycle"] = f"eq.{lifecycle}"
        return [TriggerAggregate.from_dict(r) for r in self._get("triggers", params)]

    def upsert_rule(self, rule: OrchestratorRule) -> OrchestratorRule:
        rule.updated_at = now_iso()
        rule.created_at = rule.created_at or rule.updated_at
        if not rule.rule_id:
            rule.rule_id = new_id("rule")
        try:
            saved = self._upsert(
                "orchestrator_rules",
                rule.to_db_dict(include_lineage_columns=True),
                on_conflict="rule_id",
            )
        except RuntimeError as exc:
            # Older DBs lack governed_action / logical_key / supersedes_rule_id.
            text = str(exc)
            if "PGRST204" not in text and "governed_action" not in text and "logical_key" not in text:
                raise
            logger.warning(
                "orchestrator_rules upsert retry without lineage columns: %s",
                text[:200],
            )
            saved = self._upsert(
                "orchestrator_rules",
                rule.to_db_dict(include_lineage_columns=False),
                on_conflict="rule_id",
            )
        return OrchestratorRule.from_dict(saved)

    def list_rules(
        self,
        user_id: str,
        *,
        agent_id: str = "",
        trigger_id: str = "",
        status: str = "active",
    ) -> list[OrchestratorRule]:
        params: dict[str, str] = {
            "user_id": f"eq.{user_id}",
            "select": "*",
            "order": "updated_at.desc",
        }
        if status:
            params["status"] = f"eq.{status}"
        if agent_id:
            params["or"] = f"(agent_id.eq.{agent_id},agent_id.eq.)"
        rows = self._get("orchestrator_rules", params)
        out: list[OrchestratorRule] = []
        for row in rows:
            rule = OrchestratorRule.from_dict(row)
            if trigger_id and rule.trigger_id not in {"", trigger_id}:
                continue
            if agent_id and rule.agent_id not in {"", agent_id}:
                continue
            out.append(rule)
        return out

    def get_latest_conviction(self, trigger_id: str) -> ConvictionSnapshot | None:
        rows = self._get(
            "orchestrator_runs",
            {
                "trigger_id": f"eq.{trigger_id}",
                "conviction_after": "not.is.null",
                "select": (
                    "run_id,user_id,agent_id,trigger_id,event_id,conviction_after,"
                    "estimated_prob,market_implied_prob,created_at"
                ),
                "order": "created_at.desc",
                "limit": "1",
            },
        )
        if rows:
            snap = _conviction_from_run_row(rows[0])
            if snap is not None:
                return snap
        strat_rows = self._get(
            "triggers",
            {
                "trigger_id": f"eq.{trigger_id}",
                "select": (
                    "trigger_id,user_id,agent_id,conviction,confidence,"
                    "last_run_id,updated_at"
                ),
                "limit": "1",
            },
        )
        return _conviction_from_trigger_row(strat_rows[0]) if strat_rows else None

    def get_run_by_event(self, trigger_id: str, event_id: str) -> OrchestratorRun | None:
        rows = self._fetch_runs_embedded(
            {
                "trigger_id": f"eq.{trigger_id}",
                "event_id": f"eq.{event_id}",
                "limit": "1",
            }
        )
        return OrchestratorRun.from_dict(rows[0]) if rows else None

    def get_runs_existing(self, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        """Restart-requeue check: which of these (trigger_id, event_id) pairs
        already have a persisted run. One query regardless of how many pairs —
        pre-filtered by event_id (cheap, indexed), then exact-matched in
        Python against the full composite key so this stays correct even
        though event_id alone is not guaranteed globally unique. Deliberately
        the bare (unembedded) columns only — no evidence/decision blobs,
        this only needs to answer yes/no."""
        wanted = {(t, e) for t, e in pairs if e}
        if not wanted:
            return set()
        event_ids = sorted({e for _, e in wanted})
        rows = self._get_all(
            "orchestrator_runs",
            {
                "event_id": f"in.({','.join(event_ids)})",
                "select": "trigger_id,event_id",
            },
        )
        found: set[tuple[str, str]] = set()
        for row in rows:
            key = (str(row.get("trigger_id") or ""), str(row.get("event_id") or ""))
            if key in wanted:
                found.add(key)
        return found

    def get_run_by_id(
        self, user_id: str, agent_id: str, run_id: str
    ) -> OrchestratorRun | None:
        rows = self._fetch_runs_embedded(
            {
                "run_id": f"eq.{run_id}",
                "user_id": f"eq.{user_id}",
                "agent_id": f"eq.{agent_id}",
                "limit": "1",
            }
        )
        return _price_run_tools(OrchestratorRun.from_dict(rows[0])) if rows else None

    def _persist_run_children(self, payload: RunPayload, run: OrchestratorRun) -> None:
        """Dual-write Phase 1 child tables after a successful orchestrator_runs insert.

        Every table is attempted; any failure (an HTTP error, or a transport
        error, which is not a ``RuntimeError`` and used to escape and skip the
        rest) is collected and raised as ``ChildWriteError`` at the end. All
        writes are upserts on stable ids, so the re-delivery that follows is
        safe to repeat.
        """
        failures: list[str] = []
        decisions: list[DecisionRecord] = []
        seen: set[str] = set()
        primary = payload.decision
        if primary is not None:
            decisions.append(primary)
            seen.add(primary.decision_id or run.run_id)
        for decision in payload.decisions:
            key = decision.decision_id or ""
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            decisions.append(decision)
        if not decisions:
            decisions = [run.decision_record()]

        primary_id = (
            (primary.decision_id or run.run_id) if primary is not None else decisions[0].decision_id
        )
        # Non-primary first so the unique partial index on is_primary never
        # briefly sees two primaries during a multi-decision upsert.
        ordered = sorted(
            decisions,
            key=lambda d: 0 if (d.decision_id or run.run_id) != primary_id else 1,
        )
        for decision in ordered:
            did = decision.decision_id or run.run_id
            try:
                self._upsert(
                    "orchestrator_decisions",
                    _decision_row_from_record(
                        decision, run=run, is_primary=(did == primary_id)
                    ),
                    on_conflict="decision_id",
                )
            except Exception as exc:  # noqa: BLE001
                failures.append("orchestrator_decisions")
                logger.warning("orchestrator_decisions dual-write failed: %s", str(exc)[:200])

        evidence_rows: list[dict[str, Any]] = []
        for seq, evidence in enumerate(payload.evidence):
            row = evidence.to_dict()
            row["run_id"] = row.get("run_id") or run.run_id
            row["user_id"] = row.get("user_id") or run.user_id
            row["agent_id"] = row.get("agent_id") or run.agent_id
            row["trigger_id"] = row.get("trigger_id") or run.trigger_id
            row["event_id"] = row.get("event_id") or run.event_id
            row["seq"] = seq
            if not row.get("evidence_id"):
                row["evidence_id"] = f"{run.run_id}-ev-{seq}"
            evidence_rows.append(row)
        try:
            self._upsert_many(
                "orchestrator_evidence", evidence_rows, on_conflict="evidence_id"
            )
        except Exception as exc:  # noqa: BLE001
            failures.append("orchestrator_evidence")
            logger.warning("orchestrator_evidence dual-write failed: %s", str(exc)[:200])

        from billing.meter import attach_tool_call_cp

        tool_rows: list[dict[str, Any]] = []
        for seq, tool_call in enumerate(payload.tool_calls):
            row = attach_tool_call_cp(tool_call.to_dict())
            row["run_id"] = row.get("run_id") or run.run_id
            row["user_id"] = row.get("user_id") or run.user_id
            row["agent_id"] = row.get("agent_id") or run.agent_id
            row["trigger_id"] = row.get("trigger_id") or run.trigger_id
            row["seq"] = seq
            if not row.get("tool_call_id"):
                row["tool_call_id"] = f"{run.run_id}-tc-{seq}"
            tool_rows.append(row)
        try:
            self._upsert_tool_calls(tool_rows)
        except Exception as exc:  # noqa: BLE001
            failures.append("orchestrator_tool_calls")
            logger.warning("orchestrator_tool_calls dual-write failed: %s", str(exc)[:200])

        rule_ids = list(
            dict.fromkeys(
                [
                    *[str(x).strip() for x in (run.rule_refs or []) if str(x).strip()],
                    *[
                        str(x).strip()
                        for x in (run.active_rule_ids or [])
                        if str(x).strip()
                    ],
                ]
            )
        )
        for rule_id in rule_ids:
            try:
                self._upsert(
                    "orchestrator_run_rules",
                    {"run_id": run.run_id, "rule_id": rule_id},
                    on_conflict="run_id,rule_id",
                )
            except RuntimeError as exc:
                # FK to orchestrator_rules — skip stale/missing rule ids.
                logger.warning(
                    "orchestrator_run_rules dual-write skipped rule_id=%s: %s",
                    rule_id,
                    str(exc)[:160],
                )

        try:
            self._upsert(
                "orchestrator_run_traces",
                {
                    "run_id": run.run_id,
                    "context_snapshot": run.context_snapshot
                    if isinstance(run.context_snapshot, dict)
                    else {},
                },
                on_conflict="run_id",
            )
        except Exception as exc:  # noqa: BLE001
            failures.append("orchestrator_run_traces")
            logger.warning("orchestrator_run_traces dual-write failed: %s", str(exc)[:200])
        if failures:
            raise ChildWriteError(
                f"run {run.run_id} stored without: {', '.join(sorted(set(failures)))}"
            )

    def persist_run_payload(self, payload: RunPayload) -> OrchestratorRun:
        existing = self.get_run_by_event(payload.run.trigger_id, payload.run.event_id)
        if existing is not None:
            if existing.run_id == payload.run.run_id:
                # A re-delivery of this very run: the worker retries until the
                # control plane acknowledges, so fill whatever child rows an
                # earlier attempt failed to write. Returning early here meant a
                # gap could never be repaired.
                self._persist_run_children(payload, existing)
            return existing

        run = payload.run
        run.created_at = run.created_at or now_iso()
        run.completed_at = run.completed_at or now_iso()
        if payload.decision:
            run.final_action = payload.decision.action or run.final_action
        run_row = run.to_db_dict(
            evidence=payload.evidence,
            tool_calls=payload.tool_calls,
            decision=payload.decision,
        )
        try:
            saved, inserted = self._insert("orchestrator_runs", run_row)
        except RuntimeError as exc:
            if not _optional_run_column_is_unavailable(exc):
                raise
            logger.warning(
                "orchestrator_runs optional columns are not migrated; retrying "
                "the run write without them"
            )
            saved, inserted = self._insert(
                "orchestrator_runs", _without_optional_run_columns(run_row)
            )
        if not inserted:
            # Another writer won the (trigger_id, event_id) race. Re-fetch the
            # winning row and skip upsert_trigger_state with our losing payload
            # (wrong run_id / conviction).
            winner = self.get_run_by_event(run.trigger_id, run.event_id)
            if winner is not None:
                return winner
            # Race window: winner not visible yet. Return our payload shape
            # without patching trigger state.
            logger.warning(
                "orchestrator_runs insert 409 but winning row not found "
                "trigger_id=%s event_id=%s",
                run.trigger_id,
                run.event_id,
            )
            return OrchestratorRun.from_dict(saved)

        run = OrchestratorRun.from_dict(saved)

        state = self.get_trigger_state(run.user_id, run.agent_id, run.trigger_id) or TriggerState(
            user_id=run.user_id,
            agent_id=run.agent_id,
            trigger_id=run.trigger_id,
        )
        state.conviction = run.conviction_after
        state.last_run_id = run.run_id
        state.last_action = run.final_action
        state.capability_health = dict(run.capability_health or {})
        if payload.decision:
            state.last_decision_id = payload.decision.decision_id or run.run_id
        if payload.conviction and payload.conviction.confidence is not None:
            state.confidence = payload.conviction.confidence
        self.upsert_trigger_state(state)
        # Last: a child failure raises ChildWriteError, and the re-delivery it
        # provokes takes the existing-run path above, which writes only
        # children -- so trigger state must already be done.
        self._persist_run_children(payload, run)
        return run

    def update_run_event_details(
        self, run_id: str, event_details: dict[str, Any]
    ) -> None:
        rid = str(run_id or "").strip()
        if not rid:
            return
        details = dict(event_details) if isinstance(event_details, dict) else {}
        self._patch(
            "orchestrator_runs",
            {"run_id": rid},
            {"event_details": details},
        )

    def list_runs(
        self,
        user_id: str,
        *,
        agent_id: str = "",
        trigger_id: str = "",
        limit: int | None = 50,
        offset: int = 0,
        slim: bool = False,
        rejected_only: bool = False,
    ) -> list[OrchestratorRun]:
        """``rejected_only`` keeps just the runs the rejected-events panel can
        show (``ignore_event`` / ``avoid_market`` / status ``ignored``) so the
        database drops the rest. It narrows the read; callers still apply their
        own predicate, which is the authority on what counts as rejected."""
        def build(with_outcome: bool) -> dict[str, str]:
            select = "*"
            if slim:
                select = RUNS_UI_SELECT
                if not with_outcome:
                    select = ",".join(
                        c for c in select.split(",") if c != "execution_outcome"
                    )
            params: dict[str, str] = {
                "user_id": f"eq.{user_id}",
                "select": select,
                "order": "created_at.desc",
            }
            if rejected_only:
                clauses = [
                    f"action.in.({','.join(REJECTED_ACTIONS)})",
                    f"status.eq.{REJECTED_STATUS}",
                ]
                if with_outcome:
                    # Only a run whose every intent was refused is rejected; one
                    # that partly executed is an entered run with a warning.
                    clauses.append("execution_outcome->>status.eq.rejected")
                params["or"] = f"({','.join(clauses)})"
            if agent_id:
                params["agent_id"] = f"eq.{agent_id}"
            if trigger_id:
                params["trigger_id"] = f"eq.{trigger_id}"
            start = max(0, int(offset or 0))
            if start:
                params["offset"] = str(start)
            if limit is not None:
                params["limit"] = str(max(0, int(limit)))
            return params

        def fetch(params: dict[str, str]) -> list[dict[str, Any]]:
            if limit is not None:
                return self._get("orchestrator_runs", params)
            return self._get_all("orchestrator_runs", params)

        try:
            rows = fetch(build(True))
        except RuntimeError as exc:
            if not _execution_outcome_column_is_unavailable(exc):
                raise
            logger.warning(
                "orchestrator_runs.execution_outcome is not migrated; reading runs "
                "without it"
            )
            rows = fetch(build(False))
        return [OrchestratorRun.from_dict(r) for r in rows]

    def first_run_created_at_by_trigger(self, user_id: str) -> dict[str, str]:
        """Earliest run timestamp per trigger for this user."""
        rows = self._get(
            "orchestrator_runs",
            {
                "user_id": f"eq.{user_id}",
                "select": "trigger_id,created_at,utc_now",
                "order": "created_at.asc",
                "limit": "2000",
            },
        )
        out: dict[str, str] = {}
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            tid = str(raw.get("trigger_id") or "").strip()
            ts = str(raw.get("created_at") or raw.get("utc_now") or "").strip()
            if not tid or not ts or tid in out:
                continue
            out[tid] = ts
        return out

    def list_evidence(
        self,
        *,
        run_id: str = "",
        trigger_id: str = "",
        run_ids: list[str] | None = None,
        limit: int = 100,
    ) -> list[EvidenceRecord]:
        params: dict[str, str] = {
            "select": "*",
            "order": "created_at.desc",
            "limit": str(max(0, int(limit))),
        }
        ids = [str(x).strip() for x in (run_ids or []) if str(x).strip()]
        if run_id and str(run_id).strip() not in ids:
            ids.append(str(run_id).strip())
        if len(ids) == 1:
            params["run_id"] = f"eq.{ids[0]}"
        elif len(ids) > 1:
            params["run_id"] = f"in.({','.join(ids)})"
        if trigger_id:
            params["trigger_id"] = f"eq.{trigger_id}"
        try:
            rows = self._get("orchestrator_evidence", params)
            return [EvidenceRecord.from_dict(r) for r in rows][:limit]
        except RuntimeError as exc:
            text = str(exc)
            if "PGRST" not in text and "orchestrator_evidence" not in text:
                raise
            logger.warning(
                "orchestrator_evidence unavailable (%s); falling back to runs.evidence",
                text[:200],
            )
            legacy_params: dict[str, str] = {
                "select": "run_id,user_id,agent_id,trigger_id,event_id,evidence,created_at",
                "order": "created_at.desc",
                "limit": str(limit),
            }
            if len(ids) == 1:
                legacy_params["run_id"] = f"eq.{ids[0]}"
            elif len(ids) > 1:
                legacy_params["run_id"] = f"in.({','.join(ids)})"
            if trigger_id:
                legacy_params["trigger_id"] = f"eq.{trigger_id}"
            out: list[EvidenceRecord] = []
            for row in self._get("orchestrator_runs", legacy_params):
                out.extend(evidence_records_from_run(row))
            out.sort(key=lambda e: e.created_at or "", reverse=True)
            return out[:limit]

    def list_decisions(
        self,
        user_id: str,
        *,
        agent_id: str = "",
        trigger_id: str = "",
        limit: int = 50,
    ) -> list[DecisionRecord]:
        params: dict[str, str] = {
            "user_id": f"eq.{user_id}",
            "select": "*",
            "order": "created_at.desc",
            "limit": str(max(0, int(limit))),
        }
        if agent_id:
            params["agent_id"] = f"eq.{agent_id}"
        if trigger_id:
            params["trigger_id"] = f"eq.{trigger_id}"
        try:
            decision_rows = self._get("orchestrator_decisions", params)
        except RuntimeError as exc:
            text = str(exc)
            if "PGRST" not in text and "orchestrator_decisions" not in text:
                raise
            logger.warning(
                "orchestrator_decisions unavailable (%s); falling back to runs",
                text[:200],
            )
            legacy = {
                "user_id": f"eq.{user_id}",
                "select": "*",
                "order": "created_at.desc",
                "limit": str(limit),
            }
            if agent_id:
                legacy["agent_id"] = f"eq.{agent_id}"
            if trigger_id:
                legacy["trigger_id"] = f"eq.{trigger_id}"
            return [
                decision_record_from_run(r)
                for r in self._get("orchestrator_runs", legacy)
            ]

        if not decision_rows:
            return []

        run_ids = list(
            dict.fromkeys(
                str(r.get("run_id") or "").strip()
                for r in decision_rows
                if str(r.get("run_id") or "").strip()
            )
        )
        supporting: dict[str, list[str]] = {rid: [] for rid in run_ids}
        contradicting: dict[str, list[str]] = {rid: [] for rid in run_ids}
        active_rules: dict[str, list[str]] = {rid: [] for rid in run_ids}

        if run_ids:
            evidence_params: dict[str, str] = {
                "select": "evidence_id,run_id,polarity",
                "order": "seq.asc",
                "limit": str(max(500, len(run_ids) * 50)),
            }
            if len(run_ids) == 1:
                evidence_params["run_id"] = f"eq.{run_ids[0]}"
            else:
                evidence_params["run_id"] = f"in.({','.join(run_ids)})"
            try:
                for ev in self._get("orchestrator_evidence", evidence_params):
                    rid = str(ev.get("run_id") or "")
                    eid = str(ev.get("evidence_id") or "")
                    polarity = str(ev.get("polarity") or "")
                    if not rid or not eid or rid not in supporting:
                        continue
                    if polarity == "supporting":
                        supporting[rid].append(eid)
                    elif polarity == "contradicting":
                        contradicting[rid].append(eid)
            except RuntimeError as exc:
                logger.warning(
                    "orchestrator_evidence lookup for decisions failed: %s",
                    str(exc)[:200],
                )

            rules_params: dict[str, str] = {
                "select": "run_id,rule_id",
                "limit": str(max(200, len(run_ids) * 20)),
            }
            if len(run_ids) == 1:
                rules_params["run_id"] = f"eq.{run_ids[0]}"
            else:
                rules_params["run_id"] = f"in.({','.join(run_ids)})"
            try:
                for link in self._get("orchestrator_run_rules", rules_params):
                    rid = str(link.get("run_id") or "")
                    rule_id = str(link.get("rule_id") or "").strip()
                    if rid in active_rules and rule_id:
                        active_rules[rid].append(rule_id)
            except RuntimeError as exc:
                logger.warning(
                    "orchestrator_run_rules lookup for decisions failed: %s",
                    str(exc)[:200],
                )

        out: list[DecisionRecord] = []
        for row in decision_rows:
            rid = str(row.get("run_id") or "")
            raw = dict(row)
            raw["active_rule_ids"] = list(active_rules.get(rid) or [])
            raw["supporting_evidence_ids"] = list(supporting.get(rid) or [])
            raw["contradicting_evidence_ids"] = list(contradicting.get(rid) or [])
            out.append(DecisionRecord.from_dict(raw))
        return out

    def list_position_events(
        self, *, position_id: str = "", trigger_id: str = "", limit: int = 100
    ) -> list[PositionEvent]:
        return []

    def get_trigger_state(
        self, user_id: str, agent_id: str, trigger_id: str
    ) -> TriggerState | None:
        rows = self._get(
            "triggers",
            {
                "user_id": f"eq.{user_id}",
                "agent_id": f"eq.{agent_id}",
                "trigger_id": f"eq.{trigger_id}",
                "select": "*",
                "limit": "1",
            },
        )
        return trigger_state_from_trigger_row(rows[0]) if rows else None

    def list_trigger_states(
        self, user_id: str, *, agent_id: str = ""
    ) -> list[TriggerState]:
        params: dict[str, str] = {
            "user_id": f"eq.{user_id}",
            "select": "*",
            "order": "updated_at.desc",
        }
        if agent_id:
            params["agent_id"] = f"eq.{agent_id}"
        return [trigger_state_from_trigger_row(r) for r in self._get("triggers", params)]

    def upsert_trigger_state(self, state: TriggerState) -> TriggerState:
        state.updated_at = now_iso()
        saved = self._patch(
            "triggers",
            {"trigger_id": state.trigger_id},
            trigger_state_rollup_patch(state),
        )
        return trigger_state_from_trigger_row(saved)


_ledger: JsonFileLedger | SupabaseLedger | None = None
_ledger_lock = threading.Lock()


def _sandbox_ledger_mode() -> bool:
    """True when this process is an agent sandbox (runs persist via CP).

    ``AGENT_ID`` used to count as evidence here. No sandbox is provisioned
    with one any more -- a pool VM serves many agents -- so it could only ever
    fire in a stray local shell.
    """
    return bool(
        (os.getenv("UNIFIED_MCP_URL") or "").strip()
        or (os.getenv("CONTROL_PLANE_URL") or "").strip()
    )


def _default_ledger() -> JsonFileLedger | SupabaseLedger:
    cfg = _supabase_config()
    if cfg is None:
        if _sandbox_ledger_mode():
            logger.debug(
                "sandbox mode: local ledger empty; runs persist via control plane"
            )
        else:
            logger.info("No Supabase credentials; using JSON orchestrator ledger")
        return JsonFileLedger()
    store = SupabaseLedger(cfg[0], cfg[1])
    try:
        with _httpx_client(timeout=10.0) as client:
            res = client.get(
                f"{cfg[0]}/rest/v1/orchestrator_runs",
                headers={
                    "apikey": cfg[1],
                    "Authorization": f"Bearer {cfg[1]}",
                },
                params={"select": "run_id", "limit": "1"},
            )
        if res.status_code < 400:
            logger.info("Using Supabase orchestrator_runs ledger")
            return store
        # Only fall back when the table is clearly missing; keep Supabase otherwise
        # so transient proxy/network blips do not strand the UI on an empty JSON file.
        if res.status_code in {404, 406}:
            logger.warning(
                "orchestrator_runs unavailable (HTTP %s); using JSON ledger until migration applied",
                res.status_code,
            )
            return JsonFileLedger()
        logger.warning(
            "orchestrator_runs probe HTTP %s — still using Supabase ledger",
            res.status_code,
        )
        return store
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "ledger probe failed (%s); using Supabase ledger anyway", exc
        )
        return store


def get_ledger() -> JsonFileLedger | SupabaseLedger:
    global _ledger
    ledger = _ledger
    if ledger is not None:
        return ledger
    # The first call probes the table over the network. Without the lock every
    # thread that races to it (a fan-out of reads on a cold process) probes too.
    with _ledger_lock:
        if _ledger is None:
            _ledger = _default_ledger()
        return _ledger


def reset_ledger_for_tests() -> None:
    global _ledger
    _ledger = None


def persist_run_payload(payload: RunPayload) -> OrchestratorRun:
    """Control-plane entry point for sandbox run callbacks.

    Bills only the run this call inserted. A re-delivered or re-run event
    (same trigger and event, fresh ``run_id``) returns the canonical earlier
    run; charging the payload under its fresh id billed the same wake twice,
    because ``cp_usage`` de-duplicates on ``run_id`` alone.
    """
    run = get_ledger().persist_run_payload(payload)
    if run.run_id != payload.run.run_id:
        return run
    try:
        from billing.meter import charge_completed_run

        charge_completed_run(payload)
    except Exception as exc:  # noqa: BLE001 - metering must not fail persistence
        logger.warning("CP run metering failed: %s", exc)
    return run


def get_runs_existing(pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """Control-plane entry point for a sandbox's restart-requeue check."""
    return get_ledger().get_runs_existing(pairs)


def update_run_event_details(run_id: str, event_details: dict[str, Any]) -> None:
    """Patch display fields on an existing orchestrator run row."""
    get_ledger().update_run_event_details(run_id, event_details)
