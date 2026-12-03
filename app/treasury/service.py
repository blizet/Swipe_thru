"""The treasury's user-facing operations: accounts, sync, portfolio, withdrawals.

Called by ``api.routers.treasury`` and by the background watcher. Everything a
user owns is read from their ``user_profiles`` row (through the agent
registry), so there is one source for which addresses are theirs.

Each user has one account: the Polymarket Deposit Wallet on Polygon, holding
pUSD. Withdrawals send pUSD to the bound address through the relayer.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from contracts.market_ref import VENUE_POLYMARKET

from treasury import deposits, ledger
from treasury.movements import (
    CONFIRMED,
    KIND_WITHDRAWAL,
    FundMovement,
    MovementRefused,
    MovementRunner,
    Rail,
)
from treasury.store import AccountRow, TreasuryStore, get_treasury_store

logger = logging.getLogger(__name__)

ACCOUNT_LABEL = "Polymarket"
ACCOUNT_CHAIN = "polygon"
ACCOUNT_ASSET = "pUSD"


@dataclass(frozen=True)
class UserAccounts:
    """Which addresses are this user's, read from their profile row."""

    user_id: str
    polymarket_address: str = ""
    withdraw_to: str = ""

    @classmethod
    def from_row(cls, user_id: str, row: dict[str, Any] | None) -> "UserAccounts":
        row = row or {}

        def text(key: str) -> str:
            return str(row.get(key) or "").strip()

        return cls(
            user_id=user_id,
            polymarket_address=text("wallet_address"),
            withdraw_to=text("withdraw_to"),
        )

    @property
    def provisioned(self) -> bool:
        return bool(self.polymarket_address)


RailFactory = Callable[[FundMovement, UserAccounts, Any], Rail]


def default_rail(movement: FundMovement, accounts: UserAccounts, registry: Any) -> Rail:
    """The real rail for a movement: the Polygon relayer transfer."""
    if movement.venue != VENUE_POLYMARKET:
        raise MovementRefused(f"no rail for {movement.venue}")
    registry.record_wallet_access(reason=f"treasury.{movement.kind}.{movement.venue}")
    from treasury.rails.polygon import PolygonWithdrawalRail

    return PolygonWithdrawalRail(registry)


def _default_registry(user_id: str) -> Any:
    from agents.store import AgentRegistry

    return AgentRegistry(user_id)


def explorer_url(movement: FundMovement) -> str:
    if movement.venue == VENUE_POLYMARKET and movement.tx_id:
        from treasury.rails.polygon import explorer_url as polygon_explorer

        return polygon_explorer(movement.tx_id)
    return ""


