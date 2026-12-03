"""Account-level CP wallet: grants, reservations, ledger, and payments.

The in-memory store is the hermetic implementation tests drive. Production
persists the same rows through ``billing.store.SupabaseBillingStore``.
"""
from __future__ import annotations

import logging
import threading
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

logger = logging.getLogger(__name__)

from billing.rates import (
    ACCESS_GRANT_CP,
    ACCESS_GRANT_MILLICP,
    AGENT_FLOOR_MILLICP,
    ONBOARDING_CP,
    ONBOARDING_MILLICP,
    RATE_CARD_VERSION,
    can_spend,
    service_for_meter,
)

PAUSE_NONE = ""
PAUSE_LOW_CP = "low_cp"
PAUSE_UNHEALTHY = "runtime_unhealthy"

ONBOARDING_IDEMPOTENCY = "onboarding-grant"
ACCESS_GRANT_IDEMPOTENCY = "access-grant"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_entry_id(prefix: str = "cp") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


class InsufficientCpError(RuntimeError):
    """Raised when a reserved or enforced debit cannot be covered."""

    def __init__(self, message: str = "Not enough CP to run this operation.") -> None:
        super().__init__(message)


class DuplicateLedgerError(RuntimeError):
    """Raised when an idempotency key already finalized a different shape."""


@dataclass
class CpWallet:
    user_id: str
    available_millicp: int = 0
    reserved_millicp: int = 0
    lifetime_granted_millicp: int = 0
    lifetime_spent_millicp: int = 0
    low_balance_threshold_millicp: int = AGENT_FLOOR_MILLICP
    version: int = 1
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "available_millicp": int(self.available_millicp),
            "reserved_millicp": int(self.reserved_millicp),
            "lifetime_granted_millicp": int(self.lifetime_granted_millicp),
            "lifetime_spent_millicp": int(self.lifetime_spent_millicp),
            "low_balance_threshold_millicp": int(self.low_balance_threshold_millicp),
            "version": int(self.version),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CpWallet":
        return cls(
            user_id=str(raw.get("user_id") or ""),
            available_millicp=int(raw.get("available_millicp") or 0),
            reserved_millicp=int(raw.get("reserved_millicp") or 0),
            lifetime_granted_millicp=int(raw.get("lifetime_granted_millicp") or 0),
            lifetime_spent_millicp=int(raw.get("lifetime_spent_millicp") or 0),
            low_balance_threshold_millicp=int(
                raw.get("low_balance_threshold_millicp") or AGENT_FLOOR_MILLICP
            ),
            version=int(raw.get("version") or 1),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )


@dataclass
class CpReservation:
    reservation_id: str
    user_id: str
    millicp: int
    meter_key: str
    idempotency_key: str
    agent_id: str = ""
    status: str = "held"
    rate_card_version: str = RATE_CARD_VERSION
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "millicp": int(self.millicp),
            "meter_key": self.meter_key,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "rate_card_version": self.rate_card_version,
            "metadata": dict(self.metadata or {}),
            "created_at": self.created_at,
        }


class CpStore(Protocol):
    def get_wallet(self, user_id: str) -> CpWallet | None: ...

    def upsert_wallet(self, wallet: CpWallet) -> CpWallet: ...

    def get_ledger_by_idempotency(
        self, user_id: str, idempotency_key: str
    ) -> dict[str, Any] | None: ...

    def insert_ledger(self, row: dict[str, Any]) -> dict[str, Any]: ...

    def list_ledger(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]: ...

    def usage_by_service(self, user_id: str) -> list[dict[str, Any]]: ...

    def get_reservation_by_idempotency(
        self, user_id: str, idempotency_key: str
    ) -> CpReservation | None: ...

    def get_reservation(self, reservation_id: str) -> CpReservation | None: ...

    def upsert_reservation(self, reservation: CpReservation) -> CpReservation: ...

    def insert_payment(self, row: dict[str, Any]) -> dict[str, Any]: ...

    def get_payment_by_session(self, session_id: str) -> dict[str, Any] | None: ...

    def get_payment_by_intent(self, intent_id: str) -> dict[str, Any] | None: ...

    def update_payment(self, payment_id: str, **fields: Any) -> dict[str, Any] | None: ...

    def list_payments(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]: ...


