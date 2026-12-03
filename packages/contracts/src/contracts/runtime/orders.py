"""OrderIntentV1 / OrderResultV1 — sandbox-to-control-plane order flow.

The sandbox never signs or submits an order itself: it emits a high-level
intent and the control plane owns venue resolution, signing, submission,
persistence, and retries.  This DTO deliberately has no CLOB price, size,
token, or signing material.

cleanup.md Phase 1: contracts own only DTOs — no venue clients.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from contracts.base import ContractsValidationError

VERSION = "OrderIntentV1"
RESULT_VERSION = "OrderResultV1"

ORDER_SIDES = ("YES", "NO", "yes", "no")
OPERATION_KINDS = ("reconcile", "enter", "adjust", "exit", "cancel", "redeem")
_FORBIDDEN_OPERATION_FIELDS = {
    "order_request",
    "token_id",
    "market_id",
    "price",
    "tick_size",
    "size",
    "shares",
    "wallet_address",
    "privy",
    "signature",
}


@dataclass
class OrderIntentV1:
    contract_version: str = VERSION
    intent_id: str = ""                 # idempotency key
    user_id: str = ""
    agent_id: str = ""
    condition_id: str = ""
    token_id: str = ""
    side: str = "YES"
    stake_usd: float = 0.0
    trading_mode: str = "paper"         # paper | live
    context: dict[str, Any] | None = None
    # Ordered lifecycle instructions.  ``condition_id`` / ``side`` /
    # ``stake_usd`` above are retained only for old single-entry readers.
    operations: list[dict[str, Any]] | None = None

    def validate(self) -> None:
        for required in ("intent_id", "user_id", "agent_id"):
            if not str(getattr(self, required) or "").strip():
                raise ContractsValidationError(f"OrderIntentV1: {required} is required")
        if self.trading_mode not in ("paper", "live"):
            raise ContractsValidationError(
                f"OrderIntentV1: bad trading_mode {self.trading_mode!r}"
            )
        if self.operations is None:
            for required in ("condition_id",):
                if not str(getattr(self, required) or "").strip():
                    raise ContractsValidationError(f"OrderIntentV1: {required} is required")
            if self.side not in ORDER_SIDES:
                raise ContractsValidationError(f"OrderIntentV1: bad side {self.side!r}")
            # ``math.isfinite``: NaN and infinity compare false to ``<= 0``, so
            # they read as positive and reached a Decimal that raises.
            if not math.isfinite(float(self.stake_usd)) or float(self.stake_usd) <= 0:
                raise ContractsValidationError("OrderIntentV1: stake_usd must be positive")
            return
        if not self.operations:
            raise ContractsValidationError("OrderIntentV1: operations must not be empty")
        seen: set[str] = set()
        for operation in self.operations:
            if not isinstance(operation, dict):
                raise ContractsValidationError("OrderIntentV1: operation must be an object")
            operation_id = str(operation.get("operation_id") or "").strip()
            kind = str(operation.get("kind") or "").strip().lower()
            if not operation_id:
                raise ContractsValidationError("OrderIntentV1: operation_id is required")
            if operation_id in seen:
                raise ContractsValidationError("OrderIntentV1: operation_id must be unique")
            seen.add(operation_id)
            if kind not in OPERATION_KINDS:
                raise ContractsValidationError(f"OrderIntentV1: bad operation kind {kind!r}")
            forbidden = _FORBIDDEN_OPERATION_FIELDS.intersection(operation)
            if forbidden:
                raise ContractsValidationError(
                    "OrderIntentV1: execution fields are control-plane-only: "
                    + ", ".join(sorted(forbidden))
                )
            if kind == "enter":
                if not str(operation.get("condition_id") or "").strip():
                    raise ContractsValidationError("OrderIntentV1: enter condition_id is required")
                if str(operation.get("side") or "").upper() not in {"YES", "NO"}:
                    raise ContractsValidationError("OrderIntentV1: enter side must be YES or NO")
                try:
                    stake = float(operation.get("stake_usd") or 0.0)
                except (TypeError, ValueError) as exc:
                    raise ContractsValidationError("OrderIntentV1: enter stake_usd is invalid") from exc
                if not math.isfinite(stake) or stake <= 0:
                    raise ContractsValidationError("OrderIntentV1: enter stake_usd must be positive")
                cap = operation.get("max_entry_price")
                if cap is not None:
                    try:
                        finite_cap = math.isfinite(float(cap))
                    except (TypeError, ValueError):
                        finite_cap = False
                    if not finite_cap:
                        raise ContractsValidationError("OrderIntentV1: enter max_entry_price is invalid")
            elif kind in {"adjust", "exit", "cancel", "redeem"}:
                if not (
                    str(operation.get("position_id") or "").strip()
                    or str(operation.get("condition_id") or "").strip()
                ):
                    raise ContractsValidationError(
                        f"OrderIntentV1: {kind} requires position_id or condition_id"
                    )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "OrderIntentV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", VERSION):
            raise ContractsValidationError(
                f"OrderIntentV1: bad contract_version {raw.get('contract_version')!r}"
            )
        dto = cls(
            contract_version=VERSION,
            intent_id=str(raw.get("intent_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            condition_id=str(raw.get("condition_id") or ""),
            token_id=str(raw.get("token_id") or ""),
            side=str(raw.get("side") or "YES"),
            stake_usd=float(raw.get("stake_usd") or 0.0),
            trading_mode=str(raw.get("trading_mode") or "paper"),
            context=dict(raw["context"]) if isinstance(raw.get("context"), dict) else None,
            operations=[dict(operation) for operation in raw["operations"] if isinstance(operation, dict)]
            if isinstance(raw.get("operations"), list)
            else None,
        )
        dto.validate()
        return dto

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "intent_id": self.intent_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "condition_id": self.condition_id,
            "token_id": self.token_id,
            "side": self.side,
            "stake_usd": self.stake_usd,
            "trading_mode": self.trading_mode,
            "context": dict(self.context) if self.context is not None else None,
            "operations": [dict(operation) for operation in self.operations]
            if self.operations is not None
            else None,
        }


RESULT_STATUSES = ("accepted", "rejected", "failed")
EXIT_STATUSES = ("open", "closed")


@dataclass
class OrderResultV1:
    contract_version: str = RESULT_VERSION
    intent_id: str = ""
    user_id: str = ""
    agent_id: str = ""
    order_id: str = ""                  # venue/exchange order id when accepted
    status: str = "rejected"            # accepted | rejected | failed
    error: str = ""
    details: dict[str, Any] | None = None

    def validate(self) -> None:
        for required in ("intent_id", "user_id", "agent_id"):
            if not str(getattr(self, required) or "").strip():
                raise ContractsValidationError(f"OrderResultV1: {required} is required")
        if self.status not in RESULT_STATUSES:
            raise ContractsValidationError(f"OrderResultV1: bad status {self.status!r}")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> "OrderResultV1":
        raw = dict(raw or {})
        if raw.get("contract_version") not in (None, "", RESULT_VERSION):
            raise ContractsValidationError(
                f"OrderResultV1: bad contract_version {raw.get('contract_version')!r}"
            )
        dto = cls(
            contract_version=RESULT_VERSION,
            intent_id=str(raw.get("intent_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            order_id=str(raw.get("order_id") or ""),
            status=str(raw.get("status") or "rejected"),
            error=str(raw.get("error") or ""),
            details=dict(raw["details"]) if isinstance(raw.get("details"), dict) else None,
        )
        dto.validate()
        return dto

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "intent_id": self.intent_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "order_id": self.order_id,
            "status": self.status,
            "error": self.error,
            "details": dict(self.details) if self.details is not None else None,
        }