class TreasuryService:
    def __init__(
        self,
        store: TreasuryStore | None = None,
        *,
        registry_factory: Callable[[str], Any] = _default_registry,
        rail_factory: RailFactory = default_rail,
        chain_balance: Callable[[str], Any] = deposits.chain_balance_micros,
    ) -> None:
        self._store = store or get_treasury_store()
        self._registry_factory = registry_factory
        self._rail_factory = rail_factory
        self._chain_balance = chain_balance
        self._runner = MovementRunner(self._store)
        self._user_locks: dict[str, asyncio.Lock] = {}

    @property
    def store(self) -> TreasuryStore:
        return self._store

    # -- accounts --------------------------------------------------------------

    def accounts_for(self, user_id: str) -> tuple[Any, UserAccounts]:
        registry = self._registry_factory(user_id)
        accounts = UserAccounts.from_row(user_id, registry.load_user_wallet())
        if accounts.polymarket_address:
            self._store.ensure_account(
                ledger.user_account(user_id),
                venue=VENUE_POLYMARKET,
                owner_kind=ledger.OWNER_USER,
                user_id=user_id,
                address=accounts.polymarket_address,
            )
            self._store.ensure_account(
                ledger.external_account(), venue=VENUE_POLYMARKET, owner_kind=ledger.OWNER_EXTERNAL
            )
            self._store.ensure_account(
                ledger.activity_account(), venue=VENUE_POLYMARKET, owner_kind=ledger.OWNER_ACTIVITY
            )
        return registry, accounts

    def _lock(self, user_id: str) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    # -- sync ------------------------------------------------------------------

    async def sync_user(self, user_id: str) -> dict[str, str]:
        """Advance this user's movements and credit what arrived.

        Returns ``{venue: decision}`` for the account it read.
        """
        async with self._lock(user_id):
            registry, accounts = await asyncio.to_thread(self.accounts_for, user_id)
            await self._advance_open(user_id, accounts, registry)

            decisions: dict[str, str] = {}
            if not accounts.polymarket_address:
                return decisions
            account = await asyncio.to_thread(self._store.get_account, ledger.user_account(user_id))
            if account is None:
                return decisions
            movements = await self._recent_movements(user_id, limit=50)
            try:
                chain = int(await self._chain_balance(accounts.polymarket_address))
            except Exception as exc:  # noqa: BLE001 - the next tick reads it again
                logger.warning("treasury balance read failed %s: %s", user_id, exc)
                decisions[VENUE_POLYMARKET] = "unreadable"
                return decisions
            decision = await asyncio.to_thread(
                deposits.apply_sync,
                self._store,
                account,
                chain,
                inflight=deposits.account_inflight(movements, VENUE_POLYMARKET, deposits.now()),
            )
            decisions[VENUE_POLYMARKET] = decision.action
            return decisions

    async def _advance_open(self, user_id: str, accounts: UserAccounts, registry: Any) -> None:
        for movement in await asyncio.to_thread(self._store.list_open_movements, user_id):
            await self._advance(movement, accounts, registry)

    async def _recent_movements(self, user_id: str, *, limit: int) -> list[FundMovement]:
        return await asyncio.to_thread(self._store.list_movements, user_id, limit=limit)

    async def _advance(self, movement: FundMovement, accounts: UserAccounts, registry: Any) -> FundMovement:
        try:
            rail = self._rail_factory(movement, accounts, registry)
        except MovementRefused as exc:
            await asyncio.to_thread(
                self._store.settle_movement,
                movement.movement_id,
                ["pending"],
                "failed",
                {"error": str(exc)[:300]},
                None,
                "",
            )
            return await asyncio.to_thread(self._store.get_movement, movement.movement_id) or movement
        return await self._runner.advance(movement.movement_id, rail)

    # -- withdrawals -----------------------------------------------------------

    async def request_withdrawal(
        self,
        user_id: str,
        *,
        amount: str,
        idempotency_key: str = "",
        venue: str = VENUE_POLYMARKET,
    ) -> FundMovement:
        """Hold the amount, write the movement, and start it."""
        if not deposits.movements_enabled():
            raise MovementRefused("withdrawals are not enabled on this server yet")
        if venue != VENUE_POLYMARKET:
            raise MovementRefused(f"unknown venue {venue!r}")
        try:
            micros = ledger.to_micros(amount)
        except ledger.LedgerError as exc:
            raise MovementRefused(str(exc)) from exc
        if micros <= 0:
            raise MovementRefused("the amount must be greater than 0")
        registry, accounts = await asyncio.to_thread(self.accounts_for, user_id)
        destination = accounts.withdraw_to
        if not destination:
            raise MovementRefused("bind a withdrawal address first")
        account = await asyncio.to_thread(self._store.get_account, ledger.user_account(user_id))
        if account is None:
            raise MovementRefused("this account has not been funded")
        if account.blocked_reason:
            raise MovementRefused("this account is paused while a balance discrepancy is reviewed")
        if account.available_micros < micros:
            raise MovementRefused(
                f"only {ledger.format_usd(account.available_micros)} is available on {ACCOUNT_LABEL}"
            )
        key = "".join(ch for ch in str(idempotency_key or "") if ch.isalnum() or ch in "-_")[:64]
        movement_id = f"wd:{user_id}:{key or uuid.uuid4().hex}"
        movement = FundMovement(
            movement_id=movement_id,
            user_id=user_id,
            kind=KIND_WITHDRAWAL,
            venue=VENUE_POLYMARKET,
            amount_micros=micros,
            destination=destination,
            hold_id=f"hold:{movement_id}",
        )
        async with self._lock(user_id):
            created, _ = await asyncio.to_thread(self._store.create_movement, movement)
            if created.user_id != user_id or created.kind != KIND_WITHDRAWAL:
                raise MovementRefused("that request id is already in use")
            return await self._advance(created, accounts, registry)

    # -- portfolio -------------------------------------------------------------

    async def portfolio(self, user_id: str) -> dict[str, Any]:
        registry, accounts = await asyncio.to_thread(self.accounts_for, user_id)
        rows = {
            row.venue: row
            for row in await asyncio.to_thread(self._store.list_accounts, user_id)
            if row.owner_kind == ledger.OWNER_USER
        }
        movements = await self._recent_movements(user_id, limit=20)
        positions = await asyncio.to_thread(_open_positions, registry)
        return portfolio_payload(accounts, rows, movements, positions)


