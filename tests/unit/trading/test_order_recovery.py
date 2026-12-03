"""A live order that failed, vanished or was left over is recovered or reported.

From the live audit: refused take-profit sells were filed as "outcome unknown"
and never sent again, an unknown buy was retried tens of thousands of times with
nobody told, and a part-filled buy kept resting after its position closed.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from polymarket.errors import RateLimitError, RequestRejectedError, TransportError

from contracts.runtime.orders import OrderIntentV1
from contracts.runtime.position import SimulatedPosition
from trading import intent_processor
from trading.config import ConfigError
from trading.domain.models import CancelResult, KillSwitchActiveError, OrderRecord, OrderRequest
from trading.domain.order_state import OrderStatus
from trading.execution_errors import TradingBlocked
from trading.settlement import cancel_resting_sell, exit_live_position
from trading.submissions import SubmissionUncertain, submit_once

CONFIG = SimpleNamespace(user_id="u", agent_id="a", trading_mode="live")
MARKED = intent_processor.UNCERTAIN_MARK + "] order is submitting"


def _began(when: datetime) -> str:
    """The stored error of an uncertain attempt whose run began at ``when``."""
    return intent_processor.uncertain_error(when.timestamp(), "order is submitting")
OLD = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()


def _record(status: OrderStatus, *, order_id: str = "x1") -> OrderRecord:
    return OrderRecord(
        id="r1", exchange_order_id=order_id, token_id="t", side="SELL", size=Decimal(8),
        status=status, correlation_id="c",
    )


class _Journal:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = {row["idempotency_key"]: row for row in rows or []}

    def begin_order_submission(self, key, **row):
        if key in self.rows:
            return False
        self.rows[key] = {"idempotency_key": key, **row, "status": "submitting"}
        return True

    def get_order_submission(self, key):
        return self.rows.get(key)

    def record_order_submission(self, key, record):
        self.rows[key].update(status="submitted", record=record)

    def record_order_cancelled(self, key, record):
        self.rows[key].update(record=record)

    def release_order_submission(self, key):
        del self.rows[key]

    def list_target_submissions(self, position_id, **_scope):
        return [r for k, r in self.rows.items() if k.startswith(f"{position_id}:target:")]


class _Venue:
    def __init__(self, *, open_sell: bool | None = False, order: OrderStatus | None = None,
                 cancel: Exception | bool = True, answered: bool = True) -> None:
        self.open_sell, self.order, self.cancel = open_sell, order, cancel
        self.answered = answered
        self.sent: list[OrderRequest] = []
        self.cancelled: list[str] = []

    async def execute_order(self, config, request, *, stake_usd):
        self.sent.append(request)
        return _record(OrderStatus.LIVE, order_id="new")

    async def has_open_sell(self, config, token_id):
        return self.open_sell

    async def get_order(self, config, order_id):
        return None if self.order is None else _record(self.order, order_id=order_id)

    async def cancel_order(self, config, order_id):
        self.cancelled.append(order_id)
        if isinstance(self.cancel, Exception):
            raise self.cancel
        raw = {"not_canceled": {order_id: "gone"}} if self.answered else {}
        return CancelResult(order_id=order_id, success=self.cancel, raw=raw)


def _submit(journal: _Journal, error: Exception) -> OrderRecord:
    async def send():
        raise error

    request = OrderRequest(token_id="t", side="SELL", price=Decimal("0.9"), size=Decimal(8), idempotency_key="k")
    return asyncio.run(submit_once(journal, user_id="u", agent_id="a", request=request, submit=send))


class TestARefusalIsNotAnUnknownOutcome:
    def test_a_refused_order_is_journalled_as_failed_with_the_venues_reason(self) -> None:
        journal = _Journal()
        record = _submit(journal, RequestRejectedError("not enough balance / allowance", status=400))
        assert (record.status, journal.rows["k"]["status"]) == (OrderStatus.FAILED, "submitted")
        assert "not enough balance" in record.refusal_message

    @pytest.mark.parametrize(
        "error",
        [
            TransportError("read timed out"),
            RequestRejectedError("upstream error", status=502),
            RequestRejectedError("order is invalid. Duplicated.", status=400),
        ],
    )
    def test_anything_that_may_have_left_an_order_stays_uncertain(self, error: Exception) -> None:
        journal = _Journal()
        with pytest.raises(type(error)):
            _submit(journal, error)
        assert journal.rows["k"]["status"] == "submitting"

    def test_a_401_is_not_a_refusal_of_the_order(self) -> None:
        # Expired or rotated credentials say nothing about the order. Journalled
        # as refused it would be rejected for good under its key.
        journal = _Journal()
        with pytest.raises(RequestRejectedError):
            _submit(journal, RequestRejectedError("invalid api key", status=401))
        assert journal.rows == {}

    def test_a_403_is_a_refusal_because_a_geoblock_never_clears(self) -> None:
        # Resent on every poll it would never be rejected or reported.
        journal = _Journal()
        record = _submit(journal, RequestRejectedError("trading restricted in your region", status=403))
        assert (record.status, journal.rows["k"]["status"]) == (OrderStatus.FAILED, "submitted")

    def test_a_rate_limited_order_releases_its_claim_to_be_sent_again(self) -> None:
        journal = _Journal()
        with pytest.raises(RateLimitError):
            _submit(journal, RateLimitError("slow down"))
        assert journal.rows == {}


def _held(**kw: Any) -> SimulatedPosition:
    return SimulatedPosition(
        position_id="p", user_id="u", agent_id="a", condition_id="0x1", side="yes",
        stake_usd=kw.pop("stake_usd", 4.0),
        entry_price=kw.pop("entry_price", 0.5), token_id="t", shares=kw.pop("shares", 8.0),
        live_order_status=kw.pop("live_order_status", "matched"),
        exit_plan=[{"type": "take_profit", "threshold": 0.9}], **kw,
    )


def _row(status: str, record: OrderRecord | None = None, *, key: str = "p:target:0", at: str = OLD):
    return {
        "idempotency_key": key, "status": status, "updated_at": at,
        "record": None if record is None else record.model_dump(mode="json"),
    }


def _restore(monkeypatch, journal: _Journal, venue: _Venue) -> list[dict]:
    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
    monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
    patches: list[dict] = []
    asyncio.run(intent_processor.restore_take_profit(_stored(patches, _held()), CONFIG, _held()))
    return patches


def _stored(patches: list[dict], row: SimulatedPosition) -> SimpleNamespace:
    """A registry whose stored row is ``row``."""
    return SimpleNamespace(apply_position_patch=patches.append, find_simulated_position=lambda **kw: row)


class TestAMissingTakeProfitIsPlacedAgain:
    @pytest.mark.parametrize(
        "rows, venue",
        [
            ([], _Venue()),
            ([_row("submitting")], _Venue(open_sell=False)),
            ([_row("submitted", _record(OrderStatus.FAILED))], _Venue()),
            ([_row("submitted", _record(OrderStatus.LIVE))], _Venue(order=OrderStatus.CANCELLED)),
        ],
        ids=["never-sent", "unanswered-and-not-open", "refused", "cancelled-since"],
    )
    def test_when_no_sell_can_be_resting(self, monkeypatch, rows, venue) -> None:
        venue.sent.clear()
        patches = _restore(monkeypatch, _Journal([dict(r) for r in rows]), venue)
        assert [o.price for o in venue.sent] == [Decimal("0.9")]
        assert patches[-1]["target_sell_order_id"] == "new"

    @pytest.mark.parametrize(
        "rows, venue",
        [
            ([_row("submitting")], _Venue(open_sell=True)),
            ([_row("submitting")], _Venue(open_sell=None)),
            ([_row("submitting", at=datetime.now(timezone.utc).isoformat())], _Venue()),
            ([_row("submitted", _record(OrderStatus.LIVE))], _Venue(order=None)),
            ([_row("submitted", _record(OrderStatus.FAILED), key=f"p:target:{i}") for i in range(5)], _Venue()),
        ],
        ids=["open-on-venue", "venue-unreadable", "just-sent", "order-unreadable", "attempts-spent"],
    )
    def test_but_never_when_one_may_exist_or_the_attempts_are_spent(self, monkeypatch, rows, venue) -> None:
        venue.sent.clear()
        assert _restore(monkeypatch, _Journal([dict(r) for r in rows]), venue) == []
        assert venue.sent == []

    @pytest.mark.parametrize("status", [OrderStatus.LIVE, OrderStatus.MATCHED])
    def test_a_journalled_sell_the_row_lost_is_linked_back_not_sent_again(self, monkeypatch, status) -> None:
        # The venue took the restored sell but saving its id failed. Unlinked,
        # its fill would never be booked.
        venue = _Venue(order=status)
        patches = _restore(monkeypatch, _Journal([_row("submitted", _record(OrderStatus.LIVE))]), venue)
        assert venue.sent == []
        assert [p["target_sell_order_id"] for p in patches] == ["x1"]

    def test_a_sell_whose_fill_is_already_booked_does_not_block_a_new_one(self, monkeypatch) -> None:
        journal = _Journal([_row("submitted", _record(OrderStatus.LIVE))])
        venue = _Venue(order=OrderStatus.MATCHED)
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        patches: list[dict] = []
        position = _held(lifecycle_events=[{"type": "partial_exit", "order_id": "x1", "shares": 8.0}])
        asyncio.run(intent_processor.restore_take_profit(_stored(patches, position), CONFIG, position))
        assert [o.price for o in venue.sent] == [Decimal("0.9")]
        assert patches[-1]["target_sell_order_id"] == "new"

    @pytest.mark.parametrize(
        "now",
        [
            {"live_order_status": "stopping"},
            {"status": "closed"},
            {"shares": 5.0},
            {"target_sell_order_id": "other"},
        ],
        ids=["stop-claimed", "closed", "resized", "already-covered"],
    )
    @pytest.mark.parametrize("rows", [[], [_row("submitted", _record(OrderStatus.LIVE))]], ids=["send", "relink"])
    def test_a_row_another_path_changed_since_it_was_read_is_left_alone(self, monkeypatch, now, rows) -> None:
        journal = _Journal([dict(r) for r in rows])
        venue = _Venue(order=OrderStatus.LIVE)
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        patches: list[dict] = []
        asyncio.run(intent_processor.restore_take_profit(_stored(patches, _held(**now)), CONFIG, _held()))
        assert venue.sent == [] and patches == []

    @pytest.mark.parametrize(
        "refusal",
        [TradingBlocked("agent trading is paused"), KillSwitchActiveError(), ConfigError("not armed")],
        ids=["paused", "kill-switch", "disarmed"],
    )
    def test_an_account_that_may_not_trade_is_not_reported_as_a_failed_sell(self, monkeypatch, refusal) -> None:
        venue = _Venue()
        reports: list[Any] = []

        async def blocked(config, request, *, stake_usd):
            raise refusal

        async def report(*a, **kw):
            reports.append(a)

        venue.execute_order = blocked
        monkeypatch.setattr(intent_processor, "record_target_refusal", report)
        assert _restore(monkeypatch, _Journal(), venue) == []
        assert reports == []

    def test_a_retried_adjustment_stays_uncertain_while_its_sell_is_unanswered(self, monkeypatch) -> None:
        # The first attempt saves the new plan, so on the retry nothing looks
        # moved. It must not pass as processed with its sell unaccounted for.
        journal = _Journal([_row("submitted", _record(OrderStatus.LIVE, order_id="old"))])
        venue = _Venue()

        async def lost(config, request, *, stake_usd):
            async def send():
                venue.sent.append(request)
                raise TransportError("read timed out")

            return await submit_once(journal, user_id="u", agent_id="a", request=request, submit=send)

        venue.execute_order = lost
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        position = _held(target_sell_order_id="old")

        def save(patch):
            position.exit_plan = patch.get("exit_plan", position.exit_plan)
            position.target_sell_order_id = patch.get("target_sell_order_id", position.target_sell_order_id)

        registry = SimpleNamespace(list_simulated_positions=lambda **kw: [position], apply_position_patch=save)
        operation = {"position_id": "p", "operation_id": "o",
                     "exit_conditions": [{"type": "take_profit", "threshold": 0.8}]}
        with pytest.raises(TransportError):
            asyncio.run(intent_processor._adjust(registry, CONFIG, dict(operation)))
        for _ in range(2):
            with pytest.raises(SubmissionUncertain):
                asyncio.run(intent_processor._adjust(registry, CONFIG, dict(operation)))
        assert len(venue.sent) == 1 and position.target_sell_order_id == ""

    def test_cancelling_the_take_profit_is_not_undone_by_a_restore(self, monkeypatch) -> None:
        journal = _Journal([_row("submitted", _record(OrderStatus.LIVE, order_id="old"))])
        venue = _Venue(order=OrderStatus.CANCELLED)
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        saved: list[SimulatedPosition] = []
        position = _held(target_sell_order_id="old")
        registry = SimpleNamespace(
            list_simulated_positions=lambda **kw: [position], save_simulated_position=saved.append,
            find_simulated_position=lambda **kw: position, apply_position_patch=lambda patch: None,
        )
        asyncio.run(intent_processor._cancel(registry, CONFIG, {"position_id": "p"}))
        assert venue.cancelled == ["old"] and saved
        assert (position.target_sell_order_id, position.exit_plan) == ("", [])
        assert journal.rows["p:target:0"]["record"]["raw"]["cancelled_by_us"] is True
        asyncio.run(intent_processor.restore_take_profit(registry, CONFIG, position))
        assert venue.sent == []

    def test_cancelling_when_no_sell_rests_still_removes_the_take_profit(self, monkeypatch) -> None:
        venue = _Venue()
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: _Journal())
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        saved: list[SimulatedPosition] = []
        position = _held()
        registry = SimpleNamespace(list_simulated_positions=lambda **kw: [position],
                                   save_simulated_position=saved.append)
        asyncio.run(intent_processor._cancel(registry, CONFIG, {"position_id": "p"}))
        assert saved and position.exit_plan == [] and venue.cancelled == []

    def test_cancelling_also_pulls_a_journalled_sell_the_row_lost(self, monkeypatch) -> None:
        journal = _Journal([_row("submitted", _record(OrderStatus.LIVE, order_id="lost"))])
        venue = _Venue(order=OrderStatus.LIVE)
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        position = _held()
        registry = SimpleNamespace(list_simulated_positions=lambda **kw: [position],
                                   save_simulated_position=lambda p: p)
        asyncio.run(intent_processor._cancel(registry, CONFIG, {"position_id": "p"}))
        assert venue.cancelled == ["lost"] and position.exit_plan == []

    def test_only_a_cancelled_old_sell_is_written_as_cleared(self, monkeypatch) -> None:
        # With no old sell there is nothing to erase, and an id another path
        # stored meanwhile must stay.
        def run(target: str) -> dict:
            venue = _Venue()

            async def refused(config, request, *, stake_usd):
                return _record(OrderStatus.FAILED)

            venue.execute_order = refused
            monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: _Journal())
            monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
            patches: list[dict] = []
            position = _held(target_sell_order_id=target)
            registry = SimpleNamespace(list_simulated_positions=lambda **kw: [position],
                                       apply_position_patch=patches.append)
            operation = {"position_id": "p", "exit_conditions": [{"type": "take_profit", "threshold": 0.8}]}
            with pytest.raises(intent_processor.ExecutionIntentRejected):
                asyncio.run(intent_processor._adjust(registry, CONFIG, operation))
            return patches[-1]

        assert run("old")["_clear_target_sell"] is True
        assert not run("").get("_clear_target_sell")

    def _revise(self, monkeypatch, *, stored: SimulatedPosition, operation: dict) -> list[dict]:
        journal = _Journal([_row("submitted", _record(OrderStatus.LIVE, order_id="old"))])
        venue = _Venue()
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        patches: list[dict] = []
        read = _held(target_sell_order_id="old")  # what the adjust read first; moving the sell rewrites it
        registry = SimpleNamespace(
            list_simulated_positions=lambda **kw: [read], find_simulated_position=lambda **kw: stored,
            apply_position_patch=patches.append,
        )
        asyncio.run(intent_processor._adjust(registry, CONFIG, operation))
        return patches

    def test_moving_only_the_take_profit_is_a_new_reasoning_version(self, monkeypatch) -> None:
        # Moving the sell puts the new plan on the position that was read, so a
        # version built from it saw no change and was never stored.
        stored = _held(target_sell_order_id="old", entry_run_id="run-entry")
        operation = {"position_id": "p", "exit_conditions": [{"type": "take_profit", "threshold": 0.8}],
                     "context": {"run_id": "run-2"}}
        [patch] = self._revise(monkeypatch, stored=stored, operation=operation)
        versions = [e for e in patch["lifecycle_events"] if e.get("type") == "thesis_revision"]
        assert [(v["version"], v["run_id"]) for v in versions] == [(1, "run-entry"), (2, "run-2")]
        # v1 is seeded with the plan the entry had, not the one just set.
        assert versions[0]["exit_plan"][0]["threshold"] == 0.9
        assert versions[1]["exit_plan"][0]["threshold"] == 0.8

    def test_a_sale_booked_during_the_venue_calls_is_not_written_over(self, monkeypatch) -> None:
        sale = {"type": "partial_exit", "order_id": "s1", "shares": 2.0, "cost_usd": 1.0}
        stored = _held(target_sell_order_id="old", lifecycle_events=[sale])  # booked while the sell moved
        operation = {"position_id": "p", "exit_conditions": [{"type": "take_profit", "threshold": 0.8}],
                     "context": {"run_id": "run-2"}}
        [patch] = self._revise(monkeypatch, stored=stored, operation=operation)
        assert sale in patch["lifecycle_events"]

    def _revise_with(self, monkeypatch, find) -> tuple[list[dict], Any]:
        journal = _Journal([_row("submitted", _record(OrderStatus.LIVE, order_id="old"))])
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: _Venue())
        patches: list[dict] = []
        read = _held(target_sell_order_id="old")
        registry = SimpleNamespace(
            list_simulated_positions=lambda **kw: [read], find_simulated_position=find,
            apply_position_patch=patches.append,
        )
        operation = {"position_id": "p", "thesis": "new view", "context": {"run_id": "run-2"},
                     "exit_conditions": [{"type": "take_profit", "threshold": 0.8}]}
        return patches, lambda: asyncio.run(intent_processor._adjust(registry, CONFIG, operation))

    def test_a_row_that_cannot_be_read_is_not_overwritten_with_the_old_copy(self, monkeypatch) -> None:
        # A stop may have booked a sale during the venue calls. Writing the list
        # read before them would drop it, and recovery would count those shares
        # as new inventory. A failed read retries the adjustment instead.
        def unreadable(**kw):
            raise RuntimeError("database unavailable")

        patches, run = self._revise_with(monkeypatch, unreadable)
        with pytest.raises(RuntimeError, match="database unavailable"):
            run()
        assert patches == []

    @pytest.mark.parametrize("now", [None, {"status": "closed"}, {"position_id": "other"}], ids=["gone", "closed", "other"])
    def test_a_row_that_is_gone_or_closed_gets_no_reasoning_version(self, monkeypatch, now) -> None:
        stored = None if now is None else _held(target_sell_order_id="old", **now) if "status" in now else None
        if now == {"position_id": "other"}:
            stored = _held(target_sell_order_id="old")
            stored.position_id = "other"
        patches, run = self._revise_with(monkeypatch, lambda **kw: stored)
        run()
        # The revision itself is still saved; only the version built from a stale copy is not.
        assert patches[-1]["current_thesis"] == "new view" and "lifecycle_events" not in patches[-1]

    def test_a_spent_restore_budget_does_not_block_a_new_target(self, monkeypatch) -> None:
        # Five refusals in a row stopped the automatic restores. A revision that
        # names a new target is a new decision: it is placed, not reported as an
        # unknown order that was never sent.
        rows = [_row("submitted", _record(OrderStatus.FAILED), key=f"p:target:restore:{i}") for i in range(5)]
        venue = _Venue()
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: _Journal(rows))
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        patches: list[dict] = []
        position = _held()
        registry = SimpleNamespace(
            list_simulated_positions=lambda **kw: [position], find_simulated_position=lambda **kw: position,
            apply_position_patch=patches.append,
        )
        operation = {"position_id": "p", "operation_id": "o", "thesis": "new view",
                     "exit_conditions": [{"type": "take_profit", "threshold": 0.8}]}
        asyncio.run(intent_processor._adjust(registry, CONFIG, operation))
        assert [o.idempotency_key for o in venue.sent] == ["p:target:o"]
        assert patches[-1]["target_sell_order_id"] == "new" and patches[-1]["current_thesis"] == "new view"

    def test_a_spent_budget_still_blocks_a_restore_without_a_new_target(self, monkeypatch) -> None:
        rows = [_row("submitted", _record(OrderStatus.FAILED), key=f"p:target:restore:{i}") for i in range(5)]
        venue = _Venue()
        assert _restore(monkeypatch, _Journal(rows), venue) == [] and venue.sent == []

    def test_a_refused_restore_is_reported_as_refused_not_unconfirmed(self, monkeypatch) -> None:
        seen: list[str] = []

        async def record(intent, rejected, **kw):
            seen.append(rejected[0]["error"])

        monkeypatch.setattr("trading.execution_outcome.record_outcome", record)
        for error in (
            intent_processor.ExecutionIntentRejected("no take-profit sell is resting: price out of range"),
            TransportError("read timed out"),
        ):
            asyncio.run(intent_processor.record_target_refusal(
                CONFIG, error, position_id="p", run_id="r", trigger_id="t"))
        assert seen[0] == "no take-profit sell is resting: price out of range"
        assert seen[1].startswith("take-profit sell could not be confirmed")

    def test_a_failed_replacement_after_the_cancel_still_saves_the_cleared_sell(self, monkeypatch) -> None:
        # The old sell is cancelled, then the new one times out. Its stored id
        # must not survive: restore would skip the row and retries would cancel
        # a dead order forever.
        journal = _Journal([_row("submitted", _record(OrderStatus.LIVE, order_id="old"))])
        venue = _Venue()

        async def timeout(config, request, *, stake_usd):
            venue.sent.append(request)
            raise TransportError("read timed out")

        venue.execute_order = timeout
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        patches: list[dict] = []
        position = _held(target_sell_order_id="old")
        registry = SimpleNamespace(list_simulated_positions=lambda **kw: [position],
                                   apply_position_patch=patches.append)
        plan = [{"type": "take_profit", "threshold": 0.8}]
        with pytest.raises(TransportError):
            asyncio.run(intent_processor._adjust(
                registry, CONFIG, {"position_id": "p", "operation_id": "o", "exit_conditions": plan}))
        assert venue.cancelled == ["old"] and len(venue.sent) == 1
        assert (patches[-1]["target_sell_order_id"], patches[-1]["exit_plan"]) == ("", plan)
        assert patches[-1]["_clear_target_sell"] is True

    def test_a_refused_cancel_saves_nothing_so_the_book_matches_the_venue(self, monkeypatch) -> None:
        venue = _Venue(cancel=False)
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: _Journal())
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        patches: list[dict] = []
        position = _held(target_sell_order_id="old")
        registry = SimpleNamespace(list_simulated_positions=lambda **kw: [position],
                                   apply_position_patch=patches.append)
        with pytest.raises(RuntimeError, match="could not be cancelled"):
            asyncio.run(intent_processor._adjust(registry, CONFIG, {
                "position_id": "p", "exit_conditions": [{"type": "take_profit", "threshold": 0.8}]}))
        assert patches == [] and venue.sent == []

    def test_ordinary_revisions_do_not_use_up_the_restore_budget(self, monkeypatch) -> None:
        # Five target moves, each pulled on purpose, then the resting sell is
        # lost. None of them was a refusal, so the sell is placed again.
        pulled = _record(OrderStatus.CANCELLED)
        pulled.raw = {"cancelled_by_us": True}
        rows = [_row("submitted", pulled, key=f"p:target:{i}") for i in range(5)]
        venue = _Venue()
        patches = _restore(monkeypatch, _Journal(rows), venue)
        assert [o.idempotency_key for o in venue.sent] == ["p:target:restore:0"]
        assert patches[-1]["target_sell_order_id"] == "new"

    def test_an_exchange_that_cancels_every_restored_sell_is_not_sold_into_forever(self, monkeypatch) -> None:
        # Each journalled as resting, each ended by the exchange: none refused
        # at the time, all of them failed attempts.
        rows = [_row("submitted", _record(OrderStatus.LIVE, order_id=f"x{i}"), key=f"p:target:restore:{i}")
                for i in range(5)]
        journal = _Journal(rows)
        venue = _Venue(order=OrderStatus.CANCELLED)
        assert _restore(monkeypatch, journal, venue) == [] and venue.sent == []
        record = journal.rows["p:target:restore:0"]["record"]
        assert (record["status"], "cancelled_by_us" in record["raw"]) == ("CANCELLED", False)

    def test_a_sell_that_rested_ends_a_run_of_refusals(self, monkeypatch) -> None:
        rows = [_row("submitted", _record(OrderStatus.FAILED), key=f"p:target:{i}", at=OLD) for i in range(4)]
        rows[2] = _row("submitted", _record(OrderStatus.CANCELLED, order_id="gone"), key="p:target:2")
        rows[2]["record"]["raw"] = {"cancelled_by_us": True}
        venue = _Venue()
        _restore(monkeypatch, _Journal(rows), venue)
        assert len(venue.sent) == 1

    def test_a_repeating_failure_is_reported_once_and_a_concurrent_claim_not_at_all(self, monkeypatch) -> None:
        reports: list[Any] = []

        async def report(config, record, **kw):
            reports.append(record)
            return True

        monkeypatch.setattr(intent_processor, "record_target_refusal", report)
        monkeypatch.setattr(intent_processor, "_target_reported", {})
        venue = _Venue()

        async def timeout(config, request, *, stake_usd):
            raise TransportError("read timed out")

        venue.execute_order = timeout
        for _ in range(3):
            _restore(monkeypatch, _Journal(), venue)
        assert len(reports) == 1

        async def claimed(config, request, *, stake_usd):
            raise SubmissionUncertain("order is submitting")

        venue.execute_order = claimed
        monkeypatch.setattr(intent_processor, "_target_reported", {})
        _restore(monkeypatch, _Journal(), venue)
        assert len(reports) == 1

    def test_a_report_that_was_not_stored_is_tried_again(self, monkeypatch) -> None:
        results = iter([False, True, True])
        reports: list[Any] = []

        async def report(config, record, **kw):
            reports.append(record)
            return next(results)

        monkeypatch.setattr(intent_processor, "record_target_refusal", report)
        monkeypatch.setattr(intent_processor, "_target_reported", {})
        venue = _Venue()

        async def timeout(config, request, *, stake_usd):
            raise TransportError("read timed out")

        venue.execute_order = timeout
        for _ in range(3):
            _restore(monkeypatch, _Journal(), venue)
        assert len(reports) == 2

    def test_cancelling_a_sell_journals_it_as_cancelled(self, monkeypatch) -> None:
        journal = _Journal([_row("submitted", _record(OrderStatus.LIVE))])
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: journal)
        position = _held(target_sell_order_id="x1")
        assert asyncio.run(cancel_resting_sell(_Venue(), CONFIG, position)) == ""
        assert journal.rows["p:target:0"]["record"]["status"] == "CANCELLED"
        assert journal.rows["p:target:0"]["record"]["raw"]["cancelled_by_us"] is True


class TestTheRestOfAPartlyFilledBuy:
    def _exit(self, monkeypatch, venue: _Venue, position: SimulatedPosition):
        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: None)
        return asyncio.run(exit_live_position(venue, CONFIG, position))

    def test_a_position_that_never_filled_cancels_its_buy_before_closing(self, monkeypatch) -> None:
        venue = _Venue(order=OrderStatus.CANCELLED)
        position = _held(shares=0, live_order_status="pending", exchange_order_id="buy", exit_price=0.5)
        assert self._exit(monkeypatch, venue, position).is_closed
        assert venue.cancelled == ["buy"]

    def test_a_cancelled_buy_whose_final_fills_cannot_be_read_holds_the_close(self, monkeypatch) -> None:
        position = _held(shares=0, live_order_status="pending", exchange_order_id="buy", exit_price=0.5)
        outcome = self._exit(monkeypatch, _Venue(order=None), position)
        assert not outcome.is_closed and "final fills" in outcome.reason

    def test_fills_the_buy_made_since_it_was_saved_are_sold_too(self, monkeypatch) -> None:
        # Saved at 4 of 10 shares; by the cancel it had bought 8.
        venue = _ExitVenue(buy_filled=8)
        position = _held(shares=4.0, stake_usd=2.0, live_order_status="partial",
                         exchange_order_id="buy", exit_price=0.6)
        outcome = self._exit(monkeypatch, venue, position)
        assert [o.size for o in venue.sent] == [Decimal(8)]
        assert outcome.is_closed and (position.shares, position.stake_usd) == (8.0, 4.0)

    def test_new_fills_with_no_average_price_are_costed_at_the_limit(self, monkeypatch) -> None:
        # A record read back from the venue has no price of its own, only the
        # limit inside the venue's reply.
        venue = _ExitVenue(buy_filled=8, buy_price=None, buy_raw={"price": "0.5"})
        position = _held(shares=4.0, stake_usd=2.0, live_order_status="partial",
                         exchange_order_id="buy", exit_price=0.6)
        assert self._exit(monkeypatch, venue, position).is_closed
        assert [o.size for o in venue.sent] == [Decimal(8)] and position.stake_usd == 4.0

    def test_new_fills_with_no_price_at_all_keep_the_row_open_on_the_buy(self, monkeypatch) -> None:
        venue = _ExitVenue(buy_filled=8, buy_price=None)
        position = _held(shares=0, live_order_status="pending", exchange_order_id="buy", exit_price=0.5)
        outcome = self._exit(monkeypatch, venue, position)
        assert not outcome.is_closed and "no readable price" in outcome.reason

    @pytest.mark.parametrize(
        "venue",
        [
            _Venue(cancel=TimeoutError("no answer")),
            _Venue(cancel=False, answered=False),
            _Venue(cancel=False, order=OrderStatus.LIVE),
        ],
        ids=["raised", "unanswered", "still-resting"],
    )
    def test_it_stays_open_while_that_buy_cannot_be_cancelled(self, monkeypatch, venue) -> None:
        position = _held(shares=0, live_order_status="pending", exchange_order_id="buy", exit_price=0.5)
        outcome = self._exit(monkeypatch, venue, position)
        assert not outcome.is_closed and "entry order buy" in outcome.reason

    def test_a_refused_cancel_of_an_order_that_is_gone_does_not_block_the_close(self, monkeypatch) -> None:
        position = _held(shares=0, live_order_status="pending", exchange_order_id="buy", exit_price=0.5)
        assert self._exit(monkeypatch, _Venue(cancel=False), position).is_closed

    @pytest.mark.parametrize("label", [OrderStatus.UNKNOWN, OrderStatus.CREATED])
    def test_a_failed_cancel_and_an_unfinished_read_is_not_a_stopped_buy(self, label) -> None:
        # The read does not say the order is over, and the cancel did not
        # confirm it: it may still rest, so the row is not marked settled.
        from trading.settlement import cancel_entry_remainder

        position = _held(shares=4.0, live_order_status="partial", exchange_order_id="buy")
        venue = _ExitVenue(buy_filled=4, buy=label, cancel=TimeoutError("no answer"))
        reason = asyncio.run(cancel_entry_remainder(venue, CONFIG, position))
        assert f"reads {label.value}" in reason and position.live_order_status == "partial"

    def test_a_finished_read_settles_the_buy_whatever_the_cancel_said(self) -> None:
        from trading.settlement import cancel_entry_remainder

        position = _held(shares=4.0, live_order_status="partial", exchange_order_id="buy")
        venue = _ExitVenue(buy_filled=4, buy=OrderStatus.CANCELLED, cancel=TimeoutError("no answer"))
        assert asyncio.run(cancel_entry_remainder(venue, CONFIG, position)) == ""
        assert position.live_order_status == "matched"

    def test_a_cancel_that_raises_still_reads_the_buy_and_sells_what_it_bought(self, monkeypatch) -> None:
        # The call failed, but the order is over and holds 8: both are known.
        venue = _ExitVenue(buy_filled=8, cancel=TimeoutError("no answer"))
        position = _held(shares=4.0, stake_usd=2.0, live_order_status="partial",
                         exchange_order_id="buy", exit_price=0.6)
        outcome = self._exit(monkeypatch, venue, position)
        assert [o.size for o in venue.sent] == [Decimal(8)]
        assert outcome.is_closed and outcome.entry_open == ""

    def test_a_filled_buy_whose_cancel_errors_does_not_strand_a_partly_sold_row(self, monkeypatch) -> None:
        # A partly sold row is ``partial`` again, so its buy is cancelled once
        # more. The venue may turn that away for an order it already filled.
        position = _held(shares=4.0, stake_usd=2.0, live_order_status="partial",
                         exchange_order_id="buy", exit_price=0.6)
        venue = _ExitVenue(buy_filled=4, buy=OrderStatus.MATCHED, cancel=False, answered=False)
        outcome = self._exit(monkeypatch, venue, position)
        assert outcome.is_closed and outcome.entry_open == ""

    def test_a_filled_buy_is_left_alone(self, monkeypatch) -> None:
        venue = _Venue()
        self._exit(monkeypatch, venue, _held(shares=0, exchange_order_id="buy", exit_price=0.5))
        assert venue.cancelled == []


class _ExitVenue(_Venue):
    """Reads the entry buy as ``buy_filled`` shares bought; fills every sell at 0.6."""

    def __init__(self, *, buy_filled: float, buy: OrderStatus = OrderStatus.CANCELLED,
                 buy_price: str | None = "0.5", buy_raw: dict[str, Any] | None = None,
                 buy_avg: str | None = None, sell_fills: float | None = None,
                 sell_priced: bool = True, tradable: bool = True, **kw: Any) -> None:
        super().__init__(**kw)
        self.buy_filled, self.buy = buy_filled, buy
        self.buy_price, self.buy_raw, self.buy_avg = buy_price, buy_raw or {}, buy_avg
        self.sell_fills, self.sell_priced, self.tradable = sell_fills, sell_priced, tradable

    async def get_order(self, config, order_id):
        return OrderRecord(
            id="b", exchange_order_id=order_id, token_id="t", side="BUY", size=Decimal(10),
            price=None if self.buy_price is None else Decimal(self.buy_price), raw=self.buy_raw,
            filled_size=Decimal(str(self.buy_filled)), status=self.buy, correlation_id="c",
            avg_fill_price=None if self.buy_avg is None else Decimal(self.buy_avg),
        )

    async def resolve_market(self, config, *, condition_id, side):
        return SimpleNamespace(tradable=self.tradable, tick_size=Decimal("0.01"), market_id="m")

    async def redeem(self, config, *, condition_id):
        return True

    async def execute_order(self, config, request, *, stake_usd):
        self.sent.append(request)
        filled = request.size if self.sell_fills is None else Decimal(str(self.sell_fills))
        return OrderRecord(
            id="s", exchange_order_id=f"sell{len(self.sent)}", token_id="t", side="SELL",
            size=request.size, filled_size=filled,
            avg_fill_price=Decimal("0.6") if self.sell_priced else None,
            status=OrderStatus.MATCHED, correlation_id="c",
        )


class TestABuyThatCannotBeStopped:
    """Held shares are sold, but the row stays open on the buy until it stops."""

    def _book(self, monkeypatch, venue: _ExitVenue, position: SimulatedPosition) -> str:
        from trading.settlement import book_live_exit

        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: None)
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        reason, _ = asyncio.run(book_live_exit(None, CONFIG, position))
        return reason

    def _position(self) -> SimulatedPosition:
        return _held(shares=4.0, stake_usd=2.0, live_order_status="partial",
                     exchange_order_id="buy", exit_price=0.6)

    def test_the_sale_is_booked_and_the_row_stays_open_on_the_buy(self, monkeypatch) -> None:
        from trading.settlement import awaiting_entry_stop

        position = self._position()
        reason = self._book(monkeypatch, _ExitVenue(buy_filled=4, buy=OrderStatus.LIVE, cancel=TimeoutError("no answer")), position)
        assert "entry order buy" in reason
        assert (position.status, position.shares, position.exchange_order_id) == ("open", 0.0, "buy")
        assert position.realized_pnl_usd == pytest.approx(0.4)  # 4 x (0.6 - 0.5)
        assert awaiting_entry_stop(position)

    def test_it_closes_once_the_buy_stops_with_nothing_more_bought(self, monkeypatch) -> None:
        position = self._position()
        self._book(monkeypatch, _ExitVenue(buy_filled=4, buy=OrderStatus.LIVE, cancel=TimeoutError("no answer")), position)
        venue = _ExitVenue(buy_filled=4)
        assert self._book(monkeypatch, venue, position) == ""
        assert venue.sent == [] and (position.status, position.exit_price) == ("closed", 0.6)
        assert (position.realized_pnl_usd, position.stake_usd) == (pytest.approx(0.4), pytest.approx(2.0))

    def test_a_count_that_comes_round_again_is_a_new_sale_not_a_replay(self, monkeypatch) -> None:
        # Hold 8 of a 12-share buy that cannot be cancelled: the sale fills 4,
        # the buy then adds 4, and 8 are held again.
        position = _held(shares=8.0, stake_usd=4.0, live_order_status="partial",
                         exchange_order_id="buy", exit_price=0.6)
        first = _ExitVenue(buy_filled=8, buy=OrderStatus.LIVE, cancel=TimeoutError("no answer"), sell_fills=4)
        self._book(monkeypatch, first, position)
        assert (position.shares, [o.idempotency_key for o in first.sent]) == (4.0, ["p:exit:8"])
        second = _ExitVenue(buy_filled=12, buy=OrderStatus.LIVE, cancel=TimeoutError("no answer"))
        self._book(monkeypatch, second, position)
        assert [(o.idempotency_key, o.size) for o in second.sent] == [("p:exit:8:resold:1", Decimal(8))]

    def test_the_exit_key_a_sale_was_journalled_under_does_not_change(self) -> None:
        from trading.settlement import _exit_key

        # Booked before ``held_before`` was recorded: unknown, so the old key.
        old = _held(shares=8.0, lifecycle_events=[{"type": "partial_exit", "shares": 4.0, "order_id": "s"}])
        assert _exit_key(old) == "p:exit:8"
        # The count really repeats only when a booked sale was made at it.
        again = _held(shares=8.0, lifecycle_events=[
            {"type": "partial_exit", "shares": 4.0, "order_id": "s", "held_before": 8.0}])
        assert _exit_key(again) == "p:exit:8:resold:1"
        other = _held(shares=6.0, lifecycle_events=again.lifecycle_events)
        assert _exit_key(other) == "p:exit:6"
        # A sale that emptied the row keeps the shape it had.
        drained = _held(shares=4.0, lifecycle_events=[
            {"type": "partial_exit", "shares": 4.0, "entry_order_open": "buy", "held_before": 4.0}])
        assert _exit_key(drained) == "p:exit:4:after:1"

    def test_a_close_by_redemption_waits_for_a_buy_that_cannot_be_stopped(self, monkeypatch) -> None:
        from trading.settlement import awaiting_entry_stop

        position = self._position()
        venue = _ExitVenue(buy_filled=4, buy=OrderStatus.LIVE, cancel=TimeoutError("no answer"), tradable=False)
        reason = self._book(monkeypatch, venue, position)
        assert "entry order buy" in reason and position.status == "open"
        assert awaiting_entry_stop(position) and position.realized_pnl_usd == pytest.approx(0.4)

    def test_an_unpriced_exit_does_not_lose_the_buy(self) -> None:
        from trading.settlement import (
            EXIT_CLOSED, EXIT_CLOSING, ExitOutcome, apply_exit_outcome,
            awaiting_entry_stop, unresolved_entry_order,
        )

        position = self._position()
        apply_exit_outcome(position, ExitOutcome(
            status=EXIT_CLOSING, exit_order_id="ex", filled_shares=4.0,
            entry_open="entry order buy is still resting"))
        assert (position.live_order_status, position.exchange_order_id) == ("closing", "ex")
        assert unresolved_entry_order(position) == "buy"
        # The price arrives: the row closes its sale but stays open on the buy.
        apply_exit_outcome(position, ExitOutcome(
            status=EXIT_CLOSED, exit_price_yes=0.6, exit_order_id="ex", filled_shares=4.0))
        assert (position.status, position.exchange_order_id) == ("open", "buy")
        assert awaiting_entry_stop(position) and unresolved_entry_order(position) == ""

    def test_a_later_fill_of_the_same_count_is_sold_not_replayed(self, monkeypatch) -> None:
        position = self._position()
        self._book(monkeypatch, _ExitVenue(buy_filled=4, buy=OrderStatus.LIVE, cancel=TimeoutError("no answer")), position)
        venue = _ExitVenue(buy_filled=8)
        assert self._book(monkeypatch, venue, position) == ""
        assert [o.size for o in venue.sent] == [Decimal(4)]
        assert venue.sent[0].idempotency_key == "p:exit:4:after:1"
        # The earlier sale's price must not bound the sale of the new shares.
        assert venue.sent[0].price is None
        assert position.realized_pnl_usd == pytest.approx(0.8)

    def test_a_row_left_open_does_not_keep_the_take_profit_reason(self, monkeypatch) -> None:
        from agents.wallet_reconcile import _book_take_profit_fill

        venue = _ExitVenue(buy_filled=6)
        filled = OrderRecord(id="tp", exchange_order_id="tp", token_id="t", side="SELL", size=Decimal(4),
                             filled_size=Decimal(4), avg_fill_price=Decimal("0.9"),
                             status=OrderStatus.MATCHED, correlation_id="c")
        real = venue.get_order

        async def get_order(config, order_id):
            return filled if order_id == "tp" else await real(config, order_id)

        venue.get_order = get_order
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        position = _held(shares=4.0, stake_usd=2.0, live_order_status="partial",
                         exchange_order_id="buy", target_sell_order_id="tp")
        saved: list[tuple] = []
        closed = asyncio.run(_book_take_profit_fill(
            SimpleNamespace(save_simulated_position=lambda p: saved.append((p.exit_reason, p.exit_criteria_met))),
            CONFIG, position))
        # 4 sold, but the buy had filled 6: two shares remain, so this is no close.
        assert not closed and position.shares == 2.0
        # Not only in memory: what was saved must not carry the reason either.
        assert saved == [("", [])]

    def test_a_sold_out_row_closes_with_the_reason_of_the_sale_that_emptied_it(self, monkeypatch) -> None:
        from agents.wallet_reconcile import _finish_entry_stop

        position = self._position()
        position.exit_reason = "take_profit"
        position.exit_criteria_met = [{"type": "take_profit"}]
        self._book(monkeypatch, _ExitVenue(buy_filled=4, buy=OrderStatus.LIVE, cancel=TimeoutError("no answer")), position)
        position.exit_reason, position.exit_criteria_met = None, []
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: _ExitVenue(buy_filled=4))
        assert asyncio.run(_finish_entry_stop(SimpleNamespace(save_simulated_position=lambda p: p), CONFIG, position))
        assert (position.status, position.exit_reason) == ("closed", "take_profit")

    def test_a_take_profit_fill_does_not_close_over_a_live_buy(self, monkeypatch) -> None:
        from agents.wallet_reconcile import _book_take_profit_fill

        venue = _ExitVenue(buy_filled=4, buy=OrderStatus.LIVE, cancel=TimeoutError("no answer"))
        filled = OrderRecord(id="tp", exchange_order_id="tp", token_id="t", side="SELL", size=Decimal(4),
                             filled_size=Decimal(4), avg_fill_price=Decimal("0.9"),
                             status=OrderStatus.MATCHED, correlation_id="c")

        async def get_order(config, order_id):
            return filled if order_id == "tp" else await _ExitVenue.get_order(venue, config, order_id)

        venue.get_order = get_order
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: venue)
        saved: list[SimulatedPosition] = []
        position = _held(shares=4.0, stake_usd=2.0, live_order_status="partial",
                         exchange_order_id="buy", target_sell_order_id="tp")
        closed = asyncio.run(_book_take_profit_fill(
            SimpleNamespace(save_simulated_position=saved.append), CONFIG, position))
        assert not closed and saved and position.status == "open"
        assert (position.shares, position.exchange_order_id, position.target_sell_order_id) == (0.0, "buy", "")
        assert position.realized_pnl_usd == pytest.approx(1.6)  # 4 x (0.9 - 0.5)


def test_an_uncertain_order_lets_the_rest_run_then_is_set_aside_and_reported(monkeypatch) -> None:
    ran: list[str] = []
    marks: list[str] = []
    outcomes: list[dict] = []

    async def enter(registry, config, operation, **_kw):
        ran.append(operation["operation_id"])
        if operation["operation_id"] == "unknown":
            raise SubmissionUncertain("order is submitting")

    intent = OrderIntentV1(
        intent_id="i", user_id="u", agent_id="a", trading_mode="live", context={"run_id": "r"},
        operations=[
            {"operation_id": "unknown", "kind": "enter", "condition_id": "0x1", "side": "YES", "stake_usd": 1},
            {"operation_id": "next", "kind": "enter", "condition_id": "0x2", "side": "YES", "stake_usd": 1},
        ],
    )
    store = SimpleNamespace(
        list_pending_execution_intents=lambda **kw: [{"intent_id": "i"}],
        claim_execution_intent=lambda _: {"intent": intent.to_dict(), "attempt_count": 2, "last_error": MARKED},
        mark_execution_intent_uncertain=lambda *a, **kw: marks.append("set aside"),
    )

    async def record(intent, rejected, **kw):
        outcomes.append({"rows": rejected, **kw})

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a: SimpleNamespace(get=lambda _: CONFIG))
    monkeypatch.setattr(intent_processor, "_enter", enter)
    monkeypatch.setattr("agents.lifecycle.push_current_open_positions", lambda *a, **kw: True)
    monkeypatch.setattr("trading.execution_outcome.record_outcome", record)
    asyncio.run(intent_processor.process_pending_execution_intents())
    assert (ran, marks) == (["unknown", "next"], ["set aside"])
    assert outcomes[0]["status"] == "partially_rejected"
    assert "check the order on the exchange" in outcomes[0]["rows"][0]["error"]


def test_later_fills_cost_what_they_cost_not_the_average_of_the_whole_buy() -> None:
    from trading.settlement import fold_entry_fills

    def buy(filled: int) -> OrderRecord:
        return OrderRecord(id="b", exchange_order_id="buy", token_id="t", side="BUY", size=Decimal(10),
                           filled_size=Decimal(filled), avg_fill_price=Decimal("0.5"),
                           status=OrderStatus.CANCELLED, correlation_id="c")

    # 4 at 0.40 booked; the buy ends at 8, averaging 0.50: the last 4 cost 2.40.
    position = _held(shares=4.0, stake_usd=1.6, entry_price=0.4)
    assert fold_entry_fills(position, buy(8)) == ""
    assert (position.shares, position.stake_usd, position.entry_price) == (8.0, pytest.approx(4.0), pytest.approx(0.5))
    # Two of the first four were sold already (cost 0.80): still 2.40 for the last 4.
    sold = _held(shares=2.0, stake_usd=0.8, entry_price=0.4,
                 lifecycle_events=[{"type": "partial_exit", "shares": 2.0, "cost_usd": 0.8}])
    assert fold_entry_fills(sold, buy(8)) == ""
    assert (sold.shares, sold.stake_usd) == (6.0, pytest.approx(3.2))


@pytest.mark.parametrize("filled, closed", [("12.34", True), ("12.33", False)], ids=["dust-left", "step-left"])
def test_a_remainder_under_the_size_step_does_not_hold_a_position_open(filled, closed) -> None:
    from trading.settlement import EXIT_CLOSED, ExitOutcome, apply_exit_outcome

    position = _held(shares=12.345678, stake_usd=6.0)
    reason, _ = apply_exit_outcome(position, ExitOutcome(
        status=EXIT_CLOSED, exit_price_yes=0.9, exit_order_id="s", filled_shares=float(filled)))
    assert (position.status == "closed", reason == "") == (closed, closed)


def test_target_rows_of_another_position_are_not_returned(monkeypatch) -> None:
    # ``_`` is a one-character wildcard in LIKE: p_1 also matches pA1.
    from fleet.route_store import SupabaseRouteStore

    store = SupabaseRouteStore("https://x.supabase.co", "service-key")
    rows = [{"idempotency_key": "p_1:target:a"}, {"idempotency_key": "pA1:target:a"}]

    class _Http:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, headers=None, params=None):
            return SimpleNamespace(status_code=200, json=lambda: rows)

    monkeypatch.setattr(store, "_http", lambda timeout: _Http())
    got = store.list_target_submissions("p_1", user_id="u", agent_id="a")
    assert [r["idempotency_key"] for r in got] == ["p_1:target:a"]


def test_only_an_explicitly_cleared_take_profit_id_is_written_empty() -> None:
    # An upsert leaves an omitted column unchanged. A snapshot read before
    # another path placed a sell must not erase it; a caller that cancelled the
    # sell must be able to.
    from agents.store import _sim_position_row

    stale = _held(target_sell_order_id="")
    assert "target_sell_order_id" not in _sim_position_row(stale)
    cleared = _held(target_sell_order_id="old")
    cleared.clear_target_sell()
    assert _sim_position_row(cleared)["target_sell_order_id"] == ""
    assert "_target_cleared" not in cleared.to_dict()


def test_a_cancelled_sell_is_written_cleared_and_a_closed_row_too(monkeypatch) -> None:
    from agents.store import _sim_position_row
    from trading.settlement import EXIT_CLOSED, ExitOutcome, apply_exit_outcome

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: None)
    position = _held(target_sell_order_id="x1")
    assert asyncio.run(cancel_resting_sell(_Venue(), CONFIG, position)) == ""
    assert _sim_position_row(position)["target_sell_order_id"] == ""
    closing = _held(target_sell_order_id="x1")
    apply_exit_outcome(closing, ExitOutcome(status=EXIT_CLOSED, exit_price_yes=0.9, filled_shares=8.0))
    assert _sim_position_row(closing)["target_sell_order_id"] == ""


def test_a_sold_out_row_that_cannot_be_read_does_not_stop_the_others(monkeypatch) -> None:
    from agents import wallet_reconcile

    seen: list[str] = []

    async def boom(registry, config, position):
        raise RuntimeError("journal unavailable")

    async def check(registry, config, position):
        seen.append(position.position_id)
        return False

    async def nothing(*a, **kw):
        return None

    drained = _held(shares=0, lifecycle_events=[{"type": "partial_exit", "entry_order_open": "buy"}])
    other = _held()
    other.position_id = "q"
    monkeypatch.setattr("trading.settlement.book_live_exit", boom)
    monkeypatch.setattr(wallet_reconcile, "_book_take_profit_fill", check)
    monkeypatch.setattr(wallet_reconcile, "_confirm_wallet_fills", nothing)
    monkeypatch.setattr(wallet_reconcile, "_restore_take_profits", nothing)
    registry = SimpleNamespace(list_simulated_positions=lambda **kw: [drained, other])
    out = asyncio.run(wallet_reconcile.reconcile_live_agent(registry, CONFIG))
    assert seen == ["q"] and out["closed"] == 0


def test_a_later_ordinary_failure_does_not_bury_an_uncertain_order(monkeypatch) -> None:
    marks: list[str] = []
    outcomes: list[list[dict]] = []
    intent = OrderIntentV1(
        intent_id="i", user_id="u", agent_id="a", trading_mode="live", context={"run_id": "r"},
        operations=[
            {"operation_id": "unknown", "kind": "enter", "condition_id": "0x1", "side": "YES", "stake_usd": 1},
            {"operation_id": "adj", "kind": "adjust", "position_id": "p"},
        ],
    )
    store = SimpleNamespace(
        list_pending_execution_intents=lambda **kw: [{"intent_id": "i"}],
        claim_execution_intent=lambda _: {"intent": intent.to_dict(), "attempt_count": 2, "last_error": MARKED},
        mark_execution_intent_uncertain=lambda *a, **kw: marks.append("set aside"),
        mark_execution_intent_attempt=lambda *a, **kw: marks.append("retry"),
    )

    async def enter(*a, **kw):
        raise SubmissionUncertain("order is submitting")

    async def adjust(*a, **kw):
        raise RuntimeError("venue unavailable")

    async def record(intent, rejected, **kw):
        outcomes.append(rejected)

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a: SimpleNamespace(get=lambda _: CONFIG))
    monkeypatch.setattr(intent_processor, "_enter", enter)
    monkeypatch.setattr(intent_processor, "_adjust", adjust)
    monkeypatch.setattr("agents.lifecycle.push_current_open_positions", lambda *a, **kw: True)
    monkeypatch.setattr("trading.execution_outcome.record_outcome", record)
    asyncio.run(intent_processor.process_pending_execution_intents())
    assert marks == ["set aside"]
    assert [r["kind"] for r in outcomes[0]] == ["adjust", "uncertain"]
    assert outcomes[0][0]["error"].startswith("not completed")


def test_a_later_account_refusal_does_not_bury_an_uncertain_order(monkeypatch) -> None:
    marks: list[str] = []
    outcomes: list[list[dict]] = []
    intent = OrderIntentV1(
        intent_id="i", user_id="u", agent_id="a", trading_mode="live", context={"run_id": "r"},
        operations=[
            {"operation_id": key, "kind": "enter", "condition_id": "0x1", "side": "YES", "stake_usd": 1}
            for key in ("unknown", "blocked", "after")
        ],
    )
    store = SimpleNamespace(
        list_pending_execution_intents=lambda **kw: [{"intent_id": "i"}],
        claim_execution_intent=lambda _: {"intent": intent.to_dict(), "attempt_count": 2, "last_error": MARKED},
        mark_execution_intent_uncertain=lambda *a, **kw: marks.append("set aside"),
        mark_execution_intent_rejected=lambda *a, **kw: marks.append("rejected"),
    )
    ran: list[str] = []

    async def enter(registry, config, operation, **_kw):
        ran.append(operation["operation_id"])
        if operation["operation_id"] == "unknown":
            raise SubmissionUncertain("order is submitting")
        raise KillSwitchActiveError()

    async def record(intent, rejected, **kw):
        outcomes.append(rejected)

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a: SimpleNamespace(get=lambda _: CONFIG))
    monkeypatch.setattr(intent_processor, "_enter", enter)
    monkeypatch.setattr("agents.lifecycle.push_current_open_positions", lambda *a, **kw: True)
    monkeypatch.setattr("trading.execution_outcome.record_outcome", record)
    asyncio.run(intent_processor.process_pending_execution_intents())
    assert (ran, marks) == (["unknown", "blocked"], ["set aside"])
    assert [row["kind"] for row in outcomes[0]] == ["enter", "uncertain"]


def test_the_report_window_starts_at_the_first_uncertain_attempt() -> None:
    import time

    marked = intent_processor.uncertain_error(1_000_000.0, "order is submitting")
    assert intent_processor.uncertain_since(marked) == pytest.approx(1_000_000.0)
    # Not a run: the failure before it was something else.
    assert intent_processor.uncertain_since("connection reset") is None
    assert intent_processor.uncertain_since("") is None
    # A mark written before the time was kept starts the run now.
    assert intent_processor.uncertain_since(MARKED) == pytest.approx(time.time(), abs=5)


def test_a_refused_order_is_stated_outright_by_the_order_route() -> None:
    from api.routers.internal_trading import _order_response

    refused = _order_response(_record(OrderStatus.FAILED))
    assert refused["ok"] is True and refused["refused"] is True and "no fill" in refused["reason"]
    assert "refused" not in _order_response(_record(OrderStatus.LIVE))


@pytest.mark.parametrize(
    "age, expected",
    [(timedelta(minutes=10), "retry"), (timedelta(hours=2), "retry"), (timedelta(days=2), "set aside")],
    ids=["ledger-down-minutes", "ledger-down-hours", "window-spent"],
)
def test_an_unstored_report_keeps_the_intent_retrying_for_a_window(monkeypatch, age, expected) -> None:
    # Set aside unreported, the owner would never hear of the order. Counted in
    # passes, a short outage would use the retries up; it is counted in time.
    previous = 2
    began = datetime.now(timezone.utc) - age  # the first uncertain attempt
    marks: list[str] = []
    intent = OrderIntentV1(
        intent_id="i", user_id="u", agent_id="a", trading_mode="live", context={"run_id": "r"},
        operations=[{"operation_id": "o", "kind": "enter", "condition_id": "0x1", "side": "YES", "stake_usd": 1}],
    )
    store = SimpleNamespace(
        list_pending_execution_intents=lambda **kw: [{"intent_id": "i"}],
        claim_execution_intent=lambda _: {
            "intent": intent.to_dict(), "attempt_count": previous, "last_error": _began(began),
            # Queued long ago: that must not spend the window.
            "created_at": (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),
        },
        mark_execution_intent_uncertain=lambda *a, **kw: marks.append("set aside"),
        mark_execution_intent_attempt=lambda *a, **kw: marks.append("retry"),
    )

    async def enter(*a, **kw):
        raise SubmissionUncertain("order is submitting")

    async def ledger_down(*a, **kw):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a: SimpleNamespace(get=lambda _: CONFIG))
    monkeypatch.setattr(intent_processor, "_enter", enter)
    monkeypatch.setattr("agents.lifecycle.push_current_open_positions", lambda *a, **kw: True)
    monkeypatch.setattr("trading.execution_outcome.record_outcome", ledger_down)
    asyncio.run(intent_processor.process_pending_execution_intents())
    assert marks == [expected]


def test_an_unreported_entry_commit_is_retried_until_its_window_is_spent(monkeypatch) -> None:
    from api.routers import internal_trading

    def run(age: timedelta) -> bool:
        saved: list[dict] = []
        row = {
            "user_id": "u", "agent_id": "a", "lease_token": "l", "uncertain_attempt_count": 5,
            "last_error": _began(datetime.now(timezone.utc) - age),
            "order_request": {"token_id": "t", "side": "BUY", "size": "10", "idempotency_key": "k"},
            "entry": {"position": {}},
        }
        store = SimpleNamespace(
            list_pending_order_commits=lambda **kw: [{"idempotency_key": "k"}],
            claim_order_commit=lambda key: row,
            mark_order_commit_uncertain=lambda key, **kw: saved.append(kw),
        )

        async def execute(*a, **kw):
            raise SubmissionUncertain("venue outcome unknown")

        async def report(*a, **kw):
            return False

        monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
        monkeypatch.setattr("agents.store.AgentRegistry", lambda *a, **kw: SimpleNamespace(get=lambda _: object()))
        monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: SimpleNamespace(execute_order=execute))
        monkeypatch.setattr(internal_trading, "_report_uncertain_commit", report)
        asyncio.run(internal_trading._process_pending_order_commits())
        return saved[0]["set_aside"]

    assert run(timedelta(hours=3)) is False
    assert run(timedelta(days=2)) is True


def test_an_uncertain_order_whose_state_cannot_be_stored_is_still_reported_once(monkeypatch) -> None:
    from api.routers import internal_trading

    reports: list[str] = []
    row = {
        "user_id": "u", "agent_id": "a", "lease_token": "l",
        "order_request": {"token_id": "t", "side": "BUY", "size": "10", "idempotency_key": "k"},
        "entry": {"position": {}},
    }

    def refuse(key, **kw):
        raise RuntimeError("column uncertain_attempt_count does not exist")

    store = SimpleNamespace(
        list_pending_order_commits=lambda **kw: [{"idempotency_key": "k"}],
        claim_order_commit=lambda key: row,
        mark_order_commit_uncertain=refuse,
    )

    async def execute(*a, **kw):
        raise SubmissionUncertain("venue outcome unknown")

    async def report(*a, **kw):
        reports.append("told")
        return True

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a, **kw: SimpleNamespace(get=lambda _: object()))
    monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: SimpleNamespace(execute_order=execute))
    monkeypatch.setattr(internal_trading, "_report_uncertain_commit", report)
    monkeypatch.setattr(internal_trading, "_quarantine_reported", set())
    for _ in range(3):
        asyncio.run(internal_trading._process_pending_order_commits())
    assert reports == ["told"]


def test_a_transient_failure_storing_the_count_does_not_raise_an_early_alarm(monkeypatch) -> None:
    from api.routers import internal_trading

    reports: list[str] = []
    row = {
        "user_id": "u", "agent_id": "a", "lease_token": "l",
        "order_request": {"token_id": "t", "side": "BUY", "size": "10", "idempotency_key": "k"},
        "entry": {"position": {}},
    }

    def refuse(key, **kw):
        raise RuntimeError("lease expired")

    store = SimpleNamespace(
        list_pending_order_commits=lambda **kw: [{"idempotency_key": "k"}],
        claim_order_commit=lambda key: row,
        mark_order_commit_uncertain=refuse,
    )

    async def execute(*a, **kw):
        raise SubmissionUncertain("venue outcome unknown")

    async def report(*a, **kw):
        reports.append("told")
        return True

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a, **kw: SimpleNamespace(get=lambda _: object()))
    monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: SimpleNamespace(execute_order=execute))
    monkeypatch.setattr(internal_trading, "_report_uncertain_commit", report)
    monkeypatch.setattr(internal_trading, "_quarantine_reported", set())
    asyncio.run(internal_trading._process_pending_order_commits())
    assert reports == []


@pytest.mark.parametrize(
    "last_error, expected",
    [("connection reset", "retry"), ("", "retry"), (MARKED, "set aside")],
    ids=["after-ordinary-failures", "first-failure", "after-uncertain-attempts"],
)
def test_earlier_ordinary_failures_do_not_use_up_the_uncertain_retries(monkeypatch, last_error, expected) -> None:
    # attempt_count also counts network errors; only uncertain attempts in a
    # row spend the budget of retries before the owner is told.
    marks: list[tuple[str, dict]] = []
    intent = OrderIntentV1(
        intent_id="i", user_id="u", agent_id="a", trading_mode="live", context={"run_id": "r"},
        operations=[{"operation_id": "o", "kind": "enter", "condition_id": "0x1", "side": "YES", "stake_usd": 1}],
    )
    store = SimpleNamespace(
        list_pending_execution_intents=lambda **kw: [{"intent_id": "i"}],
        claim_execution_intent=lambda _: {"intent": intent.to_dict(), "attempt_count": 2, "last_error": last_error},
        mark_execution_intent_uncertain=lambda *a, **kw: marks.append(("set aside", kw)),
        mark_execution_intent_attempt=lambda *a, **kw: marks.append(("retry", kw)),
    )

    async def enter(*a, **kw):
        raise SubmissionUncertain("order is submitting")

    async def stored(*a, **kw):
        return {}

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a: SimpleNamespace(get=lambda _: CONFIG))
    monkeypatch.setattr(intent_processor, "_enter", enter)
    monkeypatch.setattr("agents.lifecycle.push_current_open_positions", lambda *a, **kw: True)
    monkeypatch.setattr("trading.execution_outcome.record_outcome", stored)
    asyncio.run(intent_processor.process_pending_execution_intents())
    assert [kind for kind, _ in marks] == [expected]
    if expected == "retry":
        assert marks[0][1]["attempt_count"] == (3 if last_error and last_error.startswith("[") else 1)
        assert marks[0][1]["error"].startswith(intent_processor.UNCERTAIN_MARK)


@pytest.mark.parametrize("reported, set_aside", [(True, True), (False, False)])
def test_an_uncertain_entry_commit_is_set_aside_only_once_reported(monkeypatch, reported, set_aside) -> None:
    from api.routers import internal_trading

    saved: list[dict] = []
    row = {
        "user_id": "u", "agent_id": "a", "lease_token": "l", "uncertain_attempt_count": 2,
        "order_request": {"token_id": "t", "side": "BUY", "size": "10", "idempotency_key": "k"},
        "entry": {"position": {}},
    }
    store = SimpleNamespace(
        list_pending_order_commits=lambda **kw: [{"idempotency_key": "k"}],
        claim_order_commit=lambda key: row,
        mark_order_commit_uncertain=lambda key, **kw: saved.append(kw),
    )

    async def execute(*a, **kw):
        raise SubmissionUncertain("venue outcome unknown")

    async def report(*a, **kw):
        return reported

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a, **kw: SimpleNamespace(get=lambda _: object()))
    monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: SimpleNamespace(execute_order=execute))
    monkeypatch.setattr(internal_trading, "_report_uncertain_commit", report)
    asyncio.run(internal_trading._process_pending_order_commits())
    assert (saved[0]["attempt_count"], saved[0]["set_aside"]) == (3, set_aside)
