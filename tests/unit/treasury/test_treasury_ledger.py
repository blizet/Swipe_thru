"""The treasury ledger's money rules (``treasury.ledger``, ``treasury.reconcile``).

Every assertion is a literal in micro-USDC. A ledger that is off by one micro
here is off by one micro for every user, and the Postgres functions in
``20261009000002_treasury_ledger.sql`` enforce these same rules.
"""
from __future__ import annotations

import pytest

from treasury import ledger, reconcile

USER = "user-1"


def _funded(micros: int, venue: str = "polymarket") -> ledger.Ledger:
    book = ledger.Ledger()
    book.post(ledger.deposit(user_id=USER, venue=venue, micros=micros, posting_id=f"seed:{venue}"))
    return book


def test_a_hold_beyond_what_is_available_is_refused_and_reserves_nothing() -> None:
    book = _funded(100_000_000)
    account = ledger.user_account(USER, "polymarket")
    book.place_hold(hold_id="h1", account_id=account, micros=60_000_000, reason="withdrawal")
    with pytest.raises(ledger.InsufficientFunds):
        book.place_hold(hold_id="h2", account_id=account, micros=60_000_000, reason="withdrawal")
    assert (book.balance(account), book.held(account), book.available(account)) == (
        100_000_000,
        60_000_000,
        40_000_000,
    )


def test_a_posting_replayed_under_the_same_id_is_applied_once() -> None:
    book = ledger.Ledger()
    deposit = ledger.deposit(user_id=USER, venue="polymarket", micros=25_000_000, posting_id="d1")
    assert book.post(deposit) is True
    assert book.post(deposit) is False
    assert book.balance(ledger.user_account(USER, "polymarket")) == 25_000_000
    assert book.balance(ledger.external_account("polymarket")) == -25_000_000


def test_an_unbalanced_posting_is_refused_whole() -> None:
    book = ledger.Ledger()
    account = ledger.user_account(USER, "polymarket")
    lopsided = ledger.Posting(
        posting_id="bad",
        kind=ledger.KIND_DEPOSIT,
        entries=(
            ledger.Entry(account, 10_000_000),
            ledger.Entry(ledger.external_account("polymarket"), -9_999_999),
        ),
    )
    with pytest.raises(ledger.LedgerError, match="does not balance"):
        book.post(lopsided)
    assert book.balance(account) == 0
    assert "bad" not in book.postings


def test_a_withdrawal_spends_its_own_hold_and_cannot_overdraw_without_one() -> None:
    book = _funded(100_000_000)
    account = ledger.user_account(USER, "polymarket")
    book.place_hold(hold_id="h1", account_id=account, micros=70_000_000, reason="withdrawal")

    # Another withdrawal cannot spend money the hold reserved.
    with pytest.raises(ledger.InsufficientFunds):
        book.post(ledger.withdrawal(user_id=USER, venue="polymarket", micros=50_000_000, posting_id="w0"))

    book.post(
        ledger.withdrawal(user_id=USER, venue="polymarket", micros=70_000_000, posting_id="w1", hold_id="h1")
    )
    assert (book.balance(account), book.held(account)) == (30_000_000, 0)
    assert book.holds["h1"].status == ledger.HOLD_SPENT


def test_observed_venue_activity_may_take_an_account_below_its_holds() -> None:
    # A fact from the chain is recorded even when it contradicts a reservation;
    # refusing it would leave the ledger claiming money the venue already spent.
    book = _funded(50_000_000, "polymarket")
    account = ledger.user_account(USER, "polymarket")
    book.place_hold(hold_id="h1", account_id=account, micros=40_000_000, reason="withdrawal")
    book.post(
        ledger.venue_activity(user_id=USER, venue="polymarket", delta_micros=-30_000_000, posting_id="a1")
    )
    assert (book.balance(account), book.available(account)) == (20_000_000, -20_000_000)


def test_amounts_truncate_to_the_micro_and_refuse_floats() -> None:
    assert ledger.to_micros("14.625485") == 14_625_485
    assert ledger.to_micros("0.00000199") == 1  # extra decimals are never rounded up
    assert ledger.to_micros("-1.0000005") == -1_000_000
    assert ledger.format_usd(12_500_000) == "12.500000"
    with pytest.raises(ledger.LedgerError):
        ledger.to_micros(0.1)


def test_a_strict_account_below_the_ledger_blocks_and_a_mirrored_one_follows_the_chain() -> None:
    def decide(chain: int, mode: str) -> tuple[str, int]:
        result = reconcile.decide(
            ledger_micros=100_000_000, chain_micros=chain, inflight=False, mode=mode
        )
        return result.action, result.delta_micros

    assert decide(125_000_000, reconcile.MODE_STRICT) == ("credit", 25_000_000)
    assert decide(99_990_000, reconcile.MODE_STRICT) == ("ok", 0)  # one cent: tolerance
    assert decide(99_989_999, reconcile.MODE_STRICT) == ("block", -10_001)
    assert decide(80_000_000, reconcile.MODE_MIRROR) == ("mirror", -20_000_000)
    assert reconcile.sync_mode("polymarket") == reconcile.MODE_MIRROR


def test_nothing_is_credited_or_blocked_while_a_movement_is_in_flight() -> None:
    for chain in (0, 250_000_000):
        decision = reconcile.decide(
            ledger_micros=100_000_000, chain_micros=chain, inflight=True, mode=reconcile.MODE_STRICT
        )
        assert (decision.action, decision.delta_micros) == ("wait", 0)


def test_an_account_postgres_now_refuses_is_refused_by_the_ledger_too() -> None:
    # treasury_accounts_venue_check and _owner_kind_check accept only Polymarket
    # and the user/external/activity owners; the pool and other venues are gone.
    for removed in ("jupiter", "hyperliquid", ""):
        with pytest.raises(ledger.LedgerError):
            ledger.user_account(USER, removed)
        with pytest.raises(ledger.LedgerError):
            ledger.external_account(removed)
    with pytest.raises(ledger.LedgerError):
        ledger.owner_kind("pool:polymarket")
    assert ledger.user_account(USER) == "user:user-1:polymarket"