def _open_positions(registry: Any) -> dict[str, Any]:
    bucket: dict[str, Any] = {"open": 0, "live": 0, "paper": 0, "stake_usd": 0.0}
    try:
        positions = registry.list_simulated_positions(status="open")
    except Exception as exc:  # noqa: BLE001 - the portfolio still renders cash
        logger.warning("portfolio positions read failed: %s", exc)
        return bucket
    for position in positions:
        bucket["open"] += 1
        live = bool(position.exchange_order_id or position.live_order_status)
        bucket["live" if live else "paper"] += 1
        bucket["stake_usd"] += float(position.stake_usd or 0.0)
    bucket["stake_usd"] = round(bucket["stake_usd"], 2)
    return bucket


def portfolio_payload(
    accounts: UserAccounts,
    rows: dict[str, AccountRow],
    movements: list[FundMovement],
    positions: dict[str, Any],
) -> dict[str, Any]:
    """The API shape. Amounts are exact six-decimal dollar strings."""
    row = rows.get(VENUE_POLYMARKET)
    balance = row.balance_micros if row else 0
    held = row.held_micros if row else 0
    account = {
        "venue": VENUE_POLYMARKET,
        "label": ACCOUNT_LABEL,
        "chain": ACCOUNT_CHAIN,
        "asset": ACCOUNT_ASSET,
        "address": accounts.polymarket_address,
        "provisioned": accounts.provisioned,
        "balance_usd": ledger.format_usd(balance),
        "held_usd": ledger.format_usd(held),
        "available_usd": ledger.format_usd(row.available_micros if row else 0),
        "chain_balance_usd": (
            ledger.format_usd(row.chain_balance_micros)
            if row is not None and row.chain_balance_micros is not None
            else None
        ),
        "synced_at": (row.synced_at if row else "") or None,
        "blocked": bool(row and row.blocked_reason),
        "withdraw_to": accounts.withdraw_to,
        "positions": positions,
    }
    return {
        "provisioned": accounts.provisioned,
        "movements_enabled": deposits.movements_enabled(),
        "accounts": [account],
        "totals": {
            "balance_usd": ledger.format_usd(balance),
            "held_usd": ledger.format_usd(held),
            "available_usd": ledger.format_usd(balance - held),
        },
        "movements": [
            {
                "id": movement.movement_id,
                "kind": movement.kind,
                "venue": movement.venue,
                "status": movement.status,
                "amount_usd": ledger.format_usd(movement.amount_micros) if movement.amount_micros else None,
                "destination": movement.destination,
                "tx_id": movement.tx_id if not movement.tx_id.startswith("nonce:") else "",
                "explorer_url": explorer_url(movement),
                "error": movement.error if movement.status != CONFIRMED else "",
                "created_at": movement.created_at,
            }
            for movement in movements
        ],
    }


_service: TreasuryService | None = None


def get_treasury_service() -> TreasuryService:
    global _service
    if _service is None:
        _service = TreasuryService()
    return _service


__all__ = [
    "ACCOUNT_LABEL",
    "TreasuryService",
    "UserAccounts",
    "default_rail",
    "get_treasury_service",
    "portfolio_payload",
]
