"""Polygon: the user's Polymarket Deposit Wallet as a treasury account.

The balance is the existing pUSD ``balanceOf`` read, and a withdrawal is the
existing gasless relayer transfer (``trading.wallet_transfer.withdraw_pusd``),
wrapped in a fund movement so it gets a hold, a write-ahead record and a
ledger posting.

The relayer signs and submits in one call, so there is nothing to sign ahead
of the broadcast: ``prepare`` only validates. A transfer that raised after it
may have been submitted goes to review, never to a retry.
"""
from __future__ import annotations

import asyncio
from typing import Any

from treasury.ledger import format_usd, to_micros
from treasury.movements import (
    OUTCOME_CONFIRMED,
    OUTCOME_FAILED,
    OUTCOME_UNKNOWN,
    FundMovement,
    MovementRefused,
    Outcome,
    Prepared,
)


async def pusd_balance_micros(address: str) -> int:
    from trading.wallet_balance import get_pusd_balance

    balance = await asyncio.to_thread(get_pusd_balance, address)
    return max(0, to_micros(balance))


def explorer_url(transaction_hash: str) -> str:
    return f"https://polygonscan.com/tx/{transaction_hash}" if transaction_hash else ""


class PolygonWithdrawalRail:
    """pUSD from the Deposit Wallet to the bound address, through the relayer."""

    def __init__(self, registry: Any) -> None:
        self._registry = registry

    async def prepare(self, movement: FundMovement) -> Prepared:
        if not movement.destination:
            raise MovementRefused("no withdrawal address is bound")
        return Prepared(signed_payload="relayer")

    async def broadcast(self, movement: FundMovement) -> Outcome:
        from trading.wallet_transfer import WalletTransferError, withdraw_pusd

        try:
            result = await withdraw_pusd(
                self._registry,
                to_address=movement.destination,
                amount=format_usd(movement.amount_micros),
            )
        except WalletTransferError as exc:
            # Raised only by the checks that run before anything is submitted.
            return Outcome(OUTCOME_FAILED, error=str(exc)[:300])
        except Exception as exc:  # noqa: BLE001 - may have been submitted
            return Outcome(OUTCOME_UNKNOWN, error=str(exc)[:300])
        return Outcome(OUTCOME_CONFIRMED, tx_id=str(result.transaction_hash))

    async def status(self, movement: FundMovement) -> Outcome:
        return Outcome(OUTCOME_UNKNOWN, error="the relayer transfer's answer was lost")


__all__ = ["PolygonWithdrawalRail", "explorer_url", "pusd_balance_micros"]
