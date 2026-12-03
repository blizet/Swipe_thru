"""Typed domain models for the orchestrator operational ledger."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from contracts.runtime.run import (
    DecisionRecord,
    EvidenceRecord,
    OrchestratorRun,
    new_id,
    now_iso,
)

TRIGGER_LIFECYCLES = ("draft", "active", "paused", "completed", "archived")


@dataclass
class TriggerAggregate:
    user_id: str
    trigger_id: str
    agent_id: str = ""
    newsliquid_strategy_id: int | None = None
    name: str = ""
    source_type: str = "news"
    enabled: bool = True
    lifecycle: str = "active"
    thesis_text: str = ""
    thesis_graph_id: str = ""
    entry_confidence_threshold: float = 0.65
    exit_confidence_threshold: float = 0.40
    entry_conviction_threshold: float = 0.60
    exit_conviction_threshold: float = 0.35
    valid_from: str | None = None
    invalid_from: str | None = None
    expires_at: str | None = None
    enabled_capabilities: list[str] = field(default_factory=list)
    version: int = 1
    raw_config: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_api_dict(self) -> dict[str, Any]:
        d = self.to_dict()
        d["lifecycle"] = self.lifecycle if self.lifecycle in TRIGGER_LIFECYCLES else "active"
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TriggerAggregate":
        nl_raw = raw.get("newsliquid_strategy_id")
        try:
            nl_id = int(nl_raw) if nl_raw not in (None, "") else None
        except (TypeError, ValueError):
            nl_id = None
        lifecycle = str(raw.get("lifecycle") or "").strip().lower()
        if lifecycle not in TRIGGER_LIFECYCLES:
            lifecycle = "active" if bool(raw.get("enabled", True)) else "paused"
        caps = raw.get("enabled_capabilities") or []
        if not isinstance(caps, list):
            caps = []
        return cls(
            user_id=str(raw.get("user_id") or ""),
            trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            newsliquid_strategy_id=nl_id,
            name=str(raw.get("name") or ""),
            source_type=str(raw.get("source_type") or "news"),
            enabled=bool(raw.get("enabled", True)),
            lifecycle=lifecycle,
            thesis_text=str(raw.get("thesis_text") or ""),
            thesis_graph_id=str(raw.get("thesis_graph_id") or ""),
            entry_confidence_threshold=float(
                raw.get("entry_confidence_threshold")
                if raw.get("entry_confidence_threshold") is not None
                else 0.65
            ),
            exit_confidence_threshold=float(
                raw.get("exit_confidence_threshold")
                if raw.get("exit_confidence_threshold") is not None
                else 0.40
            ),
            entry_conviction_threshold=float(
                raw.get("entry_conviction_threshold")
                if raw.get("entry_conviction_threshold") is not None
                else 0.60
            ),
            exit_conviction_threshold=float(
                raw.get("exit_conviction_threshold")
                if raw.get("exit_conviction_threshold") is not None
                else 0.35
            ),
            valid_from=raw.get("valid_from"),
            invalid_from=raw.get("invalid_from"),
            expires_at=raw.get("expires_at"),
            enabled_capabilities=[str(c) for c in caps if str(c).strip()],
            version=int(raw.get("version") or 1),
            raw_config=dict(raw.get("raw_config") or {})
            if isinstance(raw.get("raw_config"), dict)
            else {},
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )

    @property
    def is_active(self) -> bool:
        return self.lifecycle == "active" and self.enabled


@dataclass
class OrchestratorRule:
    rule_id: str
    user_id: str
    agent_id: str = ""
    trigger_id: str = ""
    scope: str = "trigger"
    rule_type: str = "preference"
    title: str = ""
    description: str = ""
    condition_json: dict[str, Any] = field(default_factory=dict)
    action_json: dict[str, Any] = field(default_factory=dict)
    target_ref: str = ""
    status: str = "active"
    created_at: str = ""
    valid_from: str | None = None
    invalid_from: str | None = None
    expires_at: str | None = None
    graph_node_id: str = ""
    version: int = 1
    updated_at: str = ""
    # Version-lineage / guardrail identity (immutable across supersessions except version).
    logical_key: str = ""
    supersedes_rule_id: str = ""
    governed_action: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize for ledger upsert.

        Always mirrors ``governed_action`` into ``action_json.action`` so older
        DBs without the dedicated column still retain the token.
        """
        payload = asdict(self)
        action_json = dict(payload.get("action_json") or {})
        governed = str(self.governed_action or action_json.get("action") or "").strip()
        if governed:
            action_json["action"] = governed
            action_json.setdefault("governed_action", governed)
        payload["action_json"] = action_json
        if governed:
            payload["governed_action"] = governed
        return payload

    def to_db_dict(self, *, include_lineage_columns: bool = True) -> dict[str, Any]:
        """Ledger row. When ``include_lineage_columns`` is False, omit columns
        that may be missing on older ``orchestrator_rules`` schemas."""
        payload = self.to_dict()
        if not include_lineage_columns:
            payload.pop("governed_action", None)
            payload.pop("logical_key", None)
            payload.pop("supersedes_rule_id", None)
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "OrchestratorRule":
        action_json = (
            dict(raw.get("action_json") or {})
            if isinstance(raw.get("action_json"), dict)
            else {}
        )
        governed = str(
            raw.get("governed_action")
            or action_json.get("action")
            or action_json.get("governed_action")
            or ""
        ).strip()
        return cls(
            rule_id=str(raw.get("rule_id") or new_id("rule")),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
            scope=str(raw.get("scope") or "trigger"),
            rule_type=str(raw.get("rule_type") or "preference"),
            title=str(raw.get("title") or ""),
            description=str(raw.get("description") or ""),
            condition_json=dict(raw.get("condition_json") or {})
            if isinstance(raw.get("condition_json"), dict)
            else {},
            action_json=action_json,
            target_ref=str(raw.get("target_ref") or ""),
            status=str(raw.get("status") or "active"),
            created_at=str(raw.get("created_at") or ""),
            valid_from=raw.get("valid_from"),
            invalid_from=raw.get("invalid_from"),
            expires_at=raw.get("expires_at"),
            graph_node_id=str(raw.get("graph_node_id") or ""),
            version=int(raw.get("version") or 1),
            updated_at=str(raw.get("updated_at") or ""),
            logical_key=str(raw.get("logical_key") or ""),
            supersedes_rule_id=str(raw.get("supersedes_rule_id") or ""),
            governed_action=governed,
        )


