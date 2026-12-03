"""Deposits are credited where they arrive.

There is no deposit "event" to trust: a balance sync reads each account's
on-chain cash, compares it with the ledger (``reconcile.decide``), and posts
the difference as a deposit — with a compare-and-set on the account version it
read, so two observers of the same arrival (the watcher and a user's Refresh)
credit it once between them.

The one account is the user's Polymarket Deposit Wallet on Polygon; the sync
credits the pUSD that arrives there. Withdrawals sign, so they do not run
unless ``TREASURY_MOVEMENTS_ENABLED`` is set.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from core import utc_clock
from treasury import ledger, reconcile
from treasury.movements import NEEDS_REVIEW, OPEN_STATUSES, FundMovement
from treasury.store import AccountRow

logger = logging.getLogger(__name__)

#: After a movement on an account settles, its balance is left alone this long:
#: an RPC node a few blocks behind still shows the money a withdrawal just
#: sent, and crediting that "difference" would pay the user twice.
SETTLE_COOLDOWN = timedelta(seconds=90)


def movements_enabled() -> bool:
    """Whether this process may sign treasury movements (withdrawals)."""
    return (os.getenv("TREASURY_MOVEMENTS_ENABLED") or "").strip().lower() in {"1", "true", "yes"}


def _parse_ts(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def account_inflight(movements: list[FundMovement], venue: str, now: datetime) -> bool:
    """True while the account's balance may be mid-change because of us."""
    for movement in movements:
        if movement.venue != venue:
            continue
        if movement.status in OPEN_STATUSES or movement.status == NEEDS_REVIEW:
            return True
        settled = _parse_ts(movement.updated_at)
        if settled is not None and now - settled < SETTLE_COOLDOWN:
            return True
    return False


def apply_sync(
    store: Any,
    account: AccountRow,
    chain_micros: int,
    *,
    inflight: bool,
) -> reconcile.SyncDecision:
    """Record what the chain says and act on the difference. Never raises on a
    lost race: a version conflict means another observer already acted."""
    store.record_sync(account.account_id, chain_micros)
    decision = reconcile.decide(
        ledger_micros=account.balance_micros,
        chain_micros=chain_micros,
        inflight=inflight,
        mode=reconcile.sync_mode(account.venue),
    )
    posting_id = f"sync:{account.account_id}:{account.version}"
    metadata = {"chain_micros": int(chain_micros), "ledger_micros": account.balance_micros}
    try:
        if decision.action == reconcile.ACTION_CREDIT:
            store.post(
                ledger.deposit(
                    user_id=account.user_id,
                    venue=account.venue,
                    micros=decision.delta_micros,
                    posting_id=posting_id,
                    expected_version=account.version,
                    metadata=metadata,
                )
            )
        elif decision.action == reconcile.ACTION_MIRROR:
            store.post(
                ledger.venue_activity(
                    user_id=account.user_id,
                    venue=account.venue,
                    delta_micros=decision.delta_micros,
                    posting_id=posting_id,
                    expected_version=account.version,
                    metadata=metadata,
                )
            )
        elif decision.action == reconcile.ACTION_BLOCK:
            store.block_account(account.account_id, decision.reason)
            logger.error(
                "treasury drift: %s ledger=%s chain=%s; account blocked",
                account.account_id,
                ledger.format_usd(account.balance_micros),
                ledger.format_usd(chain_micros),
            )
    except ledger.LedgerError as exc:
        logger.info("treasury sync for %s lost a race: %s", account.account_id, exc)
    return decision


async def chain_balance_micros(address: str) -> int:
    """The pUSD the Deposit Wallet holds on Polygon, the cash the ledger tracks."""
    from treasury.rails.polygon import pusd_balance_micros

    return await pusd_balance_micros(address)


def now() -> datetime:
    return utc_clock.utc_now()


__all__ = [
    "SETTLE_COOLDOWN",
    "account_inflight",
    "apply_sync",
    "chain_balance_micros",
    "movements_enabled",
]
