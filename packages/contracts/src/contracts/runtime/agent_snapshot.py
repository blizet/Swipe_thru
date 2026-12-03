"""AgentSnapshotV1 — the wake-time agent view.

The snapshot is what a dispatcher or sandbox needs to admit and run one
agent without a control-plane read. It is a serializable DTO, not a mirror
of the registry row: it carries the active-status gate, the tool allowlist,
the slot limit, the trading mode, an optional position snapshot, and the
runtime configuration blob the wake loop consumes.

Owners:
- minted by the control plane (from the current durable agent config + book)
- consumed by the event dispatcher (DispatcherUpsertV1) and, embedded in
  WakeEnvelopeV1, by the sandbox runtime.

cleanup.md Phase 1: contracts own only DTOs — no stores, no clients.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from contracts.agent.config import (
    normalize_memory_temperature,
    normalize_memory_scope_hops,
    normalize_reasoning_effort,
    normalize_reasoning_guard,
)
from contracts.base import ContractsValidationError

VERSION = "AgentSnapshotV1"


@dataclass
class AgentSnapshotV1:
    contract_version: str = VERSION
    user_id: str = ""
    agent_id: str = ""
    agent_name: str = ""
    status: str = "active"          # active | paused | testing
    version: int = 1                # monotonic config version
    trading_mode: str = "paper"     # paper | live
    max_slots: int = 1
    allowed_tools: list[str] = field(default_factory=list)
    runtime_config: dict[str, Any] = field(default_factory=dict)
    open_positions: list[dict[str, Any]] = field(default_factory=list)
    capability_flags: dict[str, Any] = field(default_factory=dict)
    graphs: list[dict[str, Any]] = field(default_factory=list)
    llm_provider: str = ""
    model: str = ""
    user_prompt: str = ""
    scoring_policy: dict[str, Any] = field(default_factory=dict)
    trading_paused: bool = False
    billing_paused: bool = False
    pause_reason: str = ""
    user_graph_priority: int = 0
    runtime_generation: int = 0

    def validate(self) -> None:
        if not str(self.user_id or "").strip():
            raise ContractsValidationError("AgentSnapshotV1: user_id is required")
        if not str(self.agent_id or "").strip():
            raise ContractsValidationError("AgentSnapshotV1: agent_id is required")
        if self.status not in ("active", "paused", "testing"):
            raise ContractsValidationError(f"AgentSnapshotV1: bad status {self.status!r}")
        if self.trading_mode not in ("paper", "live"):
            raise ContractsValidationError(
                f"AgentSnapshotV1: bad trading_mode {self.trading_mode!r}"
            )
        if int(self.max_slots) < 1:
            raise ContractsValidationError("AgentSnapshotV1: max_slots must be >= 1")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "AgentSnapshotV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", VERSION):
            raise ContractsValidationError(
                f"AgentSnapshotV1: bad contract_version {raw.get('contract_version')!r}"
            )
        dto = cls(
            contract_version=VERSION,
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            agent_name=str(raw.get("agent_name") or ""),
            status=str(raw.get("status") or "active"),
            version=int(raw.get("version") or 1),
            trading_mode=str(raw.get("trading_mode") or "paper"),
            max_slots=int(raw.get("max_slots") or 1),
            allowed_tools=[str(t) for t in (raw.get("allowed_tools") or []) if str(t)],
            runtime_config=dict(raw.get("runtime_config") or {}),
            open_positions=[
                dict(p) for p in (raw.get("open_positions") or []) if isinstance(p, dict)
            ],
            capability_flags=dict(raw.get("capability_flags") or {}),
            graphs=[
                dict(g) for g in (raw.get("graphs") or []) if isinstance(g, dict)
            ],
            llm_provider=str(raw.get("llm_provider") or ""),
            model=str(raw.get("model") or ""),
            user_prompt=str(raw.get("user_prompt") or ""),
            scoring_policy=dict(raw.get("scoring_policy") or {}),
            trading_paused=bool(raw.get("trading_paused", False)),
            billing_paused=bool(raw.get("billing_paused", False)),
            pause_reason=str(raw.get("pause_reason") or ""),
            user_graph_priority=int(raw.get("user_graph_priority") or 0),
            runtime_generation=int(raw.get("runtime_generation") or 0),
        )
        dto.validate()
        return dto

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "status": self.status,
            "version": int(self.version),
            "trading_mode": self.trading_mode,
            "max_slots": int(self.max_slots),
            "allowed_tools": [str(t) for t in self.allowed_tools],
            "runtime_config": dict(self.runtime_config),
            "open_positions": [dict(p) for p in self.open_positions],
            "capability_flags": dict(self.capability_flags),
            "graphs": [dict(g) for g in self.graphs],
            "llm_provider": self.llm_provider,
            "model": self.model,
            "user_prompt": self.user_prompt,
            "scoring_policy": dict(self.scoring_policy),
            "trading_paused": bool(self.trading_paused),
            "billing_paused": bool(self.billing_paused),
            "pause_reason": self.pause_reason,
            "user_graph_priority": int(self.user_graph_priority),
            "runtime_generation": int(self.runtime_generation),
        }


def config_snapshot_from_mapping(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Sandbox-applied config dict from a persisted agent row or AgentConfig mapping.

    Shared by the control plane (from AgentConfig) and the dispatcher hydrate
    reader (from agent_configs JSON). Both must emit the same keys.
    """
    raw = dict(raw or {})
    graphs: list[dict[str, Any]] = []
    for item in raw.get("graphs") or []:
        if not isinstance(item, dict):
            continue
        gid = str(item.get("graph_id") or "").strip()
        if not gid:
            continue
        graphs.append(
            {
                "graph_id": gid,
                "priority": int(item.get("priority") or 0),
                "zep_user_id": str(item.get("zep_user_id") or "").strip(),
            }
        )
    scoring = raw.get("scoring_policy")
    return {
        "version": int(raw.get("updated_at") or raw.get("version") or 0),
        "agent_id": str(raw.get("agent_id") or ""),
        "user_id": str(raw.get("user_id") or ""),
        "name": str(raw.get("name") or ""),
        "user_prompt": str(raw.get("user_prompt") or ""),
        "llm_complexity": str(raw.get("llm_complexity") or ""),
        "llm_provider": str(raw.get("llm_provider") or ""),
        "model": str(raw.get("model") or ""),
        "threshold": raw.get("threshold"),
        "status": raw.get("status"),
        "trading_mode": raw.get("trading_mode"),
        "trading_paused": bool(raw.get("trading_paused", False)),
        "billing_paused": bool(raw.get("billing_paused", False)),
        "pause_reason": str(raw.get("pause_reason") or ""),
        "scoring_policy": dict(scoring) if isinstance(scoring, dict) else {},
        "tool_catalog": list(raw.get("tool_catalog") or []),
        "graphs": graphs,
        "user_graph_priority": raw.get("user_graph_priority"),
        "memory_scope_hops": normalize_memory_scope_hops(raw.get("memory_scope_hops")),
        "memory_temperature": normalize_memory_temperature(raw.get("memory_temperature")),
        "reasoning_guard": normalize_reasoning_guard(raw.get("reasoning_guard")),
        "reasoning_effort": normalize_reasoning_effort(raw.get("reasoning_effort")),
        "max_slots": int(raw.get("max_slots") or 0),
    }


