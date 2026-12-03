"""Three modules define "this order still ties up capital". They must agree.

The shared-wallet pool is the sum of two ledgers, and an order moves from one
to the other as it fills:

* ``trading.service`` decides, from an ``OrderStatus``, whether to keep the
  in-flight hold (``_RESTING_STATUSES``).
* ``trading.live._apply_fill`` translates the same venue response into a
  ``live_order_status`` string and writes it onto the position row.
* ``trading.allocation`` decides, from that string, whether the row counts
  toward ``committed_usd`` (``RESTING_ORDER_STATUSES``).

Three vocabularies, three modules, one invariant. Nothing pinned them together
before, and drift is silent in both directions: an order counted by neither
ledger overstates the free balance, and an order counted by both understates it
— which is exactly the bug that made a $400 resting order consume $800 of a
$1,000 wallet.
"""
from __future__ import annotations

from decimal import Decimal

from trading.allocation import RESTING_ORDER_STATUSES
from trading.domain.models import OrderRecord
from trading.domain.order_state import OrderStatus
from trading.live import (
    STATUS_MATCHED,
    STATUS_PARTIAL,
    STATUS_PENDING,
    STATUS_SUBMITTING,
    _apply_fill,
)
from trading.service import _RESTING_STATUSES


class _Position:
    """Only the two attributes ``_apply_fill`` writes."""

    exchange_order_id = ""
    shares: float | None = None


def _record(*, size: str, filled: str, status: OrderStatus) -> OrderRecord:
    return OrderRecord(
        id="o1",
        exchange_order_id="x1",
        token_id="t1",
        side="BUY",
        size=Decimal(size),
        filled_size=Decimal(filled),
        status=status,
        correlation_id="c1",
    )


def test_apply_fill_and_the_allocation_ledger_agree_on_what_is_resting() -> None:
    unfilled = _apply_fill(
        _Position(),
        _record(size="10", filled="0", status=OrderStatus.LIVE),
        requested=Decimal("10"),
    )
    partial = _apply_fill(
        _Position(),
        _record(size="10", filled="4", status=OrderStatus.LIVE),
        requested=Decimal("10"),
    )
    full = _apply_fill(
        _Position(),
        _record(size="10", filled="10", status=OrderStatus.MATCHED),
        requested=Decimal("10"),
    )

    assert unfilled == STATUS_PENDING
    assert partial == STATUS_PARTIAL
    assert full == STATUS_MATCHED

    assert unfilled in RESTING_ORDER_STATUSES, (
        "trading.live._apply_fill returns "
        f"{unfilled!r} for an unfilled order, which "
        "trading.allocation.RESTING_ORDER_STATUSES does not count — the "
        "collateral is still at the venue and would vanish from the pool"
    )
    assert partial in RESTING_ORDER_STATUSES, (
        "trading.live._apply_fill returns "
        f"{partial!r} for a partial fill, which "
        "trading.allocation.RESTING_ORDER_STATUSES does not count — the "
        "unfilled remainder is still resting"
    )
    assert full not in RESTING_ORDER_STATUSES, (
        "trading.live._apply_fill returns "
        f"{full!r} for a complete fill, and "
        "trading.allocation.RESTING_ORDER_STATUSES counts it — the collateral "
        "has already left the wallet, so the balance reflects it once and the "
        "row must not claim it a second time"
    )


def test_the_pre_submission_status_is_counted_by_the_allocation_ledger() -> None:
    # trading.live stamps this before the venue is contacted. If the ledger
    # stopped counting it, an order in flight would be invisible to the pool.
    assert STATUS_SUBMITTING in RESTING_ORDER_STATUSES, (
        f"trading.live.STATUS_SUBMITTING ({STATUS_SUBMITTING!r}) is not in "
        "trading.allocation.RESTING_ORDER_STATUSES"
    )


def test_an_order_the_service_still_holds_produces_a_row_the_ledger_counts() -> None:
    # The cross-vocabulary hinge: trading.service keeps the in-flight hold for
    # these statuses, so the row trading.live writes must be one that
    # trading.allocation also counts. If the two disagreed, an order would be
    # held but uncounted (or counted but released) and the pool would drift.
    for status in sorted(_RESTING_STATUSES, key=lambda s: s.value):
        live_status = _apply_fill(
            _Position(),
            _record(size="10", filled="0", status=status),
            requested=Decimal("10"),
        )
        assert live_status in RESTING_ORDER_STATUSES, (
            f"trading.service._RESTING_STATUSES keeps the hold for {status!r}, "
            f"but trading.live._apply_fill maps it to {live_status!r}, which "
            "trading.allocation.RESTING_ORDER_STATUSES does not count"
        )


def test_partial_exit_history_survives_the_position_store_boundary() -> None:
    from agents.store import _sim_position_from_row, _sim_position_row
    from contracts.runtime.position import SimulatedPosition

    history = [{'type': 'partial_exit', 'order_id': 'x1', 'shares': 40.0,
                'cost_usd': 16.0, 'proceeds_usd': 32.0}]
    held = SimulatedPosition(user_id='u1', agent_id='a1', condition_id='c1', shares=60,
                             stake_usd=24, lifecycle_events=history)
    decoded = SimulatedPosition.from_dict(held.to_dict())
    restored = _sim_position_from_row(_sim_position_row(decoded, trading_mode='live'))
    assert restored.lifecycle_events == history, (
        'contracts.runtime.position and agents.store must preserve partial-exit history across writes'
    )
