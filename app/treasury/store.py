"""Where the treasury keeps its accounts, ledger, holds and movements.

Dual store, like the other stores in the control plane: Supabase when
``SUPABASE_URL`` + ``SUPABASE_SERVICE_ROLE_KEY`` are set, a process-local
``ledger.Ledger`` otherwise so local development still works in one process.

Every multi-row change is one Postgres function (migration
``20261009000002_treasury_ledger.sql``); the memory store runs the same rules
under one lock. Sync httpx, like the other stores: async callers wrap calls in
``asyncio.to_thread``.
"""
from __future__ import annotations

import copy
import logging
import os
import threading
from dataclasses import dataclass, replace
from datetime import timedelta, timezone
from typing import Any, Protocol

from core import http_pool

from core import utc_clock
from treasury import ledger
from treasury.movements import OPEN_STATUSES, FundMovement

logger = logging.getLogger(__name__)


_PAGE = 1000


class AccountBlocked(ledger.LedgerError):
    """Reconciliation stopped this account; nothing moves until a human clears it."""


@dataclass
class AccountRow:
    account_id: str
    venue: str
    owner_kind: str
    user_id: str = ""
    address: str = ""
    asset: str = ledger.ASSET_USDC
    balance_micros: int = 0
    held_micros: int = 0
    version: int = 0
    chain_balance_micros: int | None = None
    synced_at: str = ""
    blocked_reason: str = ""

    @property
    def available_micros(self) -> int:
        return self.balance_micros - self.held_micros

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "AccountRow":
        chain = row.get("chain_balance_micros")
        return cls(
            account_id=str(row.get("account_id") or ""),
            venue=str(row.get("venue") or ""),
            owner_kind=str(row.get("owner_kind") or ""),
            user_id=str(row.get("user_id") or ""),
            address=str(row.get("address") or ""),
            asset=str(row.get("asset") or ledger.ASSET_USDC),
            balance_micros=int(row.get("balance_micros") or 0),
            held_micros=int(row.get("held_micros") or 0),
            version=int(row.get("version") or 0),
            chain_balance_micros=int(chain) if chain is not None else None,
            synced_at=str(row.get("synced_at") or ""),
            blocked_reason=str(row.get("blocked_reason") or ""),
        )


class TreasuryStore(Protocol):
    def ensure_account(
        self, account_id: str, *, venue: str, owner_kind: str, user_id: str = "", address: str = ""
    ) -> None: ...

    def get_account(self, account_id: str) -> AccountRow | None: ...

    def list_accounts(self, user_id: str) -> list[AccountRow]: ...

    def list_user_ids(self) -> list[str]: ...

    def record_sync(self, account_id: str, chain_micros: int) -> None: ...

    def block_account(self, account_id: str, reason: str) -> None: ...

    def post(self, posting: ledger.Posting) -> bool: ...

    def place_hold(
        self, *, hold_id: str, account_id: str, micros: int, reason: str, ref: str = ""
    ) -> None: ...

    def release_hold(self, hold_id: str) -> bool: ...

    def create_movement(self, movement: FundMovement) -> tuple[FundMovement, bool]: ...

    def get_movement(self, movement_id: str) -> FundMovement | None: ...

    def list_movements(self, user_id: str, *, limit: int = 20) -> list[FundMovement]: ...

    def list_open_movements(self, user_id: str = "") -> list[FundMovement]: ...

    def transition_movement(
        self, movement_id: str, from_statuses: list[str], to_status: str, fields: dict[str, Any]
    ) -> bool: ...

    def settle_movement(
        self,
        movement_id: str,
        from_statuses: list[str],
        to_status: str,
        fields: dict[str, Any],
        posting: ledger.Posting | None,
        release_hold_id: str,
    ) -> bool: ...

    def claim_lease(self, name: str, holder: str, ttl: timedelta) -> bool: ...


def _now_iso() -> str:
    return utc_clock.utc_now().astimezone(timezone.utc).isoformat()