class MemoryCpStore:
    """Thread-safe in-process wallet used by tests and local runs without Supabase."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.wallets: dict[str, CpWallet] = {}
        self.ledger: list[dict[str, Any]] = []
        self.reservations: dict[str, CpReservation] = {}
        self.payments: dict[str, dict[str, Any]] = {}
        self.lifecycle_jobs: list[dict[str, Any]] = []

    def upsert_lifecycle_job(
        self, user_id: str, action: str, wallet_version: int
    ) -> dict[str, Any]:
        with self._lock:
            for row in self.lifecycle_jobs:
                if (
                    row.get("user_id") == user_id
                    and row.get("action") == action
                    and int(row.get("wallet_version") or 0) == int(wallet_version)
                ):
                    return dict(row)
            payload = {
                "job_id": new_entry_id("clj"),
                "user_id": user_id,
                "action": action,
                "wallet_version": int(wallet_version),
                "status": "pending",
                "created_at": _utc_now_iso(),
                "processed_at": None,
            }
            self.lifecycle_jobs.append(payload)
            return dict(payload)

    def list_pending_lifecycle_jobs(
        self, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(row)
                for row in self.lifecycle_jobs
                if row.get("status") == "pending"
                and (user_id is None or row.get("user_id") == user_id)
            ]
        rows.sort(key=lambda row: str(row.get("created_at") or ""))
        return rows

    def mark_lifecycle_job(
        self, job_id: str, *, status: str = "done"
    ) -> dict[str, Any] | None:
        with self._lock:
            for row in self.lifecycle_jobs:
                if row.get("job_id") == job_id:
                    row["status"] = status
                    row["processed_at"] = _utc_now_iso()
                    return dict(row)
        return None

    def get_wallet(self, user_id: str) -> CpWallet | None:
        with self._lock:
            wallet = self.wallets.get(user_id)
            return None if wallet is None else CpWallet.from_dict(wallet.to_dict())

    def upsert_wallet(self, wallet: CpWallet) -> CpWallet:
        with self._lock:
            stored = CpWallet.from_dict(wallet.to_dict())
            self.wallets[stored.user_id] = stored
            return CpWallet.from_dict(stored.to_dict())

    def get_ledger_by_idempotency(
        self, user_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        key = str(idempotency_key or "")
        with self._lock:
            for row in self.ledger:
                if row.get("user_id") == user_id and row.get("idempotency_key") == key:
                    return dict(row)
        return None

    def insert_ledger(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = dict(row)
        with self._lock:
            existing = next(
                (
                    item
                    for item in self.ledger
                    if item.get("user_id") == payload.get("user_id")
                    and item.get("idempotency_key") == payload.get("idempotency_key")
                ),
                None,
            )
            if existing is not None:
                raise DuplicateLedgerError("ledger idempotency key already exists")
            self.ledger.append(payload)
            return dict(payload)

    def list_ledger(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(row) for row in self.ledger if row.get("user_id") == user_id]
        rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
        return rows[offset : offset + limit]

    def usage_by_service(self, user_id: str) -> list[dict[str, Any]]:
        """Debited millicp per service over the whole ledger, not one page."""
        totals: dict[str, int] = {}
        counts: dict[str, int] = {}
        with self._lock:
            rows = [row for row in self.ledger if row.get("user_id") == user_id]
        for row in rows:
            if str(row.get("direction") or "") != "debit":
                continue
            metadata = row.get("metadata")
            category = (
                str(metadata.get("category") or "")
                if isinstance(metadata, dict)
                else ""
            )
            service = service_for_meter(str(row.get("meter_key") or ""), category)
            totals[service] = totals.get(service, 0) + int(row.get("millicp") or 0)
            counts[service] = counts.get(service, 0) + 1
        return [
            {
                "service": service,
                "millicp": millicp,
                "rows_count": counts.get(service, 0),
            }
            for service, millicp in totals.items()
        ]

    def get_reservation_by_idempotency(
        self, user_id: str, idempotency_key: str
    ) -> CpReservation | None:
        with self._lock:
            for item in self.reservations.values():
                if item.user_id == user_id and item.idempotency_key == idempotency_key:
                    return CpReservation(**item.to_dict())
        return None

    def get_reservation(self, reservation_id: str) -> CpReservation | None:
        with self._lock:
            item = self.reservations.get(reservation_id)
            return None if item is None else CpReservation(**item.to_dict())

    def upsert_reservation(self, reservation: CpReservation) -> CpReservation:
        with self._lock:
            stored = CpReservation(**reservation.to_dict())
            self.reservations[stored.reservation_id] = stored
            return CpReservation(**stored.to_dict())

    def insert_payment(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = dict(row)
        session_id = str(payload.get("stripe_session_id") or "").strip()
        intent_id = str(payload.get("stripe_payment_intent_id") or "").strip()
        with self._lock:
            if session_id:
                for existing in self.payments.values():
                    if str(existing.get("stripe_session_id") or "") == session_id:
                        return dict(existing)
            if intent_id:
                for existing in self.payments.values():
                    if str(existing.get("stripe_payment_intent_id") or "") == intent_id:
                        if str(existing.get("status") or "") == str(
                            payload.get("status") or ""
                        ):
                            return dict(existing)
            payment_id = str(payload.get("payment_id") or new_entry_id("pay"))
            payload["payment_id"] = payment_id
            if not payload.get("created_at"):
                payload["created_at"] = _utc_now_iso()
            self.payments[payment_id] = payload
            return dict(payload)

    def get_payment_by_session(self, session_id: str) -> dict[str, Any] | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            for row in self.payments.values():
                if str(row.get("stripe_session_id") or "") == sid:
                    return dict(row)
        return None

    def get_payment_by_intent(self, intent_id: str) -> dict[str, Any] | None:
        iid = str(intent_id or "").strip()
        if not iid:
            return None
        with self._lock:
            for row in self.payments.values():
                if str(row.get("stripe_payment_intent_id") or "") == iid:
                    return dict(row)
        return None

    def update_payment(self, payment_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            row = self.payments.get(payment_id)
            if row is None:
                return None
            row.update(fields)
            return dict(row)

    def list_payments(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(row)
                for row in self.payments.values()
                if row.get("user_id") == user_id
            ]
        rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
        return rows[offset : offset + limit]

    def get_profile_balance(self, user_id: str) -> dict[str, Any] | None:
        wallet = self.get_wallet(user_id)
        if wallet is None:
            return None
        return {
            "user_id": user_id,
            "available_millicp": int(wallet.available_millicp),
            "lifetime_credited_millicp": int(wallet.lifetime_granted_millicp),
            "lifetime_consumed_millicp": int(wallet.lifetime_spent_millicp),
            "balance_updated_at": wallet.updated_at,
        }

    def rpc_record_billable_wake(self, **kwargs: Any) -> Any:
        """Hermetic twin of the durable wake RPC: one wake ledger row."""
        args: dict[str, Any] = {}
        for key, value in kwargs.items():
            args[key if str(key).startswith("p_") else f"p_{key}"] = value
        user_id = str(args.get("p_user_id") or "")
        run_id = str(args.get("p_run_id") or "")
        if not user_id or not run_id:
            return None
        millicp = int(args.get("p_charge_millicp") or 0)
        agent_id = str(args.get("p_agent_id") or "")
        breakdown = args.get("p_billing_breakdown")
        if not isinstance(breakdown, dict):
            breakdown = {}
        usage = args.get("p_sandbox_usage")
        if not isinstance(usage, dict):
            usage = {}
        ls_usage = args.get("p_langsmith_usage")
        if not isinstance(ls_usage, dict):
            ls_usage = {}
        idempotency_key = f"wake:{run_id}"
        existing = self.get_ledger_by_idempotency(user_id, idempotency_key)
        if existing is not None:
            return existing.get("entry_id")
        _wallet, row, _inserted = apply_debit(
            self,
            user_id=user_id,
            millicp=millicp,
            meter_key="wake",
            idempotency_key=idempotency_key,
            agent_id=agent_id,
            metadata={
                "surface": "agent",
                "category": "wake",
                "run_id": run_id,
                "billing_breakdown": dict(breakdown),
                "sandbox_usage": dict(usage),
                "langsmith_trace_id": str(args.get("p_langsmith_trace_id") or ""),
                "langsmith_usage": dict(ls_usage),
                "token_source": breakdown.get("token_source"),
                **dict(breakdown),
            },
            enforce=False,
            allow_negative=True,
        )
        return (row or {}).get("entry_id")


def empty_wallet(user_id: str) -> CpWallet:
    now = _utc_now_iso()
    return CpWallet(user_id=user_id, created_at=now, updated_at=now)


def _store_lock(store: Any) -> Any:
    lock = getattr(store, "_lock", None)
    return lock if lock is not None else nullcontext()


def _wallet_from_payload(payload: dict[str, Any] | None, fallback: CpWallet) -> CpWallet:
    if isinstance(payload, dict) and payload.get("user_id"):
        return CpWallet.from_dict(payload)
    return fallback


def _ledger_from_rpc(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    out = dict(row)
    if "units_json" in out and "units" not in out:
        out["units"] = out.get("units_json") or {}
    return out


def _reservation_from_rpc(row: Any) -> CpReservation | None:
    if not isinstance(row, dict):
        return None
    return CpReservation(
        reservation_id=str(row.get("reservation_id") or ""),
        user_id=str(row.get("user_id") or ""),
        agent_id=str(row.get("agent_id") or ""),
        millicp=int(row.get("millicp") or 0),
        meter_key=str(row.get("meter_key") or ""),
        idempotency_key=str(row.get("idempotency_key") or ""),
        status=str(row.get("status") or "held"),
        rate_card_version=str(row.get("rate_card_version") or RATE_CARD_VERSION),
        metadata=dict(row.get("metadata") or {})
        if isinstance(row.get("metadata"), dict)
        else {},
        created_at=str(row.get("created_at") or ""),
    )


def _enqueue_floor_job(
    store: CpStore, user_id: str, old_available: int, wallet: CpWallet
) -> None:
    upsert = getattr(store, "upsert_lifecycle_job", None)
    if not callable(upsert):
        return
    available = int(wallet.available_millicp)
    version = int(wallet.version)
    if available < AGENT_FLOOR_MILLICP:
        upsert(user_id, "pause", version)
    elif int(old_available) < AGENT_FLOOR_MILLICP and available >= AGENT_FLOOR_MILLICP:
        upsert(user_id, "resume", version)


def apply_credit(
    store: CpStore,
    *,
    user_id: str,
    millicp: int,
    meter_key: str,
    idempotency_key: str,
    agent_id: str = "",
    external_ref: str = "",
    units: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    lifetime_granted: bool = False,
) -> tuple[CpWallet, dict[str, Any], bool]:
    """Credit millicp. Returns (wallet, ledger_row, inserted)."""
    rpc = getattr(store, "rpc_apply_credit", None)
    if callable(rpc):
        payload = rpc(
            user_id=user_id,
            millicp=int(millicp),
            meter_key=meter_key,
            idempotency_key=idempotency_key,
            agent_id=agent_id,
            external_ref=external_ref,
            units=units,
            metadata=metadata,
            lifetime_granted=lifetime_granted,
        )
        wallet = _wallet_from_payload(
            payload.get("wallet") if isinstance(payload, dict) else None,
            empty_wallet(user_id),
        )
        row = _ledger_from_rpc(
            payload.get("ledger") if isinstance(payload, dict) else None
        ) or {}
        return wallet, row, bool(payload.get("inserted")) if isinstance(payload, dict) else False
    with _store_lock(store):
        existing = store.get_ledger_by_idempotency(user_id, idempotency_key)
        if existing is not None:
            wallet = store.get_wallet(user_id) or empty_wallet(user_id)
            return wallet, existing, False
        wallet = store.get_wallet(user_id) or empty_wallet(user_id)
        amount = int(millicp)
        if amount < 0:
            raise ValueError("credit millicp must be non-negative")
        old_available = int(wallet.available_millicp)
        wallet.available_millicp += amount
        if lifetime_granted:
            wallet.lifetime_granted_millicp += amount
        wallet.version += 1
        wallet.updated_at = _utc_now_iso()
        if not wallet.created_at:
            wallet.created_at = wallet.updated_at
        row = {
            "entry_id": new_entry_id("cpe"),
            "user_id": user_id,
            "agent_id": str(agent_id or ""),
            "direction": "credit",
            "meter_key": meter_key,
            "rate_card_version": RATE_CARD_VERSION,
            "idempotency_key": idempotency_key,
            "units": dict(units or {}),
            "millicp": amount,
            "balance_after_millicp": wallet.available_millicp,
            "external_ref": str(external_ref or ""),
            "metadata": dict(metadata or {}),
            "created_at": wallet.updated_at,
        }
        try:
            inserted = store.insert_ledger(row)
        except DuplicateLedgerError:
            existing = store.get_ledger_by_idempotency(user_id, idempotency_key)
            wallet = store.get_wallet(user_id) or wallet
            return wallet, existing or row, False
        store.upsert_wallet(wallet)
        _enqueue_floor_job(store, user_id, old_available, wallet)
        return wallet, inserted, True


def apply_debit(
    store: CpStore,
    *,
    user_id: str,
    millicp: int,
    meter_key: str,
    idempotency_key: str,
    agent_id: str = "",
    external_ref: str = "",
    units: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    allow_negative: bool = False,
    enforce: bool = True,
) -> tuple[CpWallet, dict[str, Any], bool]:
    """Post an already-incurred cost. Returns (wallet, ledger_row, inserted).

    Never raises for insufficient funds: it records the full ``millicp`` in the
    ledger, collects only what the wallet holds, and writes off the remainder
    to ``metadata.uncollected_millicp``. ``available_millicp`` is an invariant
    and never goes below zero.

    ``enforce`` and ``allow_negative`` are kept because they are part of the
    ``cp_apply_debit`` RPC contract, but neither gates a debit any more — the
    10 CP floor is checked before work starts, in ``reserve`` and
    ``billing.service.can_run_agent``.
    """
    rpc = getattr(store, "rpc_apply_debit", None)
    if callable(rpc):
        payload = rpc(
            user_id=user_id,
            millicp=int(millicp),
            meter_key=meter_key,
            idempotency_key=idempotency_key,
            agent_id=agent_id,
            external_ref=external_ref,
            units=units,
            metadata=metadata,
            allow_negative=allow_negative,
            enforce=enforce,
        )
        wallet = _wallet_from_payload(
            payload.get("wallet") if isinstance(payload, dict) else None,
            empty_wallet(user_id),
        )
        row = _ledger_from_rpc(
            payload.get("ledger") if isinstance(payload, dict) else None
        ) or {}
        return wallet, row, bool(payload.get("inserted")) if isinstance(payload, dict) else False
    with _store_lock(store):
        existing = store.get_ledger_by_idempotency(user_id, idempotency_key)
        if existing is not None:
            wallet = store.get_wallet(user_id) or empty_wallet(user_id)
            return wallet, existing, False
        wallet = store.get_wallet(user_id) or empty_wallet(user_id)
        amount = int(millicp)
        if amount < 0:
            raise ValueError("debit millicp must be non-negative")
        old_available = int(wallet.available_millicp)
        if amount == 0:
            now = _utc_now_iso()
            row = {
                "entry_id": new_entry_id("cpe"),
                "user_id": user_id,
                "agent_id": str(agent_id or ""),
                "direction": "debit",
                "meter_key": meter_key,
                "rate_card_version": RATE_CARD_VERSION,
                "idempotency_key": idempotency_key,
                "units": dict(units or {}),
                "millicp": 0,
                "balance_after_millicp": wallet.available_millicp,
                "external_ref": str(external_ref or ""),
                "metadata": dict(metadata or {}),
                "created_at": now,
            }
            try:
                inserted = store.insert_ledger(row)
            except DuplicateLedgerError:
                existing = store.get_ledger_by_idempotency(user_id, idempotency_key)
                return wallet, existing or row, False
            return wallet, inserted, True
        # A debit settles cost that has already been incurred — tokens spent,
        # an interval already run, a provider already called. So it never
        # refuses: refusing would throw away the charge *and*, since a
        # metered debit can run inside a live wake, raise into that wake.
        # Stopping the spend is the pre-flight gate's job (``reserve``,
        # ``can_run_agent``, the sandbox wake gate) — all of which test
        # ``rates.can_spend`` against the 10 CP floor.
        #
        # What this does enforce is the wallet invariant: record the true cost
        # in the ledger, collect only what is there, and write off the rest.
        # No debt accumulates, and available never goes below zero.
        collected = min(amount, max(0, wallet.available_millicp))
        uncollected = amount - collected
        wallet.available_millicp -= collected
        wallet.lifetime_spent_millicp += collected
        wallet.version += 1
        wallet.updated_at = _utc_now_iso()
        row_metadata = dict(metadata or {})
        if uncollected > 0:
            row_metadata["uncollected_millicp"] = uncollected
        row = {
            "entry_id": new_entry_id("cpe"),
            "user_id": user_id,
            "agent_id": str(agent_id or ""),
            "direction": "debit",
            "meter_key": meter_key,
            "rate_card_version": RATE_CARD_VERSION,
            "idempotency_key": idempotency_key,
            "units": dict(units or {}),
            "millicp": amount,
            "balance_after_millicp": wallet.available_millicp,
            "external_ref": str(external_ref or ""),
            "metadata": row_metadata,
            "created_at": wallet.updated_at,
        }
        try:
            inserted = store.insert_ledger(row)
        except DuplicateLedgerError:
            existing = store.get_ledger_by_idempotency(user_id, idempotency_key)
            wallet = store.get_wallet(user_id) or wallet
            return wallet, existing or row, False
        store.upsert_wallet(wallet)
        _enqueue_floor_job(store, user_id, old_available, wallet)
        return wallet, inserted, True


def write_off_negative_balance(store: CpStore, user_id: str) -> tuple[CpWallet, bool]:
    """Clamp an already-negative wallet to zero. Returns (wallet, repaired).

    For wallets that went underwater before ``apply_debit`` clamped. Both books
    have to keep balancing afterwards, so the repair touches both:

    * the ledger gets a ``writeoff`` credit for the shortfall, so summing
      credits minus debits still equals the balance;
    * ``lifetime_spent_millicp`` drops by the same amount, so the wallet
      counters still satisfy granted - spent = available — the arithmetic the
      Billing & Usage page puts on screen.

    Idempotent on the wallet version: a re-run after further debits repairs the
    new gap instead of double-crediting the old one. The SQL twin of this is in
    the init schema's ``cp_apply_debit`` clamp.
    """
    with _store_lock(store):
        wallet = store.get_wallet(user_id) or empty_wallet(user_id)
        shortfall = -int(wallet.available_millicp)
        if shortfall <= 0:
            return wallet, False
        version = int(wallet.version)
        row = {
            "entry_id": new_entry_id("cpe"),
            "user_id": user_id,
            "agent_id": "",
            "direction": "credit",
            "meter_key": "writeoff",
            "rate_card_version": RATE_CARD_VERSION,
            "idempotency_key": f"writeoff:negative-balance:{user_id}:{version}",
            "units": {"cp": shortfall / 1000.0},
            "millicp": shortfall,
            "balance_after_millicp": 0,
            "external_ref": "",
            "metadata": {
                "category": "writeoff",
                "reason": "negative_balance_repair",
                "uncollected_millicp": shortfall,
                "previous_available_millicp": int(wallet.available_millicp),
            },
            "created_at": _utc_now_iso(),
        }
        try:
            store.insert_ledger(row)
        except DuplicateLedgerError:
            # Already repaired at this version and nothing has moved since.
            return store.get_wallet(user_id) or wallet, False
        wallet.available_millicp = 0
        wallet.lifetime_spent_millicp = max(
            0, int(wallet.lifetime_spent_millicp) - shortfall
        )
        wallet.version += 1
        wallet.updated_at = _utc_now_iso()
        return store.upsert_wallet(wallet), True


def _record_grant_durable(
    store: Any, rpc_name: str, user_id: str, millicp: int
) -> bool:
    """Credit the durable profile once via the grant's record RPC.

    Required when the store exposes the RPC: a failure must not fall through
    to an in-memory credit that the Usage UI would treat as a grant. The RPC
    itself is idempotent. Returns True when the RPC was invoked.
    """
    recorder = getattr(store, rpc_name, None)
    if not callable(recorder):
        return False
    try:
        recorder(user_id=user_id, credited_millicp=millicp)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"CP durable grant {rpc_name} failed user={user_id}: {exc}"
        ) from exc
    return True


def _ensure_grant(
    store: CpStore,
    user_id: str,
    *,
    rpc_name: str,
    idempotency_prefix: str,
    meter_key: str,
    millicp: int,
    cp: int,
    reason: str,
) -> CpWallet:
    wallet = store.get_wallet(user_id)
    if wallet is None:
        wallet = store.upsert_wallet(empty_wallet(user_id))
    _record_grant_durable(store, rpc_name, user_id, millicp)
    wallet, _, _ = apply_credit(
        store,
        user_id=user_id,
        millicp=millicp,
        meter_key=meter_key,
        idempotency_key=f"{idempotency_prefix}:{user_id}",
        units={"cp": cp},
        metadata={"reason": reason},
        lifetime_granted=True,
    )
    return wallet


def ensure_onboarding_grant(store: CpStore, user_id: str) -> CpWallet:
    return _ensure_grant(
        store,
        user_id,
        rpc_name="rpc_record_cp_onboarding_grant",
        idempotency_prefix=ONBOARDING_IDEMPOTENCY,
        meter_key="onboarding_grant",
        millicp=ONBOARDING_MILLICP,
        cp=ONBOARDING_CP,
        reason="first profile",
    )


def ensure_access_grant(store: CpStore, user_id: str) -> CpWallet:
    return _ensure_grant(
        store,
        user_id,
        rpc_name="rpc_record_cp_access_grant",
        idempotency_prefix=ACCESS_GRANT_IDEMPOTENCY,
        meter_key="access_grant",
        millicp=ACCESS_GRANT_MILLICP,
        cp=ACCESS_GRANT_CP,
        reason="agent access approved",
    )


def reserve(
    store: CpStore,
    *,
    user_id: str,
    millicp: int,
    meter_key: str,
    idempotency_key: str,
    agent_id: str = "",
    enforce: bool = True,
    metadata: dict[str, Any] | None = None,
) -> CpReservation:
    rpc = getattr(store, "rpc_reserve", None)
    if callable(rpc):
        payload = rpc(
            user_id=user_id,
            millicp=int(millicp),
            meter_key=meter_key,
            idempotency_key=idempotency_key,
            agent_id=agent_id,
            enforce=enforce,
            metadata=metadata,
        )
        reservation = _reservation_from_rpc(
            payload.get("reservation") if isinstance(payload, dict) else None
        )
        if reservation is None:
            raise RuntimeError("cp_reserve returned no reservation")
        return reservation
    with _store_lock(store):
        existing = store.get_reservation_by_idempotency(user_id, idempotency_key)
        if existing is not None:
            return existing
        amount = max(0, int(millicp))
        wallet = store.get_wallet(user_id) or store.upsert_wallet(empty_wallet(user_id))
        # Two reasons to refuse a hold, and both are needed. The floor gate
        # asks whether the account may start new work at all. The sufficiency
        # check asks whether *this* hold is covered — a reservation moves CP
        # from available to reserved, so unlike a debit it cannot be clamped:
        # a short hold would under-reserve and lie about the balance. Refusing
        # is the only correct answer.
        if amount > 0 and enforce and (
            not can_spend(wallet.available_millicp)
            or wallet.available_millicp < amount
        ):
            raise InsufficientCpError()
        # Cap the hold at what is actually there. A no-op under ``enforce``
        # (the checks above already proved it), this is what keeps an
        # unenforced hold — a chat turn with the flag off — from taking the
        # wallet negative. Holding less than asked is safe: the finalize
        # debits measured usage, not the hold.
        amount = min(amount, max(0, int(wallet.available_millicp)))
        old_available = int(wallet.available_millicp)
        if amount > 0:
            wallet.available_millicp -= amount
            wallet.reserved_millicp += amount
            wallet.version += 1
            wallet.updated_at = _utc_now_iso()
            store.upsert_wallet(wallet)
            _enqueue_floor_job(store, user_id, old_available, wallet)
        reservation = CpReservation(
            reservation_id=new_entry_id("cpr"),
            user_id=user_id,
            agent_id=str(agent_id or ""),
            millicp=amount,
            meter_key=meter_key,
            idempotency_key=idempotency_key,
            metadata=dict(metadata or {}),
            created_at=_utc_now_iso(),
        )
        return store.upsert_reservation(reservation)


def finalize_reservation(
    store: CpStore,
    reservation: CpReservation,
    *,
    actual_millicp: int,
    units: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    external_ref: str = "",
    allow_negative: bool = False,
    enforce: bool = True,
) -> tuple[CpWallet, dict[str, Any] | None]:
    rpc = getattr(store, "rpc_finalize", None)
    if callable(rpc):
        payload = rpc(
            reservation_id=reservation.reservation_id,
            actual_millicp=int(actual_millicp),
            units=units,
            metadata=metadata,
            external_ref=external_ref,
            allow_negative=allow_negative,
            enforce=enforce,
        )
        wallet = _wallet_from_payload(
            payload.get("wallet") if isinstance(payload, dict) else None,
            empty_wallet(reservation.user_id),
        )
        return wallet, _ledger_from_rpc(
            payload.get("ledger") if isinstance(payload, dict) else None
        )
    with _store_lock(store):
        current = store.get_reservation(reservation.reservation_id) or reservation
        if current.status != "held":
            wallet = store.get_wallet(current.user_id) or empty_wallet(current.user_id)
            existing = store.get_ledger_by_idempotency(
                current.user_id, f"finalize:{current.idempotency_key}"
            )
            return wallet, existing
        actual = max(0, int(actual_millicp))
        held = int(current.millicp)
        wallet = store.get_wallet(current.user_id) or empty_wallet(current.user_id)
        old_available = int(wallet.available_millicp)
        wallet.available_millicp += held
        wallet.reserved_millicp = max(0, wallet.reserved_millicp - held)
        wallet.version += 1
        wallet.updated_at = _utc_now_iso()
        store.upsert_wallet(wallet)
        current.status = "finalized"
        store.upsert_reservation(current)
        if actual <= 0:
            _enqueue_floor_job(store, current.user_id, old_available, wallet)
            return wallet, None
        # A finalize settles work that was already reserved and already ran, so
        # it is not "new work" and must not take the floor gate — that would
        # strand the hold and lose the charge. ``allow_negative`` skips the
        # gate only; the clamp in apply_debit still keeps the wallet at or
        # above zero. The caller's ``allow_negative``/``enforce`` are
        # deliberately not forwarded here for the same reason — they still
        # reach the SQL path above, which applies the identical rule.
        wallet, row, _ = apply_debit(
            store,
            user_id=current.user_id,
            millicp=actual,
            meter_key=current.meter_key,
            idempotency_key=f"finalize:{current.idempotency_key}",
            agent_id=current.agent_id,
            external_ref=external_ref,
            units=units,
            metadata=metadata,
            allow_negative=True,
            enforce=False,
        )
        return wallet, row


def release_reservation(store: CpStore, reservation: CpReservation) -> CpWallet:
    rpc = getattr(store, "rpc_release", None)
    if callable(rpc):
        payload = rpc(reservation_id=reservation.reservation_id)
        return _wallet_from_payload(
            payload.get("wallet") if isinstance(payload, dict) else None,
            empty_wallet(reservation.user_id),
        )
    with _store_lock(store):
        current = store.get_reservation(reservation.reservation_id) or reservation
        wallet = store.get_wallet(current.user_id) or empty_wallet(current.user_id)
        if current.status != "held":
            return wallet
        held = int(current.millicp)
        old_available = int(wallet.available_millicp)
        wallet.available_millicp += held
        wallet.reserved_millicp = max(0, wallet.reserved_millicp - held)
        wallet.version += 1
        wallet.updated_at = _utc_now_iso()
        current.status = "released"
        store.upsert_reservation(current)
        stored = store.upsert_wallet(wallet)
        _enqueue_floor_job(store, current.user_id, old_available, stored)
        return stored


def _record_cp_topup_durable(
    store: Any,
    *,
    user_id: str,
    millicp: int,
    session_id: str,
    payment_intent_id: str,
    event_id: str,
    amount_cents: int,
    currency: str,
    receipt_url: str,
) -> None:
    """Option A: append the cp_topups row + credit via record_cp_topup RPC."""
    recorder = getattr(store, "rpc_record_cp_topup", None)
    if not callable(recorder):
        return
    try:
        recorder(
            user_id=user_id,
            credited_millicp=int(millicp),
            stripe_checkout_session_id=session_id,
            stripe_payment_intent_id=payment_intent_id,
            stripe_event_id=event_id,
            amount_paid_minor=int(amount_cents),
            currency=currency,
            stripe_receipt_url=receipt_url,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "CP durable topup record failed user=%s: %s", user_id, exc
        )


def credit_topup(
    store: CpStore,
    *,
    user_id: str,
    millicp: int,
    session_id: str,
    payment_intent_id: str,
    event_id: str,
    amount_cents: int,
    currency: str,
    receipt_url: str = "",
    label: str = "",
    idempotency_key: str = "",
) -> tuple[CpWallet, dict[str, Any] | None, bool]:
    """Credit millicp and insert the payment row in one locked step."""
    rpc = getattr(store, "rpc_credit_topup", None)
    if callable(rpc):
        payload = rpc(
            user_id=user_id,
            millicp=int(millicp),
            session_id=session_id,
            payment_intent_id=payment_intent_id,
            event_id=event_id,
            amount_cents=amount_cents,
            currency=currency,
            receipt_url=receipt_url,
            label=label,
            idempotency_key=idempotency_key,
        )
        wallet = _wallet_from_payload(
            payload.get("wallet") if isinstance(payload, dict) else None,
            empty_wallet(user_id),
        )
        payment = payload.get("payment") if isinstance(payload, dict) else None
        inserted = bool(payload.get("inserted")) if isinstance(payload, dict) else False
        return wallet, payment if isinstance(payment, dict) else None, inserted
    with _store_lock(store):
        existing = None
        if session_id:
            existing = store.get_payment_by_session(session_id)
        if existing is None and payment_intent_id:
            existing = store.get_payment_by_intent(payment_intent_id)
        if existing is not None:
            wallet = store.get_wallet(user_id) or empty_wallet(user_id)
            return wallet, existing, False
        key = str(idempotency_key or "").strip() or f"topup:{session_id or payment_intent_id}"
        wallet, _, inserted = apply_credit(
            store,
            user_id=user_id,
            millicp=int(millicp),
            meter_key="topup",
            idempotency_key=key,
            external_ref=session_id or payment_intent_id,
            units={"cp": int(millicp) / 1000.0, "amount_cents": amount_cents},
            metadata={"product": "cp_topup"},
            lifetime_granted=True,
        )
        payment = None
        if inserted:
            payment = store.insert_payment(
                {
                    "payment_id": new_entry_id("pay"),
                    "user_id": user_id,
                    "stripe_session_id": session_id,
                    "stripe_payment_intent_id": payment_intent_id,
                    "stripe_event_id": event_id,
                    "status": "paid",
                    "amount_cents": amount_cents,
                    "currency": currency,
                    "millicp": int(millicp),
                    "receipt_url": receipt_url,
                    "label": label or f"{int(millicp) // 1000:,} CP top-up",
                    "created_at": _utc_now_iso(),
                }
            )
            # Option A (db_updation.md): also append the durable cp_topups row
            # and credit the user_profiles running balance via the record RPC.
            # Best-effort: the in-process wallet above remains authoritative
            # for this process, and the RPC idempotence makes retries safe.
            _record_cp_topup_durable(
                store,
                user_id=user_id,
                millicp=int(millicp),
                session_id=session_id,
                payment_intent_id=payment_intent_id,
                event_id=event_id,
                amount_cents=amount_cents,
                currency=currency,
                receipt_url=receipt_url,
            )
        return wallet, payment, inserted


def reverse_topup(
    store: CpStore,
    *,
    user_id: str,
    payment: dict[str, Any],
    event_id: str,
    status: str,
) -> tuple[CpWallet, bool]:
    """Reverse a credited top-up. Negative balances are allowed."""
    millicp = int(payment.get("millicp") or 0)
    payment_id = str(payment.get("payment_id") or "")
    rpc = getattr(store, "rpc_reverse_topup", None)
    if callable(rpc) and millicp > 0 and payment_id:
        payload = rpc(
            user_id=user_id,
            payment_id=payment_id,
            event_id=event_id,
            status=status,
            millicp=millicp,
        )
        wallet = _wallet_from_payload(
            payload.get("wallet") if isinstance(payload, dict) else None,
            empty_wallet(user_id),
        )
        inserted = bool(payload.get("inserted")) if isinstance(payload, dict) else False
        return wallet, inserted
    with _store_lock(store):
        if millicp <= 0:
            wallet = store.get_wallet(user_id) or empty_wallet(user_id)
            return wallet, False
        idempotency_key = f"reversal:{status}:{payment_id or event_id}"
        wallet, _, inserted = apply_debit(
            store,
            user_id=user_id,
            millicp=millicp,
            meter_key="reversal",
            idempotency_key=idempotency_key,
            external_ref=event_id,
            units={"cp": millicp / 1000.0},
            metadata={"status": status},
            allow_negative=True,
            enforce=False,
        )
        if inserted:
            store.update_payment(payment_id, status=status, stripe_event_id=event_id)
            store.insert_payment(
                {
                    "payment_id": new_entry_id("pay"),
                    "user_id": user_id,
                    "stripe_session_id": "",
                    "stripe_payment_intent_id": payment.get("stripe_payment_intent_id")
                    or "",
                    "stripe_event_id": event_id,
                    "status": status,
                    "amount_cents": int(payment.get("amount_cents") or 0),
                    "currency": payment.get("currency") or "usd",
                    "millicp": -millicp,
                    "receipt_url": "",
                    "label": f"CP {status}",
                    "created_at": _utc_now_iso(),
                }
            )
        return wallet, inserted