@dataclass
class PositionEvent:
    position_event_id: str
    position_id: str
    user_id: str
    agent_id: str
    event_type: str
    trigger_id: str = ""
    run_id: str = ""
    decision_id: str = ""
    price: float | None = None
    stake_usd: float | None = None
    conviction: float | None = None
    pnl_usd: float | None = None
    pnl_pct: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PositionEvent":
        return cls(
            position_event_id=str(raw.get("position_event_id") or new_id("pe")),
            position_id=str(raw.get("position_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            event_type=str(raw.get("event_type") or "marked"),
            trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
            run_id=str(raw.get("run_id") or ""),
            decision_id=str(raw.get("decision_id") or ""),
            price=raw.get("price"),
            stake_usd=raw.get("stake_usd"),
            conviction=raw.get("conviction"),
            pnl_usd=raw.get("pnl_usd"),
            pnl_pct=raw.get("pnl_pct"),
            detail=dict(raw.get("detail") or {})
            if isinstance(raw.get("detail"), dict)
            else {},
            created_at=str(raw.get("created_at") or ""),
        )


def evidence_records_from_run(raw: dict[str, Any]) -> list[EvidenceRecord]:
    run = OrchestratorRun.from_dict(raw)
    out: list[EvidenceRecord] = []
    for idx, item in enumerate(run.evidence):
        ev_dict = dict(item)
        ev_dict.setdefault("run_id", run.run_id)
        ev_dict.setdefault("user_id", run.user_id)
        ev_dict.setdefault("agent_id", run.agent_id)
        ev_dict.setdefault("trigger_id", run.trigger_id)
        ev_dict.setdefault("event_id", run.event_id)
        if not ev_dict.get("evidence_id"):
            ev_dict["evidence_id"] = f"{run.run_id}-ev-{idx}"
        if not ev_dict.get("created_at"):
            ev_dict["created_at"] = run.created_at
        out.append(EvidenceRecord.from_dict(ev_dict))
    return out


def decision_record_from_run(raw: dict[str, Any]) -> DecisionRecord:
    return OrchestratorRun.from_dict(raw).decision_record()


@dataclass
class TriggerState:
    user_id: str
    agent_id: str
    trigger_id: str
    lifecycle: str = "active"
    thesis_text: str = ""
    conviction: float | None = None
    confidence: float | None = None
    open_positions: int = 0
    closed_positions: int = 0
    realized_pnl_usd: float = 0.0
    unrealized_pnl_usd: float = 0.0
    wins: int = 0
    losses: int = 0
    last_run_id: str = ""
    last_decision_id: str = ""
    last_action: str = ""
    capability_health: dict[str, Any] = field(default_factory=dict)
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TriggerState":
        return cls(
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
            lifecycle=str(raw.get("lifecycle") or "active"),
            thesis_text=str(raw.get("thesis_text") or ""),
            conviction=raw.get("conviction"),
            confidence=raw.get("confidence"),
            open_positions=int(raw.get("open_positions") or 0),
            closed_positions=int(raw.get("closed_positions") or 0),
            realized_pnl_usd=float(raw.get("realized_pnl_usd") or 0.0),
            unrealized_pnl_usd=float(raw.get("unrealized_pnl_usd") or 0.0),
            wins=int(raw.get("wins") or 0),
            losses=int(raw.get("losses") or 0),
            last_run_id=str(raw.get("last_run_id") or ""),
            last_decision_id=str(raw.get("last_decision_id") or ""),
            last_action=str(raw.get("last_action") or ""),
            capability_health=dict(raw.get("capability_health") or {})
            if isinstance(raw.get("capability_health"), dict)
            else {},
            updated_at=str(raw.get("updated_at") or ""),
        )


def trigger_state_from_trigger_row(raw: dict[str, Any]) -> TriggerState:
    last_run_id = str(raw.get("last_run_id") or "")
    return TriggerState(
        user_id=str(raw.get("user_id") or ""),
        agent_id=str(raw.get("agent_id") or ""),
        trigger_id=str(raw.get("trigger_id") or raw.get("strategy_id") or ""),
        lifecycle=str(raw.get("lifecycle") or "active"),
        thesis_text=str(raw.get("thesis_text") or ""),
        conviction=raw.get("conviction"),
        confidence=raw.get("confidence"),
        open_positions=int(raw.get("open_positions") or 0),
        closed_positions=int(raw.get("closed_positions") or 0),
        realized_pnl_usd=float(raw.get("realized_pnl_usd") or 0.0),
        unrealized_pnl_usd=float(raw.get("unrealized_pnl_usd") or 0.0),
        wins=int(raw.get("wins") or 0),
        losses=int(raw.get("losses") or 0),
        last_run_id=last_run_id,
        last_decision_id=last_run_id,
        last_action=str(raw.get("last_action") or ""),
        capability_health=dict(raw.get("capability_health") or {})
        if isinstance(raw.get("capability_health"), dict)
        else {},
        updated_at=str(raw.get("updated_at") or ""),
    )


def trigger_state_rollup_patch(state: TriggerState) -> dict[str, Any]:
    return {
        "conviction": state.conviction,
        "confidence": state.confidence,
        "open_positions": state.open_positions,
        "closed_positions": state.closed_positions,
        "realized_pnl_usd": state.realized_pnl_usd,
        "unrealized_pnl_usd": state.unrealized_pnl_usd,
        "wins": state.wins,
        "losses": state.losses,
        "last_run_id": state.last_run_id,
        "last_action": state.last_action,
        "capability_health": state.capability_health,
        "updated_at": state.updated_at or now_iso(),
    }
