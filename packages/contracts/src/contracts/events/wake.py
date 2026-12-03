"""WakeEnvelopeV1, WakeCompletedV1, UsageReportedV1.

- WakeEnvelopeV1: dispatcher → sandbox. Immutable everything-a-wake-needs
  payload: the vendor event, the agent snapshot, a dispatch id and expiry.
- WakeCompletedV1 / UsageReportedV1: sandbox → dispatcher / control plane.

cleanup.md Phase 1: contracts own only DTOs — no delivery or ledger clients.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from contracts.base import ContractsValidationError
from contracts.runtime.agent_snapshot import AgentSnapshotV1

VERSION = "WakeEnvelopeV1"
COMPLETED_VERSION = "WakeCompletedV1"
USAGE_VERSION = "UsageReportedV1"


@dataclass
class WakeEnvelopeV1:
    contract_version: str = VERSION
    dispatch_id: str = ""               # unique per dispatch attempt
    event_id: str = ""                  # vendor event identity
    trigger_id: str = ""
    user_id: str = ""
    agent_id: str = ""
    provider_strategy_id: int = 0
    headline: str = ""
    summary: str = ""
    source_url: str = ""
    received_at: str = ""
    expires_at: str = ""
    capability_token: str = ""
    snapshot: AgentSnapshotV1 | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        for required in (
            "dispatch_id", "event_id", "trigger_id", "user_id", "agent_id",
        ):
            if not str(getattr(self, required) or "").strip():
                raise ContractsValidationError(f"WakeEnvelopeV1: {required} is required")
        if self.snapshot is None:
            raise ContractsValidationError("WakeEnvelopeV1: snapshot is required")
        self.snapshot.validate()
        if not str(self.capability_token or "").strip():
            raise ContractsValidationError("WakeEnvelopeV1: capability_token is required")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "WakeEnvelopeV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", VERSION):
            raise ContractsValidationError(
                f"WakeEnvelopeV1: bad contract_version {raw.get('contract_version')!r}"
            )
        dto = cls(
            contract_version=VERSION,
            dispatch_id=str(raw.get("dispatch_id") or ""),
            event_id=str(raw.get("event_id") or ""),
            trigger_id=str(raw.get("trigger_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            provider_strategy_id=int(raw.get("provider_strategy_id") or 0),
            headline=str(raw.get("headline") or ""),
            summary=str(raw.get("summary") or ""),
            source_url=str(raw.get("source_url") or ""),
            received_at=str(raw.get("received_at") or ""),
            expires_at=str(raw.get("expires_at") or ""),
            capability_token=str(raw.get("capability_token") or ""),
            snapshot=AgentSnapshotV1.from_dict(raw.get("snapshot")),
            extra=dict(raw.get("extra") or {}),
        )
        dto.validate()
        return dto

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "dispatch_id": self.dispatch_id,
            "event_id": self.event_id,
            "trigger_id": self.trigger_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "provider_strategy_id": int(self.provider_strategy_id),
            "headline": self.headline,
            "summary": self.summary,
            "source_url": self.source_url,
            "received_at": self.received_at,
            "expires_at": self.expires_at,
            "capability_token": self.capability_token,
            "snapshot": self.snapshot.to_dict() if self.snapshot is not None else None,
            "extra": dict(self.extra),
        }


COMPLETION_STATUSES = ("completed", "failed")


@dataclass
class WakeCompletedV1:
    contract_version: str = COMPLETED_VERSION
    dispatch_id: str = ""
    event_id: str = ""
    user_id: str = ""
    agent_id: str = ""
    run_id: str = ""
    status: str = "completed"
    error: str = ""
    usage: "UsageReportedV1 | None" = None

    def validate(self) -> None:
        for required in ("dispatch_id", "event_id", "user_id", "agent_id", "run_id"):
            if not str(getattr(self, required) or "").strip():
                raise ContractsValidationError(
                    f"WakeCompletedV1: {required} is required"
                )
        if self.status not in COMPLETION_STATUSES:
            raise ContractsValidationError(
                f"WakeCompletedV1: bad status {self.status!r}"
            )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "WakeCompletedV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", COMPLETED_VERSION):
            raise ContractsValidationError(
                f"WakeCompletedV1: bad contract_version {raw.get('contract_version')!r}"
            )
        dto = cls(
            contract_version=COMPLETED_VERSION,
            dispatch_id=str(raw.get("dispatch_id") or ""),
            event_id=str(raw.get("event_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            run_id=str(raw.get("run_id") or ""),
            status=str(raw.get("status") or "completed"),
            error=str(raw.get("error") or ""),
            # usage stays None when absent — an envelope may arrive without
            # a usage report and still be valid.
            usage=UsageReportedV1.from_dict(raw.get("usage"))
            if isinstance(raw.get("usage"), dict)
            else None,
        )
        dto.validate()
        return dto

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "dispatch_id": self.dispatch_id,
            "event_id": self.event_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "run_id": self.run_id,
            "status": self.status,
            "error": self.error,
            "usage": self.usage.to_dict() if self.usage is not None else None,
        }


@dataclass
class UsageReportedV1:
    contract_version: str = USAGE_VERSION
    report_id: str = ""
    user_id: str = ""
    agent_id: str = ""
    run_id: str = ""
    sandbox_usage: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0

    def validate(self) -> None:
        for required in ("report_id", "user_id", "agent_id"):
            if not str(getattr(self, required) or "").strip():
                raise ContractsValidationError(
                    f"UsageReportedV1: {required} is required"
                )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "UsageReportedV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", USAGE_VERSION):
            raise ContractsValidationError(
                f"UsageReportedV1: bad contract_version {raw.get('contract_version')!r}"
            )
        dto = cls(
            contract_version=USAGE_VERSION,
            report_id=str(raw.get("report_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            run_id=str(raw.get("run_id") or ""),
            sandbox_usage=dict(raw.get("sandbox_usage") or {}),
            tool_calls=[
                dict(t) for t in (raw.get("tool_calls") or []) if isinstance(t, dict)
            ],
            tokens_in=int(raw.get("tokens_in") or 0),
            tokens_out=int(raw.get("tokens_out") or 0),
        )
        dto.validate()
        return dto

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "report_id": self.report_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "run_id": self.run_id,
            "sandbox_usage": dict(self.sandbox_usage),
            "tool_calls": [dict(t) for t in self.tool_calls],
            "tokens_in": int(self.tokens_in),
            "tokens_out": int(self.tokens_out),
        }
