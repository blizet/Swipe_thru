"""Fund movements and balance sync, end to end against scripted chains.

The rail (the chain) and the balance read are the I/O boundaries,
replaced with scripted fakes; the store is the in-memory store, which runs the
same rules as the Postgres functions. What is pinned is the machinery: what is
signed and sent how many times, what the ledger posts, and when an account
stops moving money.
"""
from __future__ import annotations

from typing import Any

import pytest

from treasury import deposits, ledger
from treasury.movements import (
    CONFIRMED,
    FAILED,
    NEEDS_REVIEW,
    OUTCOME_CONFIRMED,
    OUTCOME_FAILED,
    OUTCOME_PENDING,
    OUTCOME_UNKNOWN,
    FundMovement,
    MovementRefused,
    MovementRunner,
    Outcome,
    Prepared,
)
from treasury.service import TreasuryService
from treasury.store import AccountBlocked, MemoryTreasuryStore

USER = "user-1"
WALLET = "0x1111111111111111111111111111111111111111"
BOUND = "0x2222222222222222222222222222222222222222"


class ScriptedRail:
    """A chain that answers from a script and counts what it was asked to do."""

    def __init__(self, *, broadcast: str = OUTCOME_PENDING, status: list[str] | None = None) -> None:
        self.broadcast_outcome = broadcast
        self.statuses = list(status or [OUTCOME_CONFIRMED])
        self.prepared = 0
        self.broadcasts = 0

    async def prepare(self, movement: FundMovement) -> Prepared:
        self.prepared += 1
        return Prepared(signed_payload=f"signed-{self.prepared}", tx_id=f"sig-{self.prepared}")

    async def broadcast(self, movement: FundMovement) -> Outcome:
        self.broadcasts += 1
        return Outcome(self.broadcast_outcome, tx_id=movement.tx_id)

    async def status(self, movement: FundMovement) -> Outcome:
        return Outcome(self.statuses.pop(0) if self.statuses else OUTCOME_PENDING, tx_id=movement.tx_id)


class FakeRegistry:
    def __init__(self, row: dict[str, Any]) -> None:
        self.row = dict(row)
        self.audits: list[str] = []

    def load_user_wallet(self) -> dict[str, Any]:
        return dict(self.row)

    def save_user_wallet(self, **fields: Any) -> None:
        self.row.update(fields)

    def record_wallet_access(self, *, reason: str) -> None:
        self.audits.append(reason)

    def list_simulated_positions(self, **_kw: Any) -> list[Any]:
        return []


def _store_with(micros: int) -> MemoryTreasuryStore:
    store = MemoryTreasuryStore()
    for account, kind, user in (
        (ledger.user_account(USER, "polymarket"), ledger.OWNER_USER, USER),
        (ledger.external_account("polymarket"), ledger.OWNER_EXTERNAL, ""),
    ):
        store.ensure_account(account, venue="polymarket", owner_kind=kind, user_id=user)
    if micros:
        store.post(ledger.deposit(user_id=USER, venue="polymarket", micros=micros, posting_id="seed"))
    return store


def _withdrawal(micros: int, movement_id: str = "wd:1") -> FundMovement:
    return FundMovement(
        movement_id=movement_id,
        user_id=USER,
        kind="withdrawal",
        venue="polymarket",
        amount_micros=micros,
        destination=BOUND,
        hold_id=f"hold:{movement_id}",
    )


def _account(store: MemoryTreasuryStore) -> Any:
    return store.get_account(ledger.user_account(USER, "polymarket"))


@pytest.mark.asyncio
async def test_a_retried_withdrawal_is_signed_once_sent_once_and_debited_once(frozen_clock: Any) -> None:
    store = _store_with(100_000_000)
    rail = ScriptedRail(status=[OUTCOME_PENDING, OUTCOME_CONFIRMED])
    runner = MovementRunner(store)
    movement, _ = store.create_movement(_withdrawal(40_000_000))
    # A double click, then the watcher, then a retry after the answer was lost.
    store.create_movement(_withdrawal(40_000_000))

    first = await runner.advance(movement.movement_id, rail)
    assert first.status == "submitted"
    assert _account(store).held_micros == 40_000_000
    await runner.advance(movement.movement_id, rail)
    done = await runner.advance(movement.movement_id, rail)
    await runner.advance(movement.movement_id, rail)

    assert (rail.prepared, rail.broadcasts) == (1, 1)
    assert done.status == CONFIRMED
    account = _account(store)
    assert (account.balance_micros, account.held_micros) == (60_000_000, 0)


