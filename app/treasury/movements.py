"""Write-ahead fund movements: every on-chain transfer, recorded before it is signed.

A movement's id is its idempotency key. Its life:

``pending``
    Written before anything else. If it reserves money, its hold is placed
    here (idempotent on the hold id), so a crash between writing the row and
    placing the hold just places it on resume.
``signed``
    The rail built and signed the transfer; the signed bytes and the chain's
    transaction id are saved *before* anything is broadcast.
``submitted``
    Compare-and-set from ``signed`` by exactly one runner, which then
    broadcasts. Only the runner that wins that transition ever broadcasts, so a
    retry, a second replica or a double-click never sends twice. A runner that
    finds a movement already ``submitted`` only asks the chain what happened.
``confirmed`` / ``failed``
    Settled in one commit with its ledger posting (which spends the hold) or
    the release of its hold.
``needs_review``
    The rail cannot tell whether the transfer landed. The hold stays, the
    account is blocked, and a human decides. Fail closed.

Signing twice is possible (two runners racing from ``pending``) and harmless:
the loser's signature is discarded because its compare-and-set to ``signed``
fails, and broadcast always reads the payload from the store.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from treasury import ledger

logger = logging.getLogger(__name__)

PENDING = "pending"
SIGNED = "signed"
SUBMITTED = "submitted"
CONFIRMED = "confirmed"
FAILED = "failed"
NEEDS_REVIEW = "needs_review"

OPEN_STATUSES = frozenset({PENDING, SIGNED, SUBMITTED})
TERMINAL_STATUSES = frozenset({CONFIRMED, FAILED, NEEDS_REVIEW})

KIND_WITHDRAWAL = "withdrawal"
KINDS = frozenset({KIND_WITHDRAWAL})

#: What a rail reports about a broadcast transfer.
OUTCOME_CONFIRMED = "confirmed"
OUTCOME_FAILED = "failed"
OUTCOME_PENDING = "pending"
OUTCOME_UNKNOWN = "unknown"


@dataclass
class FundMovement:
    movement_id: str
    user_id: str
    kind: str
    venue: str
    amount_micros: int = 0
    asset: str = ledger.ASSET_USDC
    destination: str = ""
    hold_id: str = ""
    status: str = PENDING
    tx_id: str = ""
    signed_payload: str = ""
    valid_until: int | None = None
    attempts: int = 0
    error: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    @property
    def account_id(self) -> str:
        return ledger.user_account(self.user_id, self.venue)

    def to_row(self) -> dict[str, Any]:
        return {
            "movement_id": self.movement_id,
            "user_id": self.user_id,
            "kind": self.kind,
            "venue": self.venue,
            "asset": self.asset,
            "amount_micros": int(self.amount_micros),
            "destination": self.destination,
            "hold_id": self.hold_id,
            "status": self.status,
            "tx_id": self.tx_id,
            "signed_payload": self.signed_payload,
            "valid_until": self.valid_until,
            "attempts": int(self.attempts),
            "error": self.error,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "FundMovement":
        valid_until = row.get("valid_until")
        return cls(
            movement_id=str(row.get("movement_id") or ""),
            user_id=str(row.get("user_id") or ""),
            kind=str(row.get("kind") or ""),
            venue=str(row.get("venue") or ""),
            amount_micros=int(row.get("amount_micros") or 0),
            asset=str(row.get("asset") or ledger.ASSET_USDC),
            destination=str(row.get("destination") or ""),
            hold_id=str(row.get("hold_id") or ""),
            status=str(row.get("status") or PENDING),
            tx_id=str(row.get("tx_id") or ""),
            signed_payload=str(row.get("signed_payload") or ""),
            valid_until=int(valid_until) if valid_until not in (None, "") else None,
            attempts=int(row.get("attempts") or 0),
            error=str(row.get("error") or ""),
            metadata=dict(row.get("metadata") or {}),
            created_at=str(row.get("created_at") or ""),
            updated_at=str(row.get("updated_at") or ""),
        )


@dataclass(frozen=True)
class Prepared:
    """A transfer the rail built and signed but has not sent."""

    signed_payload: str
    tx_id: str = ""
    valid_until: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Outcome:
    status: str
    tx_id: str = ""
    error: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


class Rail(Protocol):
    """One chain's way of executing a movement kind. The I/O boundary."""

    async def prepare(self, movement: FundMovement) -> Prepared: ...

    async def broadcast(self, movement: FundMovement) -> Outcome: ...

    async def status(self, movement: FundMovement) -> Outcome: ...


class MovementRefused(Exception):
    """The movement could not start: no funds, a blocked account, bad input."""


def posting_for(movement: FundMovement) -> ledger.Posting | None:
    """The ledger posting a confirmed movement makes, if any.

    A withdrawal debits the user and spends its hold.
    """
    if movement.kind == KIND_WITHDRAWAL:
        return ledger.withdrawal(
            user_id=movement.user_id,
            venue=movement.venue,
            micros=movement.amount_micros,
            posting_id=f"movement:{movement.movement_id}",
            hold_id=movement.hold_id,
            metadata={"tx_id": movement.tx_id, "destination": movement.destination},
        )
    return None


