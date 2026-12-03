"""DispatcherUpsertV1 / DispatcherRemoveV1 — control plane → dispatcher.

The control plane publishes these records atomically with its own state
change; the dispatcher consumes them into an in-memory read model. A full
snapshot replay rebuilds that memory after restart. The dispatcher never
reads the route store on the hot dispatch path (cleanup.md Phase 7).

cleanup.md Phase 1: contracts own only DTOs — no outbox or store clients.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from contracts.base import ContractsValidationError
from contracts.runtime.agent_snapshot import AgentSnapshotV1

VERSION = "DispatcherUpsertV1"
REMOVE_VERSION = "DispatcherRemoveV1"


@dataclass
class DispatcherUpsertV1:
    contract_version: str = VERSION
    dispatch_id: str = ""
    user_id: str = ""
    agent_id: str = ""
    trigger_id: str = ""
    provider_strategy_id: int = 0
    enabled: bool = True
    snapshot: AgentSnapshotV1 | None = None

    def validate(self) -> None:
        for required in ("dispatch_id", "user_id", "agent_id"):
            if not str(getattr(self, required) or "").strip():
                raise ContractsValidationError(
                    f"DispatcherUpsertV1: {required} is required"
                )
        if self.snapshot is None:
            raise ContractsValidationError("DispatcherUpsertV1: snapshot is required")
        self.snapshot.validate()

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "DispatcherUpsertV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", VERSION):
            raise ContractsValidationError(
                f"DispatcherUpsertV1: bad contract_version {raw.get('contract_version')!r}"
            )
        dto = cls(
            contract_version=VERSION,
            dispatch_id=str(raw.get("dispatch_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            trigger_id=str(raw.get("trigger_id") or ""),
            provider_strategy_id=int(raw.get("provider_strategy_id") or 0),
            enabled=bool(raw.get("enabled", True)),
            snapshot=AgentSnapshotV1.from_dict(raw.get("snapshot")),
        )
        dto.validate()
        return dto

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "dispatch_id": self.dispatch_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "trigger_id": self.trigger_id,
            "provider_strategy_id": int(self.provider_strategy_id),
            "enabled": bool(self.enabled),
            "snapshot": self.snapshot.to_dict() if self.snapshot is not None else None,
        }


REMOVE_REASONS = ("deleted", "paused", "unlinked")


@dataclass
class DispatcherRemoveV1:
    contract_version: str = REMOVE_VERSION
    dispatch_id: str = ""
    user_id: str = ""
    agent_id: str = ""
    reason: str = "deleted"
    detail: dict[str, Any] | None = None

    def validate(self) -> None:
        for required in ("dispatch_id", "user_id", "agent_id"):
            if not str(getattr(self, required) or "").strip():
                raise ContractsValidationError(
                    f"DispatcherRemoveV1: {required} is required"
                )
        if self.reason not in REMOVE_REASONS:
            raise ContractsValidationError(
                f"DispatcherRemoveV1: bad reason {self.reason!r}"
            )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "DispatcherRemoveV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", REMOVE_VERSION):
            raise ContractsValidationError(
                f"DispatcherRemoveV1: bad contract_version {raw.get('contract_version')!r}"
            )
        dto = cls(
            contract_version=REMOVE_VERSION,
            dispatch_id=str(raw.get("dispatch_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            reason=str(raw.get("reason") or "deleted"),
            detail=dict(raw["detail"]) if isinstance(raw.get("detail"), dict) else None,
        )
        dto.validate()
        return dto

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "dispatch_id": self.dispatch_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "reason": self.reason,
            "detail": dict(self.detail) if self.detail is not None else None,
        }
