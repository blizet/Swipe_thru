"""What an on-chain balance that disagrees with the ledger means.

Pure. ``deposits.sync_account`` reads the chain and acts on the decision.

Two modes:

- **strict** — every outflow from the account is a movement this treasury
  signed, so the chain can only exceed the ledger (a deposit arrived). The chain
  showing *less* than the ledger is money leaving that nothing here sent, and
  the account is blocked until a human looks: fail closed.
- **mirror** — the venue spends from the account without posting here. The
  Polymarket Deposit Wallet is in this mode: live orders spend pUSD from it
  through the CLOB, which does not post to this ledger yet, so the ledger
  mirrors the chain in both directions instead of calling every buy drift.

Nothing is decided while a movement on the account is in flight or settled a
moment ago. A balance read from a lagging RPC node right after a withdrawal
settles still shows the money, and crediting that "difference" would pay the
user twice.
"""
from __future__ import annotations

from dataclasses import dataclass

from contracts.market_ref import VENUE_POLYMARKET

MODE_STRICT = "strict"
MODE_MIRROR = "mirror"

SYNC_MODES: dict[str, str] = {VENUE_POLYMARKET: MODE_MIRROR}

#: A strict account may read below the ledger by this much before it blocks.
#: One cent: below any real withdrawal, above any rounding the chains do.
DRIFT_TOLERANCE_MICROS = 10_000

ACTION_OK = "ok"
ACTION_WAIT = "wait"
ACTION_CREDIT = "credit"
ACTION_MIRROR = "mirror"
ACTION_BLOCK = "block"


@dataclass(frozen=True)
class SyncDecision:
    action: str
    delta_micros: int = 0
    reason: str = ""


def decide(
    *,
    ledger_micros: int,
    chain_micros: int,
    inflight: bool,
    mode: str,
    tolerance_micros: int = DRIFT_TOLERANCE_MICROS,
) -> SyncDecision:
    """Compare one account's ledger balance with what its chain reports."""
    if inflight:
        return SyncDecision(ACTION_WAIT, 0, "a movement on this account is in flight")
    delta = int(chain_micros) - int(ledger_micros)
    if delta == 0:
        return SyncDecision(ACTION_OK)
    if delta > 0:
        return SyncDecision(ACTION_CREDIT, delta, "deposit")
    if mode == MODE_MIRROR:
        return SyncDecision(ACTION_MIRROR, delta, "venue activity")
    if -delta <= tolerance_micros:
        return SyncDecision(ACTION_OK, 0, "within tolerance")
    return SyncDecision(
        ACTION_BLOCK,
        delta,
        f"on-chain balance is {-delta} micros below the ledger with no movement to explain it",
    )


def sync_mode(venue: str) -> str:
    return SYNC_MODES.get(venue, MODE_STRICT)


__all__ = [
    "ACTION_BLOCK",
    "ACTION_CREDIT",
    "ACTION_MIRROR",
    "ACTION_OK",
    "ACTION_WAIT",
    "DRIFT_TOLERANCE_MICROS",
    "MODE_MIRROR",
    "MODE_STRICT",
    "SYNC_MODES",
    "SyncDecision",
    "decide",
    "sync_mode",
]