class MovementRunner:
    """Drives one movement forward as far as it can go right now."""

    def __init__(self, store: Any) -> None:
        self._store = store

    async def advance(self, movement_id: str, rail: Rail) -> FundMovement:
        movement = self._load(movement_id)
        if movement.status == PENDING:
            movement = await self._sign(movement, rail)
        if movement.status == SIGNED:
            movement = await self._broadcast(movement, rail)
        elif movement.status == SUBMITTED:
            movement = await self._check(movement, rail)
        return movement

    def _load(self, movement_id: str) -> FundMovement:
        movement = self._store.get_movement(movement_id)
        if movement is None:
            raise KeyError(f"no fund movement {movement_id}")
        return movement

    async def _sign(self, movement: FundMovement, rail: Rail) -> FundMovement:
        if movement.hold_id:
            try:
                self._store.place_hold(
                    hold_id=movement.hold_id,
                    account_id=movement.account_id,
                    micros=movement.amount_micros,
                    reason=movement.kind,
                    ref=movement.movement_id,
                )
            except ledger.LedgerError as exc:
                self._store.settle_movement(
                    movement.movement_id, [PENDING], FAILED, {"error": str(exc)[:300]}, None, ""
                )
                return self._load(movement.movement_id)
        try:
            prepared = await rail.prepare(movement)
        except Exception as exc:  # noqa: BLE001 - every refusal fails the movement
            logger.warning("movement %s could not be signed: %s", movement.movement_id, exc)
            self._store.settle_movement(
                movement.movement_id,
                [PENDING],
                FAILED,
                {"error": str(exc)[:300]},
                None,
                movement.hold_id,
            )
            return self._load(movement.movement_id)
        fields: dict[str, Any] = {
            "signed_payload": prepared.signed_payload,
            "tx_id": prepared.tx_id,
            "metadata": dict(prepared.metadata),
        }
        if prepared.valid_until is not None:
            fields["valid_until"] = int(prepared.valid_until)
        self._store.transition_movement(movement.movement_id, [PENDING], SIGNED, fields)
        return self._load(movement.movement_id)

    async def _broadcast(self, movement: FundMovement, rail: Rail) -> FundMovement:
        # Write-ahead: from here on the payload may be on the wire. Only the
        # runner that wins this compare-and-set sends it.
        if not self._store.transition_movement(movement.movement_id, [SIGNED], SUBMITTED, {}):
            return self._load(movement.movement_id)
        movement = replace(movement, status=SUBMITTED)
        try:
            outcome = await rail.broadcast(movement)
        except Exception as exc:  # noqa: BLE001 - the chain decides, not the exception
            logger.warning("movement %s broadcast raised: %s", movement.movement_id, exc)
            outcome = Outcome(OUTCOME_PENDING, error=str(exc)[:300])
        if outcome.status == OUTCOME_PENDING:
            return self._load(movement.movement_id)
        return self._apply(movement, outcome)

    async def _check(self, movement: FundMovement, rail: Rail) -> FundMovement:
        try:
            outcome = await rail.status(movement)
        except Exception as exc:  # noqa: BLE001 - try again next tick
            logger.warning("movement %s status check failed: %s", movement.movement_id, exc)
            return movement
        if outcome.status == OUTCOME_PENDING:
            return movement
        return self._apply(movement, outcome)

    def _apply(self, movement: FundMovement, outcome: Outcome) -> FundMovement:
        fields: dict[str, Any] = {"metadata": dict(outcome.metadata)}
        if outcome.tx_id:
            fields["tx_id"] = outcome.tx_id
        if outcome.error:
            fields["error"] = outcome.error[:300]
        if outcome.status == OUTCOME_CONFIRMED:
            settled = replace(movement, tx_id=outcome.tx_id or movement.tx_id)
            posting = posting_for(settled)
            self._store.settle_movement(
                movement.movement_id,
                [SUBMITTED],
                CONFIRMED,
                fields,
                posting,
                "" if posting is not None else movement.hold_id,
            )
        elif outcome.status == OUTCOME_FAILED:
            self._store.settle_movement(
                movement.movement_id, [SUBMITTED], FAILED, fields, None, movement.hold_id
            )
        else:
            # The rail cannot say whether the money left. Keep the hold, stop
            # everything on the account, and let a human read the chain.
            reason = f"movement {movement.movement_id} needs review: {outcome.error or 'outcome unknown'}"
            self._store.settle_movement(
                movement.movement_id, [SUBMITTED], NEEDS_REVIEW, fields, None, ""
            )
            self._store.block_account(movement.account_id, reason[:300])
            logger.error("treasury: %s", reason)
        return self._load(movement.movement_id)


__all__ = [
    "CONFIRMED",
    "FAILED",
    "FundMovement",
    "KINDS",
    "KIND_WITHDRAWAL",
    "MovementRefused",
    "MovementRunner",
    "NEEDS_REVIEW",
    "OPEN_STATUSES",
    "OUTCOME_CONFIRMED",
    "OUTCOME_FAILED",
    "OUTCOME_PENDING",
    "OUTCOME_UNKNOWN",
    "Outcome",
    "PENDING",
    "Prepared",
    "Rail",
    "SIGNED",
    "SUBMITTED",
    "TERMINAL_STATUSES",
    "posting_for",
]
