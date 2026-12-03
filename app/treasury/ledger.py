"""The treasury ledger's posting rules, and the in-memory reference ledger.

Pure: no I/O, no clock. ``store.SupabaseTreasuryStore`` enforces the same rules
in Postgres (``treasury_post`` and friends); ``Ledger`` here is what the memory
store runs and what the Tier-0 tests pin, so the two must agree.

Money is integer micro-USDC everywhere. The only account is the user's
Polymarket Deposit Wallet, whose cash is pUSD, a 6-decimal dollar token on
Polygon, so one micro is one base unit. Floats never touch a balance.

Account ids carry a venue segment (``user:<user_id>:polymarket``), and
Polymarket is the only venue the segment may name, matching the
``treasury_accounts_venue_check`` constraint in Postgres.

Double entry: every posting's entries sum to zero per asset. The other side of
a deposit is ``external:<venue>`` (the world), so the ledger's total across
every account is always zero, and the sum over a user's accounts is what they
hold with us.

Holds reserve money for a withdrawal or an order before anything is
signed: ``available = balance - active holds``. A posting that spends a hold
names it, and the hold is spent in the same commit as the entries, so reserved
money can never fund a second movement and a finished movement never leaves a
hold behind.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any

from contracts.market_ref import VENUE_POLYMARKET

ASSET_USDC = "USDC"
MICROS_PER_USD = 1_000_000

#: Posting kinds. ``venue_activity`` is the one kind that records a fact rather
#: than a decision, so it alone may take a user account below its holds.
KIND_DEPOSIT = "deposit"
KIND_WITHDRAWAL = "withdrawal"
KIND_VENUE_ACTIVITY = "venue_activity"
KINDS = frozenset({KIND_DEPOSIT, KIND_WITHDRAWAL, KIND_VENUE_ACTIVITY})
OBSERVED_KINDS = frozenset({KIND_VENUE_ACTIVITY})

OWNER_USER = "user"
OWNER_EXTERNAL = "external"
OWNER_ACTIVITY = "activity"

HOLD_ACTIVE = "active"
HOLD_RELEASED = "released"
HOLD_SPENT = "spent"


class LedgerError(ValueError):
    """A posting or hold that the ledger's rules refuse."""


class InsufficientFunds(LedgerError):
    """The account's available balance does not cover the hold or debit."""


# -- amounts -------------------------------------------------------------------


def to_micros(value: Any) -> int:
    """Dollars (str, int or Decimal) to micro-USDC, truncated toward zero.

    Truncation, not rounding: a balance read from a source that carries more
    than six decimals must never be credited as more than is there. Floats are refused, because ``0.1`` is not a dollar amount.
    """
    if isinstance(value, bool) or isinstance(value, float):
        raise LedgerError(f"amounts must be str, int or Decimal, not {type(value).__name__}")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise LedgerError(f"{value!r} is not an amount") from exc
    if not amount.is_finite():
        raise LedgerError(f"{value!r} is not a finite amount")
    return int((amount * MICROS_PER_USD).to_integral_value(rounding=ROUND_DOWN))


def format_usd(micros: int) -> str:
    """Micro-USDC as an exact six-decimal dollar string, e.g. ``"12.500000"``."""
    sign = "-" if micros < 0 else ""
    whole, frac = divmod(abs(int(micros)), MICROS_PER_USD)
    return f"{sign}{whole}.{frac:06d}"


# -- accounts ------------------------------------------------------------------


def _venue(venue: str) -> str:
    if venue != VENUE_POLYMARKET:
        raise LedgerError(f"unknown venue {venue!r}")
    return venue


def user_account(user_id: str, venue: str = VENUE_POLYMARKET) -> str:
    if not str(user_id or "").strip() or ":" in str(user_id):
        raise LedgerError(f"invalid user id {user_id!r}")
    return f"{OWNER_USER}:{user_id}:{_venue(venue)}"


def external_account(venue: str = VENUE_POLYMARKET) -> str:
    return f"{OWNER_EXTERNAL}:{_venue(venue)}"


def activity_account(venue: str = VENUE_POLYMARKET) -> str:
    return f"{OWNER_ACTIVITY}:{_venue(venue)}"


def owner_kind(account_id: str) -> str:
    kind = str(account_id or "").split(":", 1)[0]
    if kind not in (OWNER_USER, OWNER_EXTERNAL, OWNER_ACTIVITY):
        raise LedgerError(f"unknown account {account_id!r}")
    return kind


def venue_of_account(account_id: str) -> str:
    return _venue(str(account_id or "").rsplit(":", 1)[-1])


def user_of_account(account_id: str) -> str:
    parts = str(account_id or "").split(":")
    return parts[1] if len(parts) == 3 and parts[0] == OWNER_USER else ""


# -- postings ------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    account_id: str
    amount_micros: int
    asset: str = ASSET_USDC

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "asset": self.asset,
            "amount_micros": int(self.amount_micros),
        }


