"""Supabase persistence for account-level Stripe subscription and CP state."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

import httpx

from billing.cp_wallet import CpReservation, CpWallet, DuplicateLedgerError, InsufficientCpError

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SupabaseBillingStore:
    """Small synchronous REST client matching the existing profile store style."""

    def __init__(self, url: str, service_key: str) -> None:
        base = f"{url.rstrip('/')}/rest/v1"
        self._profiles_endpoint = f"{base}/user_profiles"
        self._wallets_endpoint = f"{base}/cp_wallets"
        self._ledger_endpoint = f"{base}/cp_ledger"
        self._reservations_endpoint = f"{base}/cp_reservations"
        self._payments_endpoint = f"{base}/cp_payments"
        self._jobs_endpoint = f"{base}/cp_lifecycle_jobs"
        self._usage_endpoint = f"{base}/cp_usage"
        self._topups_endpoint = f"{base}/cp_topups"
        self._rpc_base = f"{url.rstrip('/')}/rest/v1/rpc"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }
        # Module-level httpx.get/post/patch open a new connection every call.
        # This store sits on the ingestion path via charge_incoming_event, so a
        # keep-alive pool matters here. httpx.Client is thread-safe and
        # get_billing_store caches one instance per process; every call site
        # keeps passing its own timeout=.
        self._client = httpx.Client(
            limits=httpx.Limits(
                max_connections=_env_int("BILLING_HTTP_MAX_CONNECTIONS", 20),
                max_keepalive_connections=_env_int(
                    "BILLING_HTTP_MAX_KEEPALIVE_CONNECTIONS", 10
                ),
                keepalive_expiry=_env_float("BILLING_HTTP_KEEPALIVE_EXPIRY_S", 300.0),
            ),
        )

    def close(self) -> None:
        """Release the pool. Only for process shutdown or test teardown."""
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass

    def get_by_user_id(self, user_id: str) -> dict[str, Any] | None:
        return self._get_profile({"user_id": f"eq.{user_id}"})

    def get_by_stripe_customer_id(self, customer_id: str) -> dict[str, Any] | None:
        if not customer_id:
            return None
        return self._get_profile({"stripe_customer_id": f"eq.{customer_id}"})

    def _get_profile(self, params: dict[str, str]) -> dict[str, Any] | None:
        resp = self._client.get(
            self._profiles_endpoint,
            headers=self._headers,
            params={**params, "select": "*", "limit": "1"},
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            return None
        row = rows[0]
        return row if isinstance(row, dict) else None

    def upsert_subscription_fields(
        self, user_id: str, **fields: Any
    ) -> dict[str, Any] | None:
        """Update only billing columns for an existing canonical profile row."""
        allowed = {
            "stripe_customer_id",
            "stripe_subscription_id",
            "subscription_status",
            "subscription_price_id",
            "subscription_current_period_end",
            "subscription_cancel_at_period_end",
            "subscription_updated_at",
        }
        payload = {key: value for key, value in fields.items() if key in allowed}
        payload["subscription_updated_at"] = payload.get(
            "subscription_updated_at", _utc_now_iso()
        )
        resp = self._client.patch(
            self._profiles_endpoint,
            headers={**self._headers, "Prefer": "return=representation"},
            params={"user_id": f"eq.{user_id}"},
            json=payload,
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return None

    def _rpc(self, name: str, body: dict[str, Any]) -> Any:
        resp = self._client.post(
            f"{self._rpc_base}/{name}",
            headers=self._headers,
            json=body,
            timeout=20.0,
        )
        text = resp.text or ""
        if resp.status_code >= 400:
            lowered = text.lower()
            if "insufficient_cp" in lowered:
                raise InsufficientCpError()
            if "duplicate" in lowered or resp.status_code == 409:
                raise DuplicateLedgerError(text[:300])
            raise RuntimeError(f"rpc {name} failed: {resp.status_code} {text[:300]}")
        if not resp.content:
            return None
        return resp.json()

    # ---- Option A (db_updation.md): running balance + billable RPCs ----

    def get_profile_balance(self, user_id: str) -> dict[str, Any] | None:
        """The running CP balance stored on ``user_profiles``.

        Option A keeps the wallet on the 1-row-per-user profile and appends
        cp_usage/cp_topups rows via the record_billable_* RPCs. Returns None
        when the columns are gone (pre-Option-A deployment), so callers fall
        back to the classic wallet store.
        """
        resp = self._client.get(
            self._profiles_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "select": (
                    "user_id,available_millicp,lifetime_credited_millicp,"
                    "lifetime_consumed_millicp,balance_updated_at"
                ),
                "limit": "1",
            },
            timeout=10.0,
        )
        if resp.status_code >= 400:
            return None
        rows = resp.json()
        if not rows or not isinstance(rows[0], dict):
            return None
        if "available_millicp" not in rows[0]:
            return None
        return {
            "user_id": str(rows[0].get("user_id") or ""),
            "available_millicp": int(rows[0].get("available_millicp") or 0),
            "lifetime_credited_millicp": int(
                rows[0].get("lifetime_credited_millicp") or 0
            ),
            "lifetime_consumed_millicp": int(
                rows[0].get("lifetime_consumed_millicp") or 0
            ),
            "balance_updated_at": str(rows[0].get("balance_updated_at") or ""),
        }

    @staticmethod
    def _rpc_args(kwargs: dict[str, Any]) -> dict[str, Any]:
        """Normalize keywords to the ``p_``-prefixed RPC parameter names."""
        out: dict[str, Any] = {}
        for key, value in kwargs.items():
            out[key if key.startswith("p_") else f"p_{key}"] = value
        return out

    def rpc_record_billable_trigger_event(
        self, *, trigger_id: str, source_event_id: str, **kwargs: Any
    ) -> Any:
        return self._rpc(
            "record_billable_trigger_event",
            {"p_trigger_id": trigger_id, "p_source_event_id": source_event_id, **kwargs},
        )

    def rpc_record_billable_wake(self, **kwargs: Any) -> Any:
        return self._rpc("record_billable_wake", self._rpc_args(kwargs))

    def rpc_record_cp_topup(self, **kwargs: Any) -> Any:
        return self._rpc("record_cp_topup", self._rpc_args(kwargs))

    def rpc_record_cp_onboarding_grant(self, **kwargs: Any) -> Any:
        return self._rpc("record_cp_onboarding_grant", self._rpc_args(kwargs))

    def rpc_credit_due_monthly_cp_allowances(self) -> Any:
        return self._rpc("credit_due_monthly_cp_allowances", {})

    def rpc_record_cp_access_grant(self, **kwargs: Any) -> Any:
        return self._rpc("record_cp_access_grant", self._rpc_args(kwargs))

    def get_wallet(self, user_id: str) -> CpWallet | None:
        resp = self._client.get(
            self._wallets_endpoint,
            headers=self._headers,
            params={"user_id": f"eq.{user_id}", "select": "*", "limit": "1"},
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows or not isinstance(rows[0], dict):
            return None
        return CpWallet.from_dict(rows[0])

    def upsert_wallet(self, wallet: CpWallet) -> CpWallet:
        payload = wallet.to_dict()
        resp = self._client.post(
            self._wallets_endpoint,
            headers={
                **self._headers,
                "Prefer": "resolution=merge-duplicates,return=representation",
            },
            params={"on_conflict": "user_id"},
            json=payload,
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return CpWallet.from_dict(rows[0])
        return wallet

    def get_ledger_by_idempotency(
        self, user_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        resp = self._client.get(
            self._ledger_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "idempotency_key": f"eq.{idempotency_key}",
                "select": "*",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows or not isinstance(rows[0], dict):
            return None
        return rows[0]

    def insert_ledger(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = dict(row)
        if "units" in payload:
            payload["units_json"] = payload.pop("units")
        resp = self._client.post(
            self._ledger_endpoint,
            headers={**self._headers, "Prefer": "return=representation"},
            json=[payload],
            timeout=10.0,
        )
        if resp.status_code == 409:
            raise DuplicateLedgerError("ledger idempotency key already exists")
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            out = dict(rows[0])
            if "units_json" in out and "units" not in out:
                out["units"] = out.get("units_json") or {}
            return out
        return payload

    def list_ledger(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        resp = self._client.get(
            self._ledger_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "select": "*",
                "order": "created_at.desc",
                "limit": str(max(1, min(int(limit), 200))),
                "offset": str(max(0, int(offset))),
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        raw = resp.json()
        rows = raw if isinstance(raw, list) else []
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            item = dict(row)
            if "units_json" in item and "units" not in item:
                item["units"] = item.get("units_json") or {}
            out.append(item)
        return out

    def usage_by_service(self, user_id: str) -> list[dict[str, Any]]:
        """Debited millicp per service over the whole ledger.

        An RPC because PostgREST cannot GROUP BY over REST, and the billing
        donut needs the real total — it used to aggregate only the loaded page.
        """
        rows = self._rpc("cp_usage_by_service", {"p_user_id": user_id})
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    def list_cp_usage(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        resp = self._client.get(
            self._usage_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "select": "*",
                "order": "created_at.desc",
                "limit": str(max(1, min(int(limit), 10_000))),
                "offset": str(max(0, int(offset))),
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        raw = resp.json()
        rows = raw if isinstance(raw, list) else []
        return [row for row in rows if isinstance(row, dict)]

    def list_cp_topups(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        resp = self._client.get(
            self._topups_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "select": "*",
                "order": "created_at.desc",
                "limit": str(max(1, min(int(limit), 200))),
                "offset": str(max(0, int(offset))),
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        raw = resp.json()
        rows = raw if isinstance(raw, list) else []
        return [row for row in rows if isinstance(row, dict)]

    def get_reservation_by_idempotency(
        self, user_id: str, idempotency_key: str
    ) -> CpReservation | None:
        resp = self._client.get(
            self._reservations_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "idempotency_key": f"eq.{idempotency_key}",
                "select": "*",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows or not isinstance(rows[0], dict):
            return None
        return CpReservation(**_reservation_fields(rows[0]))

    def get_reservation(self, reservation_id: str) -> CpReservation | None:
        resp = self._client.get(
            self._reservations_endpoint,
            headers=self._headers,
            params={
                "reservation_id": f"eq.{reservation_id}",
                "select": "*",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows or not isinstance(rows[0], dict):
            return None
        return CpReservation(**_reservation_fields(rows[0]))

    def upsert_reservation(self, reservation: CpReservation) -> CpReservation:
        payload = reservation.to_dict()
        resp = self._client.post(
            self._reservations_endpoint,
            headers={
                **self._headers,
                "Prefer": "resolution=merge-duplicates,return=representation",
            },
            params={"on_conflict": "reservation_id"},
            json=payload,
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return CpReservation(**_reservation_fields(rows[0]))
        return reservation

    def insert_payment(self, row: dict[str, Any]) -> dict[str, Any]:
        resp = self._client.post(
            self._payments_endpoint,
            headers={**self._headers, "Prefer": "return=representation"},
            json=[row],
            timeout=10.0,
        )
        if resp.status_code == 409:
            session_id = str(row.get("stripe_session_id") or "")
            intent_id = str(row.get("stripe_payment_intent_id") or "")
            existing = (
                self.get_payment_by_session(session_id)
                if session_id
                else self.get_payment_by_intent(intent_id)
            )
            return existing or dict(row)
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return dict(row)

    def get_payment_by_session(self, session_id: str) -> dict[str, Any] | None:
        if not session_id:
            return None
        resp = self._client.get(
            self._payments_endpoint,
            headers=self._headers,
            params={
                "stripe_session_id": f"eq.{session_id}",
                "select": "*",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows or not isinstance(rows[0], dict):
            return None
        return rows[0]

    def get_payment_by_intent(self, intent_id: str) -> dict[str, Any] | None:
        if not intent_id:
            return None
        resp = self._client.get(
            self._payments_endpoint,
            headers=self._headers,
            params={
                "stripe_payment_intent_id": f"eq.{intent_id}",
                "select": "*",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows or not isinstance(rows[0], dict):
            return None
        return rows[0]

    def update_payment(self, payment_id: str, **fields: Any) -> dict[str, Any] | None:
        resp = self._client.patch(
            self._payments_endpoint,
            headers={**self._headers, "Prefer": "return=representation"},
            params={"payment_id": f"eq.{payment_id}"},
            json=fields,
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return None

    def list_payments(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        resp = self._client.get(
            self._payments_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "select": "*",
                "order": "created_at.desc",
                "limit": str(max(1, min(int(limit), 200))),
                "offset": str(max(0, int(offset))),
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def rpc_apply_credit(self, **kwargs: Any) -> dict[str, Any]:
        return self._rpc(
            "cp_apply_credit",
            {
                "p_user_id": kwargs.get("user_id"),
                "p_millicp": int(kwargs.get("millicp") or 0),
                "p_meter_key": kwargs.get("meter_key"),
                "p_idempotency_key": kwargs.get("idempotency_key"),
                "p_agent_id": kwargs.get("agent_id") or "",
                "p_external_ref": kwargs.get("external_ref") or "",
                "p_units": dict(kwargs.get("units") or {}),
                "p_metadata": dict(kwargs.get("metadata") or {}),
                "p_lifetime_granted": bool(kwargs.get("lifetime_granted")),
            },
        )

    def rpc_apply_debit(self, **kwargs: Any) -> dict[str, Any]:
        return self._rpc(
            "cp_apply_debit",
            {
                "p_user_id": kwargs.get("user_id"),
                "p_millicp": int(kwargs.get("millicp") or 0),
                "p_meter_key": kwargs.get("meter_key"),
                "p_idempotency_key": kwargs.get("idempotency_key"),
                "p_agent_id": kwargs.get("agent_id") or "",
                "p_external_ref": kwargs.get("external_ref") or "",
                "p_units": dict(kwargs.get("units") or {}),
                "p_metadata": dict(kwargs.get("metadata") or {}),
                "p_allow_negative": bool(kwargs.get("allow_negative")),
                "p_enforce": bool(kwargs.get("enforce", True)),
            },
        )

    def rpc_reserve(self, **kwargs: Any) -> dict[str, Any]:
        return self._rpc(
            "cp_reserve",
            {
                "p_user_id": kwargs.get("user_id"),
                "p_millicp": int(kwargs.get("millicp") or 0),
                "p_meter_key": kwargs.get("meter_key"),
                "p_idempotency_key": kwargs.get("idempotency_key"),
                "p_agent_id": kwargs.get("agent_id") or "",
                "p_enforce": bool(kwargs.get("enforce", True)),
                "p_metadata": dict(kwargs.get("metadata") or {}),
            },
        )

    def rpc_finalize(self, **kwargs: Any) -> dict[str, Any]:
        return self._rpc(
            "cp_finalize",
            {
                "p_reservation_id": kwargs.get("reservation_id"),
                "p_actual_millicp": int(kwargs.get("actual_millicp") or 0),
                "p_units": dict(kwargs.get("units") or {}),
                "p_metadata": dict(kwargs.get("metadata") or {}),
                "p_external_ref": kwargs.get("external_ref") or "",
                "p_allow_negative": bool(kwargs.get("allow_negative")),
                "p_enforce": bool(kwargs.get("enforce", True)),
            },
        )

    def rpc_release(self, **kwargs: Any) -> dict[str, Any]:
        return self._rpc(
            "cp_release",
            {"p_reservation_id": kwargs.get("reservation_id")},
        )

    def rpc_credit_topup(self, **kwargs: Any) -> dict[str, Any]:
        return self._rpc(
            "cp_credit_topup",
            {
                "p_user_id": kwargs.get("user_id"),
                "p_millicp": int(kwargs.get("millicp") or 0),
                "p_session_id": kwargs.get("session_id") or "",
                "p_payment_intent_id": kwargs.get("payment_intent_id") or "",
                "p_event_id": kwargs.get("event_id") or "",
                "p_amount_cents": int(kwargs.get("amount_cents") or 0),
                "p_currency": kwargs.get("currency") or "usd",
                "p_receipt_url": kwargs.get("receipt_url") or "",
                "p_label": kwargs.get("label") or "",
                "p_idempotency_key": kwargs.get("idempotency_key") or "",
            },
        )

    def rpc_reverse_topup(self, **kwargs: Any) -> dict[str, Any]:
        return self._rpc(
            "cp_reverse_topup",
            {
                "p_user_id": kwargs.get("user_id"),
                "p_payment_id": kwargs.get("payment_id"),
                "p_event_id": kwargs.get("event_id") or "",
                "p_status": kwargs.get("status"),
                "p_millicp": int(kwargs.get("millicp") or 0),
            },
        )

    def upsert_lifecycle_job(
        self, user_id: str, action: str, wallet_version: int
    ) -> dict[str, Any]:
        payload = {
            "job_id": f"clj-{user_id}-{action}-{int(wallet_version)}",
            "user_id": user_id,
            "action": action,
            "wallet_version": int(wallet_version),
            "status": "pending",
        }
        resp = self._client.post(
            self._jobs_endpoint,
            headers={
                **self._headers,
                "Prefer": "resolution=ignore-duplicates,return=representation",
            },
            json=[payload],
            timeout=10.0,
        )
        if resp.status_code == 409:
            return payload
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return payload

    def list_pending_lifecycle_jobs(
        self, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {
            "status": "eq.pending",
            "select": "*",
            "order": "created_at.asc",
            "limit": "200",
        }
        if user_id:
            params["user_id"] = f"eq.{user_id}"
        resp = self._client.get(
            self._jobs_endpoint,
            headers=self._headers,
            params=params,
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def mark_lifecycle_job(
        self, job_id: str, *, status: str = "done"
    ) -> dict[str, Any] | None:
        resp = self._client.patch(
            self._jobs_endpoint,
            headers={**self._headers, "Prefer": "return=representation"},
            params={"job_id": f"eq.{job_id}"},
            json={"status": status, "processed_at": _utc_now_iso()},
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return None

    def list_unfinalized_reservations(self, *, limit: int = 200) -> list[dict[str, Any]]:
        resp = self._client.get(
            self._reservations_endpoint,
            headers=self._headers,
            params={
                "status": "eq.held",
                "select": "*",
                "order": "created_at.asc",
                "limit": str(max(1, min(int(limit), 500))),
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def list_wallets_below_floor(self, floor_millicp: int) -> list[dict[str, Any]]:
        resp = self._client.get(
            self._wallets_endpoint,
            headers=self._headers,
            params={
                "available_millicp": f"lt.{int(floor_millicp)}",
                "select": "*",
                "limit": "500",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _reservation_fields(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "reservation_id": str(row.get("reservation_id") or ""),
        "user_id": str(row.get("user_id") or ""),
        "agent_id": str(row.get("agent_id") or ""),
        "millicp": int(row.get("millicp") or 0),
        "meter_key": str(row.get("meter_key") or ""),
        "idempotency_key": str(row.get("idempotency_key") or ""),
        "status": str(row.get("status") or "held"),
        "rate_card_version": str(row.get("rate_card_version") or "v1"),
        "metadata": dict(row.get("metadata") or {})
        if isinstance(row.get("metadata"), dict)
        else {},
        "created_at": str(row.get("created_at") or ""),
    }


_store: SupabaseBillingStore | None = None


def get_billing_store() -> SupabaseBillingStore | None:
    """Return the service-role billing store when Supabase is configured."""
    global _store
    url = (os.getenv("SUPABASE_URL") or "").strip()
    service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not url or not service_key:
        logger.warning(
            "Stripe billing persistence is unavailable: Supabase service credentials are not set"
        )
        return None
    if _store is None:
        _store = SupabaseBillingStore(url, service_key)
        logger.info("billing: Supabase store (%s)", url)
    return _store


def get_cp_store() -> Any | None:
    """CP wallet store. Tests monkeypatch this; production uses Supabase.

    The 20260918170000 v2 rebuild removed ``cp_wallets``. A missing table is
    the current schema: reservations stay in-process and the durable balance
    is ``user_profiles`` plus ``cp_usage`` / ``cp_topups``. That 404 is quiet.
    Any other probe failure is logged, then the same hybrid store is used.
    """
    url = (os.getenv("SUPABASE_URL") or "").strip()
    service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not url or not service_key:
        return None
    store = get_billing_store()
    if store is None:
        return None
    try:
        resp = store._client.get(
            store._wallets_endpoint,
            headers=store._headers,
            params={"select": "user_id", "limit": "1"},
            timeout=10.0,
        )
        if resp.status_code < 400:
            return store
        if resp.status_code != 404:
            logger.warning(
                "cp_wallets probe failed (HTTP %s); using in-process wallet "
                "+ durable profile balance",
                resp.status_code,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("cp_wallets probe failed (%s); using in-process wallet", exc)
    return _hybrid_cp_store(store)


_hybrid_cp: Any | None = None
_memory_cp: Any | None = None


class HybridCpStore:
    """Memory wallet protocol + durable Option-A surface.

    Reservation/enforcement state stays in-process (missing cp_wallets), while
    balance reads and billable-record calls go through the durable
    user_profiles / cp_usage / cp_topups RPC surface. Attribute lookup falls
    through to the in-memory wallet, so the whole CpStore protocol keeps
    working unchanged.
    """

    def __init__(self, memory: Any, durable: Any | None) -> None:
        self._memory = memory
        self._durable = durable

    def __getattr__(self, name: str) -> Any:
        return getattr(self._memory, name)

    def get_wallet(self, user_id: str) -> CpWallet | None:
        """Spendable CP is the profile balance, minus holds still open in memory.

        ``cp_wallets`` is gone, so the in-process wallet starts empty. Reserve
        used to treat that empty wallet as the balance and refuse a funded
        account. Holds stay in memory; the number they move is the durable
        ``user_profiles.available_millicp``.
        """
        memory = self._memory.get_wallet(user_id)
        balance: dict[str, Any] | None = None
        if self._durable is not None:
            try:
                raw = self._durable.get_profile_balance(user_id)
            except Exception:  # noqa: BLE001 - a profile miss falls back to memory
                raw = None
            if isinstance(raw, dict) and "available_millicp" in raw:
                balance = raw
        if balance is None:
            return memory
        reserved = int(memory.reserved_millicp) if memory is not None else 0
        return CpWallet(
            user_id=str(balance.get("user_id") or user_id),
            available_millicp=int(balance["available_millicp"]) - reserved,
            reserved_millicp=reserved,
            lifetime_granted_millicp=int(balance.get("lifetime_credited_millicp") or 0),
            lifetime_spent_millicp=int(balance.get("lifetime_consumed_millicp") or 0),
            created_at=str(balance.get("balance_updated_at") or ""),
            updated_at=str(balance.get("balance_updated_at") or ""),
        )

    def get_profile_balance(self, user_id: str) -> dict[str, Any] | None:
        if self._durable is None:
            return None
        return self._durable.get_profile_balance(user_id)

    def _durable_rpc(self, name: str, **kwargs: Any) -> Any:
        if self._durable is None:
            raise RuntimeError("durable billing store is not configured")
        caller = getattr(self._durable, name, None)
        if not callable(caller):
            raise RuntimeError(f"{name} is not available on the durable store")
        return caller(**kwargs)

    def rpc_record_billable_wake(self, **kwargs: Any) -> Any:
        return self._durable_rpc("rpc_record_billable_wake", **kwargs)

    def rpc_record_billable_trigger_event(self, **kwargs: Any) -> Any:
        return self._durable_rpc("rpc_record_billable_trigger_event", **kwargs)

    def rpc_record_cp_topup(self, **kwargs: Any) -> Any:
        return self._durable_rpc("rpc_record_cp_topup", **kwargs)

    def rpc_record_cp_onboarding_grant(self, **kwargs: Any) -> Any:
        return self._durable_rpc("rpc_record_cp_onboarding_grant", **kwargs)

    def rpc_record_cp_access_grant(self, **kwargs: Any) -> Any:
        return self._durable_rpc("rpc_record_cp_access_grant", **kwargs)

    def list_cp_usage(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        if self._durable is None:
            return []
        return self._durable.list_cp_usage(user_id, limit=limit, offset=offset)

    def list_cp_topups(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        if self._durable is None:
            return []
        return self._durable.list_cp_topups(user_id, limit=limit, offset=offset)


def _memory_cp_store() -> Any:
    global _memory_cp
    if _memory_cp is None:
        # Imported lazily to avoid a module-level billing<->wallet cycle.
        from billing.cp_wallet import MemoryCpStore

        _memory_cp = MemoryCpStore()
        logger.info("billing: in-process CP wallet (MemoryCpStore)")
    return _memory_cp


def _hybrid_cp_store(durable: Any) -> Any:
    global _hybrid_cp
    if _hybrid_cp is None:
        _hybrid_cp = HybridCpStore(_memory_cp_store(), durable)
        logger.info("billing: hybrid CP wallet (memory protocol + Option-A durable)")
    return _hybrid_cp
