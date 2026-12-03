"""NotificationRequestedV1 — control-plane-owned request for Telegram delivery.

The control plane is the only deployment that talks to Telegram. After a
persisted business outcome it emits this record; the notification delivery
path consumes it with a unique notification key for no-duplicate delivery
(cleanup.md Phase 6).

cleanup.md Phase 1: contracts own only DTOs — no Telegram or bot code.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from contracts.base import ContractsValidationError

VERSION = "NotificationRequestedV1"

NOTIFY_EVENTS = ("opened", "closed", "adjusted")


@dataclass
class NotificationRequestedV1:
    contract_version: str = VERSION
    notification_key: str = ""          # idempotency: one delivery per key
    user_id: str = ""
    event_type: str = "opened"
    title: str = ""
    detail: dict[str, Any] | None = None
    created_at: str = ""

    def validate(self) -> None:
        for required in ("notification_key", "user_id"):
            if not str(getattr(self, required) or "").strip():
                raise ContractsValidationError(
                    f"NotificationRequestedV1: {required} is required"
                )
        if self.event_type not in NOTIFY_EVENTS:
            raise ContractsValidationError(
                f"NotificationRequestedV1: bad event_type {self.event_type!r}"
            )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "NotificationRequestedV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", VERSION):
            raise ContractsValidationError(
                f"NotificationRequestedV1: bad contract_version "
                f"{raw.get('contract_version')!r}"
            )
        dto = cls(
            contract_version=VERSION,
            notification_key=str(raw.get("notification_key") or ""),
            user_id=str(raw.get("user_id") or ""),
            event_type=str(raw.get("event_type") or "opened"),
            title=str(raw.get("title") or ""),
            detail=dict(raw["detail"]) if isinstance(raw.get("detail"), dict) else None,
            created_at=str(raw.get("created_at") or ""),
        )
        dto.validate()
        return dto

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "notification_key": self.notification_key,
            "user_id": self.user_id,
            "event_type": self.event_type,
            "title": self.title,
            "detail": dict(self.detail) if self.detail is not None else None,
            "created_at": self.created_at,
        }
