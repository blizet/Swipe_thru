#!/usr/bin/env python3
"""Clamp negative CP wallets to zero and pause their agents. Idempotent.

A prepaid balance is never a debt, but before the floor gate landed a wallet
could run underwater — retroactive sandbox and token debits posted with the
enforcement flag off, and nothing paused. This is the re-runnable form of the
repair that the init schema's debit clamp now prevents going forward,
for a wallet that slipped through beforehand.

Each repair writes a ``writeoff`` credit row for the uncollected amount, so the
correction is on the ledger rather than a silent UPDATE, then re-evaluates the
50 CP floor for that account.

The wallet-version key makes re-running safe, but it does not make the
REST sequence atomic: a debit that settles mid-run would be overwritten.
Below the floor no new work starts, so the only exposure is a charge already
in flight — small, and re-running reports the new gap. Run it when the
account is quiet.

    python .agents/ops/repair_negative_cp_wallets.py --dry-run
    python .agents/ops/repair_negative_cp_wallets.py
"""
from __future__ import annotations

import argparse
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
        help="report what would change and write nothing",
    )
    args = parser.parse_args()

    from billing.cp_wallet import write_off_negative_balance
    from billing.rates import AGENT_FLOOR_MILLICP, millicp_to_cp
    from billing.service import maybe_pause_for_balance
    from billing.store import get_cp_store

    store = get_cp_store()
    if store is None:
        print("Supabase billing store is not configured", file=sys.stderr)
        return 2

    # A negative balance is below the floor by definition, so the existing
    # below-floor query finds every wallet needing repair without a new one.
    rows = store.list_wallets_below_floor(AGENT_FLOOR_MILLICP)
    underwater = [
        row for row in rows if int((row or {}).get("available_millicp") or 0) < 0
    ]

    if not underwater:
        print("No negative CP wallets. Nothing to repair.")
        return 0

    repaired = 0
    for row in underwater:
        user_id = str(row.get("user_id") or "").strip()
        available = int(row.get("available_millicp") or 0)
        shortfall = -available
        print(
            f"{user_id}: {millicp_to_cp(available):.2f} CP "
            f"-> 0.00 CP (write off {millicp_to_cp(shortfall):.2f} CP)"
        )
        if args.dry_run:
            continue
        wallet, changed = write_off_negative_balance(store, user_id)
        if not changed:
            print("  already repaired at this wallet version; skipped")
            continue
        repaired += 1
        # A zero balance is still under the 50 CP floor, so the agents must be
        # paused too — clamping the number alone would leave them spending.
        paused = maybe_pause_for_balance(user_id, wallet.available_millicp)
        print(
            f"  settled at {millicp_to_cp(wallet.available_millicp):.2f} CP; "
            f"paused {paused} agent(s) for low CP"
        )

    if args.dry_run:
        print(f"\n--dry-run: {len(underwater)} wallet(s) would be repaired.")
    else:
        print(f"\nRepaired {repaired} of {len(underwater)} wallet(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
