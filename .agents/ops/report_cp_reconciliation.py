#!/usr/bin/env python3
"""Report CP wallet drift. Never auto-correct.

Checks purchased millicp vs paid webhook payments, wallet vs ledger,
unfinalized reservations, accounts below the 50 CP floor, and unprocessed
Stripe events older than the service window.

    python .agents/ops/report_cp_reconciliation.py --dry-run
    python .agents/ops/report_cp_reconciliation.py
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "app"))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env", override=True)


def _iso_hours_ago(hours: float) -> str:
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    return when.isoformat()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="same report; this script never writes",
    )
    parser.add_argument(
        "--stale-hours",
        type=float,
        default=1.0,
        help="unprocessed Stripe events older than this many hours are alerts",
    )
    args = parser.parse_args()
    del args.dry_run  # report-only; flag exists so the ops contract is uniform

    from billing.rates import AGENT_FLOOR_MILLICP, TOPUP_MILLICP
    from billing.store import get_billing_store, get_cp_store

    store = get_cp_store()
    billing = get_billing_store()
    if store is None or billing is None:
        print("Supabase billing store is not configured", file=sys.stderr)
        return 2

    alerts: list[str] = []

    below = store.list_wallets_below_floor(AGENT_FLOOR_MILLICP)
    if below:
        alerts.append(f"accounts_below_floor={len(below)}")
        for row in below[:20]:
            print(
                f"below_floor user={row.get('user_id')} "
                f"available_millicp={row.get('available_millicp')}"
            )

    held = store.list_unfinalized_reservations()
    if held:
        alerts.append(f"unfinalized_reservations={len(held)}")
        for row in held[:20]:
            print(
                f"held reservation={row.get('reservation_id')} "
                f"user={row.get('user_id')} millicp={row.get('millicp')}"
            )

    stale = billing.list_unprocessed_webhook_events(
        older_than_iso=_iso_hours_ago(args.stale_hours)
    )
    if stale:
        alerts.append(f"unprocessed_stripe_events={len(stale)}")
        for row in stale[:20]:
            print(
                f"unprocessed event={row.get('event_id')} type={row.get('event_type')} "
                f"received_at={row.get('received_at')}"
            )

    # Wallet vs ledger: sample wallets whose lifetime_spent + available + reserved
    # should be reconcilable against granted. Report mismatches, do not write.
    wallets_endpoint = getattr(store, "_wallets_endpoint", "")
    if wallets_endpoint:
        import httpx

        resp = httpx.get(
            wallets_endpoint,
            headers=store._headers,
            params={"select": "*", "limit": "500"},
            timeout=20.0,
        )
        resp.raise_for_status()
        wallets = [row for row in resp.json() if isinstance(row, dict)]
        for wallet in wallets:
            user_id = str(wallet.get("user_id") or "")
            ledger = store.list_ledger(user_id, limit=200, offset=0)
            credit = sum(
                int(row.get("millicp") or 0)
                for row in ledger
                if row.get("direction") == "credit"
            )
            debit = sum(
                int(row.get("millicp") or 0)
                for row in ledger
                if row.get("direction") == "debit"
            )
            granted = int(wallet.get("lifetime_granted_millicp") or 0)
            spent = int(wallet.get("lifetime_spent_millicp") or 0)
            payments = store.list_payments(user_id, limit=200, offset=0)
            purchased = sum(
                int(row.get("millicp") or 0)
                for row in payments
                if str(row.get("status") or "") == "paid"
            )
            if granted and credit and granted != credit:
                alerts.append(f"wallet_vs_ledger_grant user={user_id}")
                print(
                    f"grant_mismatch user={user_id} wallet={granted} ledger_credit={credit}"
                )
            if spent and debit and spent != debit:
                alerts.append(f"wallet_vs_ledger_spent user={user_id}")
                print(
                    f"spent_mismatch user={user_id} wallet={spent} ledger_debit={debit}"
                )
            if purchased and purchased % TOPUP_MILLICP != 0:
                alerts.append(f"purchased_not_pack_aligned user={user_id}")
                print(f"purchased_millicp={purchased} user={user_id}")

    # Option A (db_updation.md): running balance on user_profiles vs the
    # append-only sum of cp_topups credits minus finalized cp_usage debits.
    _report_profile_vs_usage_reconciliation(store, alerts)

    if alerts:
        print(f"ALERT {len(alerts)} issue(s): {', '.join(alerts[:12])}")
        return 1
    print("ok: no CP reconciliation alerts")
    return 0


def _report_profile_vs_usage_reconciliation(store: Any, alerts: list[str]) -> None:
    """Profile running balance vs cp_topups − cp_usage, read-only."""
    reader = getattr(store, "get_profile_balance", None)
    if not callable(reader):
        return
    base = ""
    for name in ("_profiles_endpoint",):
        base = getattr(store, name, "") or base
    if not base:
        return
    import httpx

    resp = httpx.get(
        base,
        headers=store._headers,
        params={
            "select": "user_id",
            "available_millicp": "not.is.null",
            "limit": "1000",
        },
        timeout=20.0,
    )
    if resp.status_code >= 400:
        print(
            f"profile-balance scan skipped: HTTP {resp.status_code} "
            "(Option A columns not deployed)",
        )
        return
    counts = {"checked": 0, "mismatch": 0}
    for row in resp.json() or []:
        if not isinstance(row, dict):
            continue
        user_id = str(row.get("user_id") or "")
        if not user_id:
            continue
        balance = reader(user_id)
        if not balance:
            continue
        credited, consumed = _usage_sums(store, user_id)
        reconstructed = credited - consumed
        counts["checked"] += 1
        if int(balance["available_millicp"]) != reconstructed:
            counts["mismatch"] += 1
            alerts.append(f"profile_vs_usage_mismatch user={user_id}")
            print(
                f"profile_vs_usage user={user_id} "
                f"profile={balance['available_millicp']} "
                f"topups_minus_usage={reconstructed}"
            )
    print(
        "profile vs cp_usage/cp_topups scan: "
        f"checked={counts['checked']} mismatch={counts['mismatch']}"
    )


def _usage_sums(store: Any, user_id: str) -> tuple[int, int]:
    import httpx

    credited = 0
    consumed = 0
    url = (store._rpc_base or "").replace("/rpc", "/cp_topups")
    if url:
        try:
            resp = httpx.get(
                url,
                headers=store._headers,
                params={
                    "user_id": f"eq.{user_id}",
                    "payment_status": "eq.succeeded",
                    "select": "credited_millicp",
                },
                timeout=20.0,
            )
            if resp.status_code < 400:
                credited = int(sum(int(r.get("credited_millicp") or 0) for r in resp.json() or []))
        except Exception:  # noqa: BLE001
            pass
    url = (store._rpc_base or "").replace("/rpc", "/cp_usage")
    if url:
        try:
            resp = httpx.get(
                url,
                headers=store._headers,
                params={
                    "user_id": f"eq.{user_id}",
                    "calculation_status": "eq.finalized",
                    "select": "consumed_millicp",
                },
                timeout=20.0,
            )
            if resp.status_code < 400:
                consumed = int(sum(int(r.get("consumed_millicp") or 0) for r in resp.json() or []))
        except Exception:  # noqa: BLE001
            pass
    return credited, consumed


if __name__ == "__main__":
    raise SystemExit(main())
