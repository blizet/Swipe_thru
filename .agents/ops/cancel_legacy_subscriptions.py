#!/usr/bin/env python3
"""Cancel leftover $99 Stripe subscriptions at period end.

Prepaid CP replaced subscriptions. Historic invoices stay labeled
``Legacy subscription — no CP granted``; this script never grants CP.

    python .agents/ops/cancel_legacy_subscriptions.py --dry-run
    python .agents/ops/cancel_legacy_subscriptions.py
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print subscription ids that would be cancelled; send nothing",
    )
    args = parser.parse_args()

    secret = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
    keep_price = (os.getenv("STRIPE_PRICE_ID") or "").strip()
    if not secret:
        print("missing env: STRIPE_SECRET_KEY", file=sys.stderr)
        return 2

    import stripe

    stripe.api_key = secret
    cancelled = 0
    scanned = 0
    starting: str | None = None
    while True:
        page = stripe.Subscription.list(
            status="all",
            limit=100,
            starting_after=starting,
        )
        data = list(page.data or [])
        if not data:
            break
        for sub in data:
            scanned += 1
            sub_id = str(getattr(sub, "id", "") or "")
            status = str(getattr(sub, "status", "") or "")
            if status in {"canceled", "incomplete_expired"}:
                continue
            items = getattr(getattr(sub, "items", None), "data", None) or []
            price_ids = []
            for item in items:
                price = getattr(item, "price", None)
                price_ids.append(str(getattr(price, "id", "") or ""))
            if keep_price and keep_price in price_ids:
                continue
            if getattr(sub, "cancel_at_period_end", False):
                print(f"already cancel-at-period-end {sub_id} status={status}")
                continue
            if args.dry_run:
                print(f"would cancel at period end {sub_id} status={status} prices={price_ids}")
                cancelled += 1
                continue
            stripe.Subscription.modify(sub_id, cancel_at_period_end=True)
            print(f"cancelled at period end {sub_id}")
            cancelled += 1
        if not getattr(page, "has_more", False):
            break
        starting = str(getattr(data[-1], "id", "") or "") or None
        if not starting:
            break
    print(f"scanned={scanned} cancelled={cancelled} dry_run={args.dry_run}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