@dataclass(frozen=True)
class Posting:
    """One atomic set of entries.

    ``posting_id`` is the idempotency key: a second post with the same id is a
    no-op. ``expected_versions`` is a compare-and-set on the named accounts —
    a deposit credited from an observation of version N is refused once the
    account has moved past N, so two observers can never both credit the same
    arrival.
    """

    posting_id: str
    kind: str
    entries: tuple[Entry, ...]
    user_id: str = ""
    spend_hold_id: str = ""
    expected_versions: tuple[tuple[str, int], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


def validate(posting: Posting) -> None:
    if not str(posting.posting_id or "").strip():
        raise LedgerError("a posting needs an id")
    if posting.kind not in KINDS:
        raise LedgerError(f"unknown posting kind {posting.kind!r}")
    if not posting.entries:
        raise LedgerError("a posting needs entries")
    totals: dict[str, int] = {}
    for entry in posting.entries:
        if isinstance(entry.amount_micros, bool) or not isinstance(entry.amount_micros, int):
            raise LedgerError("entry amounts are integer micros")
        if entry.amount_micros == 0:
            raise LedgerError("an entry may not be zero")
        owner_kind(entry.account_id)
        totals[entry.asset] = totals.get(entry.asset, 0) + entry.amount_micros
    unbalanced = {asset: total for asset, total in totals.items() if total != 0}
    if unbalanced:
        raise LedgerError(f"posting {posting.posting_id} does not balance: {unbalanced}")


def _positive(micros: int) -> int:
    if isinstance(micros, bool) or not isinstance(micros, int) or micros <= 0:
        raise LedgerError(f"amount must be a positive integer of micros, got {micros!r}")
    return micros


def deposit(
    *,
    user_id: str,
    venue: str,
    micros: int,
    posting_id: str,
    expected_version: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> Posting:
    """Money arrived in the user's account on ``venue``."""
    amount = _positive(micros)
    account = user_account(user_id, venue)
    return Posting(
        posting_id=posting_id,
        kind=KIND_DEPOSIT,
        user_id=user_id,
        entries=(Entry(account, amount), Entry(external_account(venue), -amount)),
        expected_versions=((account, expected_version),) if expected_version is not None else (),
        metadata=dict(metadata or {}),
    )


def withdrawal(
    *,
    user_id: str,
    venue: str,
    micros: int,
    posting_id: str,
    hold_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> Posting:
    """Money left the user's account on ``venue`` for the outside world."""
    amount = _positive(micros)
    return Posting(
        posting_id=posting_id,
        kind=KIND_WITHDRAWAL,
        user_id=user_id,
        entries=(
            Entry(user_account(user_id, venue), -amount),
            Entry(external_account(venue), amount),
        ),
        spend_hold_id=hold_id,
        metadata=dict(metadata or {}),
    )


def venue_activity(
    *,
    user_id: str,
    venue: str,
    delta_micros: int,
    posting_id: str,
    expected_version: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> Posting:
    """A balance change Polymarket made that the ledger did not drive.

    Buying shares spends pUSD on-chain without a posting, so the ledger mirrors
    the chain instead of reporting the spend as drift.
    """
    if isinstance(delta_micros, bool) or not isinstance(delta_micros, int) or delta_micros == 0:
        raise LedgerError("venue activity needs a non-zero integer delta")
    account = user_account(user_id, venue)
    return Posting(
        posting_id=posting_id,
        kind=KIND_VENUE_ACTIVITY,
        user_id=user_id,
        entries=(Entry(account, delta_micros), Entry(activity_account(venue), -delta_micros)),
        expected_versions=((account, expected_version),) if expected_version is not None else (),
        metadata=dict(metadata or {}),
    )


# -- holds ---------------------------------------------------------------------


@dataclass
class Hold:
    hold_id: str
    account_id: str
    amount_micros: int
    reason: str
    ref: str = ""
    asset: str = ASSET_USDC
    status: str = HOLD_ACTIVE


# -- the reference ledger ------------------------------------------------------


@dataclass
class AccountState:
    account_id: str
    asset: str = ASSET_USDC
    balance_micros: int = 0
    held_micros: int = 0
    version: int = 0

    @property
    def available_micros(self) -> int:
        return self.balance_micros - self.held_micros


class Ledger:
    """In-memory ledger with exactly the semantics of the ``treasury_*`` functions.

    Not thread-safe on its own; the memory store serializes calls under a lock,
    the way Postgres serializes them under row locks.
    """

    def __init__(self) -> None:
        self.accounts: dict[tuple[str, str], AccountState] = {}
        self.holds: dict[str, Hold] = {}
        self.postings: dict[str, Posting] = {}
        self.entries: list[tuple[str, Entry, int]] = []

    def account(self, account_id: str, asset: str = ASSET_USDC) -> AccountState:
        owner_kind(account_id)
        key = (account_id, asset)
        state = self.accounts.get(key)
        if state is None:
            state = AccountState(account_id=account_id, asset=asset)
            self.accounts[key] = state
        return state

    def balance(self, account_id: str, asset: str = ASSET_USDC) -> int:
        return self.account(account_id, asset).balance_micros

    def held(self, account_id: str, asset: str = ASSET_USDC) -> int:
        return self.account(account_id, asset).held_micros

    def available(self, account_id: str, asset: str = ASSET_USDC) -> int:
        return self.account(account_id, asset).available_micros

    def place_hold(
        self,
        *,
        hold_id: str,
        account_id: str,
        micros: int,
        reason: str,
        ref: str = "",
        asset: str = ASSET_USDC,
    ) -> Hold:
        """Reserve ``micros``. Idempotent on ``hold_id``; refuses past ``available``."""
        if not str(hold_id or "").strip():
            raise LedgerError("a hold needs an id")
        amount = _positive(micros)
        existing = self.holds.get(hold_id)
        if existing is not None:
            if (existing.account_id, existing.amount_micros, existing.asset) != (
                account_id,
                amount,
                asset,
            ):
                raise LedgerError(f"hold {hold_id} already exists with different terms")
            return existing
        state = self.account(account_id, asset)
        if state.available_micros < amount:
            raise InsufficientFunds(
                f"{account_id} has {format_usd(state.available_micros)} available, "
                f"{format_usd(amount)} requested"
            )
        hold = Hold(
            hold_id=hold_id,
            account_id=account_id,
            amount_micros=amount,
            reason=reason,
            ref=ref,
            asset=asset,
        )
        self.holds[hold_id] = hold
        state.held_micros += amount
        return hold

    def release_hold(self, hold_id: str) -> bool:
        """Free an active hold without spending it. False if it was not active."""
        return self._close_hold(hold_id, HOLD_RELEASED)

    def _close_hold(self, hold_id: str, status: str) -> bool:
        hold = self.holds.get(hold_id)
        if hold is None or hold.status != HOLD_ACTIVE:
            return False
        hold.status = status
        self.account(hold.account_id, hold.asset).held_micros -= hold.amount_micros
        return True

    def post(self, posting: Posting) -> bool:
        """Apply ``posting`` atomically. False when ``posting_id`` was already applied.

        Refuses, applying nothing, a posting that does not balance, fails its
        version check, or leaves a user account's balance below its remaining
        holds (except an observed ``venue_activity`` fact).
        """
        validate(posting)
        if posting.posting_id in self.postings:
            return False
        for account_id, version in posting.expected_versions:
            current = self.account(account_id).version
            if current != version:
                raise LedgerError(
                    f"{account_id} is at version {current}, posting expected {version}"
                )

        spent: Hold | None = None
        if posting.spend_hold_id:
            spent = self.holds.get(posting.spend_hold_id)
            if spent is None or spent.status != HOLD_ACTIVE:
                raise LedgerError(f"hold {posting.spend_hold_id} is not active")

        # Dry run first, so a refusal applies nothing.
        balances: dict[tuple[str, str], int] = {}
        held: dict[tuple[str, str], int] = {}
        for entry in posting.entries:
            key = (entry.account_id, entry.asset)
            state = self.account(entry.account_id, entry.asset)
            balances[key] = balances.get(key, state.balance_micros) + entry.amount_micros
            held[key] = state.held_micros
        if spent is not None:
            key = (spent.account_id, spent.asset)
            held[key] = held.get(key, self.account(spent.account_id, spent.asset).held_micros)
            held[key] -= spent.amount_micros
        if posting.kind not in OBSERVED_KINDS:
            for entry in posting.entries:
                key = (entry.account_id, entry.asset)
                if (
                    entry.amount_micros < 0
                    and owner_kind(entry.account_id) == OWNER_USER
                    and balances[key] - held[key] < 0
                ):
                    raise InsufficientFunds(
                        f"{entry.account_id} would be overdrawn by posting {posting.posting_id}"
                    )

        if spent is not None:
            self._close_hold(spent.hold_id, HOLD_SPENT)
        for entry in posting.entries:
            state = self.account(entry.account_id, entry.asset)
            state.balance_micros += entry.amount_micros
            state.version += 1
            self.entries.append((posting.posting_id, entry, state.balance_micros))
        self.postings[posting.posting_id] = posting
        return True

    def user_total(self, user_id: str, asset: str = ASSET_USDC) -> int:
        prefix = f"{OWNER_USER}:{user_id}:"
        return sum(
            state.balance_micros
            for (account_id, state_asset), state in self.accounts.items()
            if account_id.startswith(prefix) and state_asset == asset
        )


__all__ = [
    "ASSET_USDC",
    "AccountState",
    "Entry",
    "Hold",
    "InsufficientFunds",
    "KINDS",
    "KIND_DEPOSIT",
    "KIND_VENUE_ACTIVITY",
    "KIND_WITHDRAWAL",
    "Ledger",
    "LedgerError",
    "MICROS_PER_USD",
    "Posting",
    "activity_account",
    "deposit",
    "external_account",
    "format_usd",
    "owner_kind",
    "to_micros",
    "user_account",
    "user_of_account",
    "validate",
    "venue_activity",
    "venue_of_account",
    "withdrawal",
]