def agent_snapshot_from_mapping(
    raw: Mapping[str, Any] | None,
    *,
    open_positions: list[dict[str, Any]] | None = None,
) -> AgentSnapshotV1:
    """Build AgentSnapshotV1 from persisted config JSON plus an optional book."""
    raw = dict(raw or {})
    runtime = config_snapshot_from_mapping(raw)
    status_raw = str(raw.get("status") or "active").strip().lower()
    if status_raw == "active":
        status = "active"
    elif status_raw == "testing":
        status = "testing"
    else:
        status = "paused"
    trading = str(raw.get("trading_mode") or "paper").strip().lower()
    dto = AgentSnapshotV1(
        user_id=str(raw.get("user_id") or ""),
        agent_id=str(raw.get("agent_id") or ""),
        agent_name=str(raw.get("name") or raw.get("agent_name") or ""),
        status=status,
        version=int(raw.get("updated_at") or raw.get("version") or 1),
        trading_mode="live" if trading == "live" else "paper",
        max_slots=max(1, int(raw.get("max_slots") or 1)),
        allowed_tools=[str(t) for t in (raw.get("tool_catalog") or []) if str(t)],
        runtime_config=runtime,
        open_positions=list(open_positions or []),
        graphs=list(runtime.get("graphs") or []),
        llm_provider=str(raw.get("llm_provider") or ""),
        model=str(raw.get("model") or ""),
        user_prompt=str(raw.get("user_prompt") or ""),
        scoring_policy=dict(runtime.get("scoring_policy") or {}),
        trading_paused=bool(raw.get("trading_paused", False)),
        billing_paused=bool(raw.get("billing_paused", False)),
        pause_reason=str(raw.get("pause_reason") or ""),
        user_graph_priority=int(raw.get("user_graph_priority") or 0),
        runtime_generation=int(raw.get("runtime_generation") or 0),
    )
    dto.validate()
    return dto
