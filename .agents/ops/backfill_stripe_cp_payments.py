#!/usr/bin/env python3
"""Label historic Stripe invoices as legacy. Never convert them to CP.

    python .agents/ops/backfill_stripe_cp_payments.py --dry-run
    python .agents/ops/backfill_stripe_cp_payments.py
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "app"))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env", override=True)

LEGACY_LABEL = "Legacy subscription — no CP granted"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print invoices that would be labeled; write nothing",
    )
    args = parser.parse_args()

    secret = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
    if not secret:
        print("missing env: STRIPE_SECRET_KEY", file=sys.stderr)
        return 2

    from billing.store import get_billing_store, get_cp_store
    from billing.cp_wallet import new_entry_id

    billing_store = get_billing_store()
    cp_store = get_cp_store()
    if billing_store is None or cp_store is None:
        print("Supabase billing store is not configured", file=sys.stderr)
        return 2

    import stripe

    stripe.api_key = secret
    labeled = 0
    skipped = 0
    starting: str | None = None
    while True:
        page = stripe.Invoice.list(status="paid", limit=100, starting_after=starting)
        data = list(page.data or [])
        if not data:
            break
        for invoice in data:
            invoice_id = str(getattr(invoice, "id", "") or "")
            customer_id = str(getattr(invoice, "customer", "") or "")
            existing = cp_store.get_payment_by_intent(invoice_id)
            if existing is not None:
                skipped += 1
                continue
            profile = (
                billing_store.get_by_stripe_customer_id(customer_id)
                if customer_id
                else None
            )
            user_id = str((profile or {}).get("user_id") or "").strip()
            amount = int(getattr(invoice, "amount_paid", 0) or 0)
            currency = str(getattr(invoice, "currency", "") or "usd")
            receipt = str(getattr(invoice, "hosted_invoice_url", "") or "")
            if args.dry_run:
                print(
                    f"would label {invoice_id} user={user_id or '<unmapped>'} "
                    f"{amount} {currency} millicp=0"
                )
                labeled += 1
                continue
            if not user_id:
                print(f"skip unmapped invoice {invoice_id} customer={customer_id}")
                skipped += 1
                continue
            cp_store.insert_payment(
                {
                    "payment_id": new_entry_id("pay"),
                    "user_id": user_id,
                    "stripe_session_id": "",
                    "stripe_payment_intent_id": invoice_id,
                    "stripe_event_id": "",
                    "status": "legacy_subscription",
                    "amount_cents": amount,
                    "currency": currency,
                    "millicp": 0,
                    "receipt_url": receipt,
                    "label": LEGACY_LABEL,
                }
            )
            print(f"labeled {invoice_id} user={user_id}")
            labeled += 1
        if not getattr(page, "has_more", False):
            break
        starting = str(getattr(data[-1], "id", "") or "") or None
        if not starting:
            break
    print(f"labeled={labeled} skipped={skipped} dry_run={args.dry_run}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