@pytest.mark.asyncio
async def test_a_transfer_that_fails_on_chain_frees_its_hold_and_posts_nothing(frozen_clock: Any) -> None:
    store = _store_with(100_000_000)
    rail = ScriptedRail(status=[OUTCOME_FAILED])
    runner = MovementRunner(store)
    movement, _ = store.create_movement(_withdrawal(40_000_000))

    await runner.advance(movement.movement_id, rail)
    settled = await runner.advance(movement.movement_id, rail)

    assert settled.status == FAILED
    account = _account(store)
    assert (account.balance_micros, account.held_micros) == (100_000_000, 0)


@pytest.mark.asyncio
async def test_a_lost_answer_keeps_the_hold_and_stops_the_account(frozen_clock: Any) -> None:
    store = _store_with(100_000_000)
    rail = ScriptedRail(broadcast=OUTCOME_UNKNOWN)
    runner = MovementRunner(store)
    movement, _ = store.create_movement(_withdrawal(40_000_000))

    settled = await runner.advance(movement.movement_id, rail)

    assert settled.status == NEEDS_REVIEW
    account = _account(store)
    assert (account.balance_micros, account.held_micros) == (100_000_000, 40_000_000)
    assert account.blocked_reason
    with pytest.raises(AccountBlocked):
        store.place_hold(hold_id="h2", account_id=account.account_id, micros=1_000_000, reason="withdrawal")


@pytest.mark.asyncio
async def test_a_balance_below_the_ledger_is_mirrored_and_caps_what_can_be_withdrawn(
    frozen_clock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store_with(100_000_000)
    rail = ScriptedRail()
    registry = FakeRegistry({"wallet_address": WALLET, "withdraw_to": BOUND})

    async def chain_balance(address: str) -> int:
        return 70_000_000  # $30 went on orders the CLOB filled

    service = TreasuryService(
        store,
        registry_factory=lambda _user: registry,
        rail_factory=lambda *_a: rail,
        chain_balance=chain_balance,
    )

    decisions = await service.sync_user(USER)

    assert decisions == {"polymarket": "mirror"}
    assert _account(store).balance_micros == 70_000_000
    monkeypatch.setenv("TREASURY_MOVEMENTS_ENABLED", "1")
    with pytest.raises(MovementRefused):
        await service.request_withdrawal(USER, amount="80")
    assert rail.prepared == 0


def test_one_arrival_seen_by_two_observers_is_credited_once(frozen_clock: Any) -> None:
    store = _store_with(0)
    snapshot = _account(store)  # both observers read version 0

    deposits.apply_sync(store, snapshot, 25_000_000, inflight=False)
    deposits.apply_sync(store, snapshot, 50_000_000, inflight=False)
    assert _account(store).balance_micros == 25_000_000

    deposits.apply_sync(store, _account(store), 50_000_000, inflight=False)
    assert _account(store).balance_micros == 50_000_000


@pytest.mark.asyncio
async def test_a_lagging_balance_read_after_a_withdrawal_is_not_credited_back(frozen_clock: Any) -> None:
    store = _store_with(100_000_000)
    runner = MovementRunner(store)
    movement, _ = store.create_movement(_withdrawal(40_000_000))
    await runner.advance(movement.movement_id, ScriptedRail(broadcast=OUTCOME_CONFIRMED))
    assert _account(store).balance_micros == 60_000_000

    # An RPC node a few blocks behind still reports the pre-withdrawal $100.
    inflight = deposits.account_inflight(
        store.list_movements(USER), "polymarket", deposits.now()
    )
    deposits.apply_sync(store, _account(store), 100_000_000, inflight=inflight)

    assert inflight is True
    assert _account(store).balance_micros == 60_000_000


@pytest.mark.asyncio
async def test_a_withdrawal_naming_a_removed_venue_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TREASURY_MOVEMENTS_ENABLED", "1")
    service = TreasuryService(_store_with(40_000_000), registry_factory=lambda _user: FakeRegistry({}))
    with pytest.raises(MovementRefused):
        await service.request_withdrawal(USER, venue="jupiter", amount="1")