def posting_payload(posting: ledger.Posting) -> dict[str, Any]:
    """The ``treasury_post`` arguments for ``posting``, minus the ``p_`` prefixes."""
    ledger.validate(posting)
    return {
        "posting_id": posting.posting_id,
        "kind": posting.kind,
        "user_id": posting.user_id,
        "entries": [entry.to_dict() for entry in posting.entries],
        "spend_hold_id": posting.spend_hold_id,
        "expected_versions": [
            {"account_id": account_id, "asset": ledger.ASSET_USDC, "version": int(version)}
            for account_id, version in posting.expected_versions
        ],
        "metadata": dict(posting.metadata),
    }


class MemoryTreasuryStore:
    """Local-dev stand-in: one process, gone on restart."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.ledger = ledger.Ledger()
        self._meta: dict[str, AccountRow] = {}
        self._movements: dict[str, FundMovement] = {}

    def _row(self, account_id: str) -> AccountRow | None:
        meta = self._meta.get(account_id)
        if meta is None:
            return None
        state = self.ledger.account(account_id)
        return replace(
            meta,
            balance_micros=state.balance_micros,
            held_micros=state.held_micros,
            version=state.version,
        )

    def ensure_account(
        self, account_id: str, *, venue: str, owner_kind: str, user_id: str = "", address: str = ""
    ) -> None:
        with self._lock:
            meta = self._meta.get(account_id)
            if meta is None:
                self._meta[account_id] = AccountRow(
                    account_id=account_id,
                    venue=venue,
                    owner_kind=owner_kind,
                    user_id=user_id,
                    address=address,
                )
                self.ledger.account(account_id)
            elif address and meta.address != address:
                meta.address = address

    def get_account(self, account_id: str) -> AccountRow | None:
        with self._lock:
            return self._row(account_id)

    def list_accounts(self, user_id: str) -> list[AccountRow]:
        with self._lock:
            rows = [self._row(a) for a, m in self._meta.items() if m.user_id == user_id]
            return sorted((r for r in rows if r is not None), key=lambda r: r.account_id)

    def list_user_ids(self) -> list[str]:
        with self._lock:
            return sorted({m.user_id for m in self._meta.values() if m.user_id})

    def record_sync(self, account_id: str, chain_micros: int) -> None:
        with self._lock:
            meta = self._meta.get(account_id)
            if meta is not None:
                meta.chain_balance_micros = int(chain_micros)
                meta.synced_at = _now_iso()

    def block_account(self, account_id: str, reason: str) -> None:
        with self._lock:
            meta = self._meta.get(account_id)
            if meta is not None and not meta.blocked_reason:
                meta.blocked_reason = reason or "blocked"

    def post(self, posting: ledger.Posting) -> bool:
        with self._lock:
            for entry in posting.entries:
                if entry.account_id not in self._meta:
                    raise ledger.LedgerError(f"unknown account {entry.account_id}")
            return self.ledger.post(posting)

    def place_hold(
        self, *, hold_id: str, account_id: str, micros: int, reason: str, ref: str = ""
    ) -> None:
        with self._lock:
            meta = self._meta.get(account_id)
            if meta is None:
                raise ledger.LedgerError(f"unknown account {account_id}")
            existing = self.ledger.holds.get(hold_id)
            if existing is None and meta.blocked_reason:
                raise AccountBlocked(f"{account_id} is blocked: {meta.blocked_reason}")
            hold = self.ledger.place_hold(
                hold_id=hold_id, account_id=account_id, micros=micros, reason=reason, ref=ref
            )
            if hold.status != ledger.HOLD_ACTIVE:
                raise ledger.LedgerError(f"hold {hold_id} is already {hold.status}")

    def release_hold(self, hold_id: str) -> bool:
        with self._lock:
            return self.ledger.release_hold(hold_id)

    def create_movement(self, movement: FundMovement) -> tuple[FundMovement, bool]:
        with self._lock:
            existing = self._movements.get(movement.movement_id)
            if existing is not None:
                return copy.deepcopy(existing), False
            now = _now_iso()
            stored = replace(movement, created_at=now, updated_at=now)
            self._movements[movement.movement_id] = stored
            return copy.deepcopy(stored), True

    def get_movement(self, movement_id: str) -> FundMovement | None:
        with self._lock:
            found = self._movements.get(movement_id)
            return copy.deepcopy(found) if found is not None else None

    def list_movements(self, user_id: str, *, limit: int = 20) -> list[FundMovement]:
        with self._lock:
            rows = [copy.deepcopy(m) for m in self._movements.values() if m.user_id == user_id]
        rows.sort(key=lambda m: m.created_at, reverse=True)
        return rows[:limit]

    def list_open_movements(self, user_id: str = "") -> list[FundMovement]:
        with self._lock:
            return [
                copy.deepcopy(m)
                for m in self._movements.values()
                if m.status in OPEN_STATUSES and (not user_id or m.user_id == user_id)
            ]

    def _transition(
        self, movement_id: str, from_statuses: list[str], to_status: str, fields: dict[str, Any]
    ) -> bool:
        movement = self._movements.get(movement_id)
        if movement is None or movement.status not in from_statuses:
            return False
        movement.status = to_status
        for key in ("tx_id", "signed_payload", "error"):
            if fields.get(key) is not None:
                setattr(movement, key, str(fields[key]))
        if fields.get("valid_until") is not None:
            movement.valid_until = int(fields["valid_until"])
        movement.metadata.update(dict(fields.get("metadata") or {}))
        if to_status == "signed":
            movement.attempts += 1
        movement.updated_at = _now_iso()
        return True

    def transition_movement(
        self, movement_id: str, from_statuses: list[str], to_status: str, fields: dict[str, Any]
    ) -> bool:
        with self._lock:
            return self._transition(movement_id, from_statuses, to_status, fields)

    def settle_movement(
        self,
        movement_id: str,
        from_statuses: list[str],
        to_status: str,
        fields: dict[str, Any],
        posting: ledger.Posting | None,
        release_hold_id: str,
    ) -> bool:
        with self._lock:
            movement = self._movements.get(movement_id)
            if movement is None or movement.status not in from_statuses:
                return False
            before = copy.deepcopy(movement)
            self._transition(movement_id, from_statuses, to_status, fields)
            try:
                if posting is not None:
                    self.post(posting)
            except Exception:
                self._movements[movement_id] = before
                raise
            if release_hold_id:
                self.ledger.release_hold(release_hold_id)
            return True

    def claim_lease(self, name: str, holder: str, ttl: timedelta) -> bool:
        return True


class SupabaseTreasuryStore:
    def __init__(self, url: str, service_key: str) -> None:
        base = url.rstrip("/")
        self._rest = f"{base}/rest/v1"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }

    # -- transport -------------------------------------------------------------

    def _rpc(self, name: str, args: dict[str, Any]) -> Any:
        resp = http_pool.post(
            f"{self._rest}/rpc/{name}", headers=self._headers, json=args, timeout=15.0
        )
        if resp.status_code >= 400:
            message = _error_message(resp)
            if "overdraw" in message:
                raise ledger.InsufficientFunds(message)
            raise ledger.LedgerError(f"{name}: {message}")
        return resp.json()

    def _get(self, table: str, params: dict[str, str]) -> list[dict[str, Any]]:
        resp = http_pool.get(
            f"{self._rest}/{table}", headers=self._headers, params=params, timeout=10.0
        )
        resp.raise_for_status()
        rows = resp.json()
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def _patch(self, table: str, params: dict[str, str], body: dict[str, Any]) -> None:
        resp = http_pool.patch(
            f"{self._rest}/{table}",
            headers={**self._headers, "Prefer": "return=minimal"},
            params=params,
            json=body,
            timeout=10.0,
        )
        resp.raise_for_status()

    # -- accounts --------------------------------------------------------------

    def ensure_account(
        self, account_id: str, *, venue: str, owner_kind: str, user_id: str = "", address: str = ""
    ) -> None:
        row: dict[str, Any] = {
            "account_id": account_id,
            "asset": ledger.ASSET_USDC,
            "venue": venue,
            "owner_kind": owner_kind,
            "user_id": user_id or None,
        }
        if address:
            row["address"] = address
        resp = http_pool.post(
            f"{self._rest}/treasury_accounts",
            headers={**self._headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
            params={"on_conflict": "account_id,asset"},
            json=[row],
            timeout=10.0,
        )
        resp.raise_for_status()

    def get_account(self, account_id: str) -> AccountRow | None:
        rows = self._get(
            "treasury_accounts",
            {"account_id": f"eq.{account_id}", "asset": f"eq.{ledger.ASSET_USDC}", "limit": "1"},
        )
        return AccountRow.from_row(rows[0]) if rows else None

    def list_accounts(self, user_id: str) -> list[AccountRow]:
        rows = self._get(
            "treasury_accounts",
            {"user_id": f"eq.{user_id}", "order": "account_id.asc"},
        )
        return [AccountRow.from_row(r) for r in rows]

    def list_user_ids(self) -> list[str]:
        # PostgREST caps a response at max-rows (1000 on Supabase); page through.
        users: set[str] = set()
        offset = 0
        while True:
            rows = self._get(
                "treasury_accounts",
                {
                    "owner_kind": "eq.user",
                    "select": "user_id",
                    "order": "account_id.asc",
                    "limit": str(_PAGE),
                    "offset": str(offset),
                },
            )
            users.update(str(r.get("user_id") or "") for r in rows)
            if len(rows) < _PAGE:
                return sorted(users - {""})
            offset += _PAGE

    def record_sync(self, account_id: str, chain_micros: int) -> None:
        self._patch(
            "treasury_accounts",
            {"account_id": f"eq.{account_id}", "asset": f"eq.{ledger.ASSET_USDC}"},
            {"chain_balance_micros": int(chain_micros), "synced_at": _now_iso()},
        )

    def block_account(self, account_id: str, reason: str) -> None:
        # Only the first reason sticks: the cause, not the latest symptom.
        self._patch(
            "treasury_accounts",
            {
                "account_id": f"eq.{account_id}",
                "asset": f"eq.{ledger.ASSET_USDC}",
                "blocked_reason": "is.null",
            },
            {"blocked_reason": reason or "blocked", "blocked_at": _now_iso()},
        )

    # -- ledger ----------------------------------------------------------------

    def post(self, posting: ledger.Posting) -> bool:
        payload = posting_payload(posting)
        result = self._rpc("treasury_post", {f"p_{k}": v for k, v in payload.items()})
        if isinstance(result, dict) and result.get("reason") == "version_conflict":
            raise ledger.LedgerError(f"posting {posting.posting_id}: version conflict")
        return bool(isinstance(result, dict) and result.get("inserted"))

    def place_hold(
        self, *, hold_id: str, account_id: str, micros: int, reason: str, ref: str = ""
    ) -> None:
        result = self._rpc(
            "treasury_place_hold",
            {
                "p_hold_id": hold_id,
                "p_account_id": account_id,
                "p_asset": ledger.ASSET_USDC,
                "p_amount_micros": int(micros),
                "p_reason": reason,
                "p_ref": ref,
            },
        )
        if isinstance(result, dict) and result.get("placed"):
            return
        why = str((result or {}).get("reason") or "refused") if isinstance(result, dict) else "refused"
        available = int((result or {}).get("available_micros") or 0) if isinstance(result, dict) else 0
        if why == "blocked":
            raise AccountBlocked(f"{account_id} is blocked")
        if why == "insufficient":
            raise ledger.InsufficientFunds(
                f"{account_id} has {ledger.format_usd(available)} available, "
                f"{ledger.format_usd(int(micros))} requested"
            )
        raise ledger.LedgerError(f"hold {hold_id} was not placed: {why}")

    def release_hold(self, hold_id: str) -> bool:
        return self._rpc("treasury_release_hold", {"p_hold_id": hold_id}) is True

    # -- movements -------------------------------------------------------------

    def create_movement(self, movement: FundMovement) -> tuple[FundMovement, bool]:
        resp = http_pool.post(
            f"{self._rest}/fund_movements",
            headers={**self._headers, "Prefer": "resolution=ignore-duplicates,return=representation"},
            params={"on_conflict": "movement_id"},
            json=[movement.to_row()],
            timeout=10.0,
        )
        resp.raise_for_status()
        created = resp.json()
        if isinstance(created, list) and created:
            return FundMovement.from_row(created[0]), True
        existing = self.get_movement(movement.movement_id)
        if existing is None:
            raise ledger.LedgerError(f"movement {movement.movement_id} was neither created nor found")
        return existing, False

    def get_movement(self, movement_id: str) -> FundMovement | None:
        rows = self._get("fund_movements", {"movement_id": f"eq.{movement_id}", "limit": "1"})
        return FundMovement.from_row(rows[0]) if rows else None

    def list_movements(self, user_id: str, *, limit: int = 20) -> list[FundMovement]:
        rows = self._get(
            "fund_movements",
            {"user_id": f"eq.{user_id}", "order": "created_at.desc", "limit": str(int(limit))},
        )
        return [FundMovement.from_row(r) for r in rows]

    def list_open_movements(self, user_id: str = "") -> list[FundMovement]:
        params = {"status": f"in.({','.join(sorted(OPEN_STATUSES))})", "order": "created_at.asc"}
        if user_id:
            params["user_id"] = f"eq.{user_id}"
        return [FundMovement.from_row(r) for r in self._get("fund_movements", params)]

    def transition_movement(
        self, movement_id: str, from_statuses: list[str], to_status: str, fields: dict[str, Any]
    ) -> bool:
        return (
            self._rpc(
                "treasury_transition_movement",
                {
                    "p_movement_id": movement_id,
                    "p_from_statuses": list(from_statuses),
                    "p_to_status": to_status,
                    "p_fields": _movement_fields(fields),
                },
            )
            is True
        )

    def settle_movement(
        self,
        movement_id: str,
        from_statuses: list[str],
        to_status: str,
        fields: dict[str, Any],
        posting: ledger.Posting | None,
        release_hold_id: str,
    ) -> bool:
        return (
            self._rpc(
                "treasury_settle_movement",
                {
                    "p_movement_id": movement_id,
                    "p_from_statuses": list(from_statuses),
                    "p_to_status": to_status,
                    "p_fields": _movement_fields(fields),
                    "p_posting": posting_payload(posting) if posting is not None else None,
                    "p_release_hold_id": release_hold_id or "",
                },
            )
            is True
        )

    def claim_lease(self, name: str, holder: str, ttl: timedelta) -> bool:
        # The lease table and function are generic; the market refresher uses
        # the same pair under its own name.
        resp = http_pool.post(
            f"{self._rest}/rpc/claim_market_data_lease",
            headers=self._headers,
            json={"p_lease_name": name, "p_holder": holder, "p_ttl_seconds": int(ttl.total_seconds())},
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json() is True


def _movement_fields(fields: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("tx_id", "signed_payload", "error"):
        if fields.get(key) is not None:
            out[key] = str(fields[key])
    if fields.get("valid_until") is not None:
        out["valid_until"] = str(int(fields["valid_until"]))
    if fields.get("metadata"):
        out["metadata"] = dict(fields["metadata"])
    return out


def _error_message(resp: Any) -> str:
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        body = None
    if isinstance(body, dict):
        return str(body.get("message") or body.get("error") or body)[:300]
    return f"HTTP {getattr(resp, 'status_code', '?')}"


_store: TreasuryStore | None = None
_store_lock = threading.Lock()


def get_treasury_store() -> TreasuryStore:
    global _store
    with _store_lock:
        if _store is None:
            url = (os.getenv("SUPABASE_URL") or "").strip()
            service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
            if url and service_key:
                _store = SupabaseTreasuryStore(url, service_key)
                logger.info("treasury: Supabase store (%s)", url)
            else:
                _store = MemoryTreasuryStore()
                logger.info("treasury: in-process store")
        return _store


def set_treasury_store(store: TreasuryStore | None) -> None:
    """Install ``store`` for this process (tests); None rebuilds from the env."""
    global _store
    with _store_lock:
        _store = store


__all__ = [
    "AccountBlocked",
    "AccountRow",
    "MemoryTreasuryStore",
    "SupabaseTreasuryStore",
    "TreasuryStore",
    "get_treasury_store",
    "posting_payload",
    "set_treasury_store",
]
