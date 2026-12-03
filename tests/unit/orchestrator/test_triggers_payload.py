"""Scope items the NewsLiquid create payload carries, per (type, mode) — plus
the trigger-event inbox that bills receipts in the control plane.

The vendor evaluates the trigger; nothing here matches news. What is pinned is
that an exclusion and an inclusion coexist rather than cancelling each other,
and that an active trigger's receipt bills its owner with or without an agent.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from triggers.event_inbox import (
    TriggerEventInbox,
    TriggerEventInboxRunner,
    format_received_at,
    handle_trigger_receipt,
    receipt_row,
    trigger_inbox_enabled,
)
from clients.newsliquid import (
    NewsLiquidTriggerError,
    build_trigger_payload,
)


def _coin_items(payload: dict) -> dict[str, list[str]]:
    """Coin scope values keyed by mode. Order of items is not an interface."""
    return {
        item["mode"]: item["values"]
        for item in payload["scope"]["items"]
        if item["type"] == "coin"
    }


def test_excluded_coins_survive_the_include_item() -> None:
    payload = build_trigger_payload(
        {
            "name": "news t",
            "sourceType": "news",
            "coins": ["BTC", "ETH"],
            "excluded_coins": ["sol"],
            "news_score": 70,
        }
    )
    assert _coin_items(payload) == {"include": ["BTC", "ETH"], "exclude": ["SOL"]}


def test_a_symbol_in_both_lists_appears_only_as_included() -> None:
    payload = build_trigger_payload(
        {
            "name": "market t",
            "sourceType": "market",
            "symbols": ["BTC"],
            "excluded_symbols": ["btc"],
        }
    )
    assert _coin_items(payload) == {"include": ["BTC"]}


def test_a_caller_scope_item_suppresses_only_its_own_mode() -> None:
    payload = build_trigger_payload(
        {
            "name": "news t",
            "sourceType": "news",
            "coins": ["BTC"],
            "scope": {"items": [{"type": "coin", "mode": "exclude", "values": ["SOL"]}]},
            "news_score": 70,
        }
    )
    assert _coin_items(payload) == {"include": ["BTC"], "exclude": ["SOL"]}


def test_a_twitter_scope_of_only_excluded_accounts_raises() -> None:
    with pytest.raises(NewsLiquidTriggerError) as excinfo:
        build_trigger_payload(
            {
                "name": "tw t",
                "sourceType": "twitter",
                "event_types": ["NEW_TWEET"],
                "scope": {
                    "items": [
                        {"type": "tw_account", "mode": "exclude", "values": ["elonmusk"]}
                    ]
                },
            }
        )
    assert excinfo.value.status_code == 400


# --- trigger-event inbox ---------------------------------------------------


def _frame(provider_id: int = 42, method: str = "strategy.triggered") -> dict:
    return {
        "method": method,
        "params": {
            "id": "nl-1",
            "strategy": {"id": provider_id},
            "text": "headline one",
            "url": "https://example.com/a",
        },
    }


def _link(*, is_active: bool = True, telegram_notify: bool = True) -> SimpleNamespace:
    """A user trigger with no agent attached — ownership is the link alone."""
    return SimpleNamespace(
        user_id="trigger-owner",
        trigger_id="t1",
        name="Inflation alert",
        is_active=is_active,
        telegram_notify=telegram_notify,
    )


def test_receipt_stamp_keeps_millisecond_grain() -> None:
    stamp = format_received_at(datetime(2026, 9, 26, 14, 47, 40, 123000, tzinfo=timezone.utc))
    assert stamp == "2026-09-26T14:47:40.123Z"


def test_receipt_row_bills_the_provider_keyed_event_id_to_the_trigger_owner() -> None:
    row = receipt_row(
        _frame()["params"],
        trigger_id="t1",
        user_id="u1",
        received_at="2026-09-17T00:00:00Z",
    )
    assert row["event_id"] == "nl-42-6f9339f203459e84f1468b94"
    assert (row["trigger_id"], row["user_id"]) == ("t1", "u1")
    assert row["headline"] == "headline one"
    assert row["source_url"] == "https://example.com/a"
    assert row["payload"]["strategy"]["id"] == 42


def test_inbox_bills_a_repeated_frame_once_within_the_memo() -> None:
    written: list[dict] = []
    inbox = TriggerEventInbox(writer=written.append)
    row = receipt_row(_frame()["params"], trigger_id="t1", user_id="u1", received_at="t")

    first = inbox.bill(row, now_s=1000.0)
    repeat = inbox.bill(row, now_s=1000.0 + 30.0)
    later = inbox.bill(row, now_s=1000.0 + 200.0)

    assert (first, repeat, later) == (True, False, True)
    assert len(written) == 2


@pytest.mark.asyncio
async def test_a_non_trigger_frame_is_neither_billed_nor_alerted() -> None:
    billed: list[dict] = []
    scheduled: list[dict] = []

    handled = await handle_trigger_receipt(
        _frame(method="other"),
        received_at="2026-09-26T12:00:00Z",
        find_link=lambda provider_strategy_id: _link(),
        bill=billed.append,
        notification_scheduler=lambda **kwargs: scheduled.append(kwargs),
    )

    assert handled is False
    assert billed == []
    assert scheduled == []


def test_trigger_inbox_stays_off_in_empty_and_test_envs(monkeypatch) -> None:
    monkeypatch.delenv("TRIGGER_EVENTS_WSS_ENABLED", raising=False)
    monkeypatch.setenv("CONDUENCE_ENV", "")
    assert trigger_inbox_enabled() is False
    monkeypatch.setenv("CONDUENCE_ENV", "test")
    assert trigger_inbox_enabled() is False
    monkeypatch.setenv("TRIGGER_EVENTS_WSS_ENABLED", "0")
    monkeypatch.setenv("CONDUENCE_ENV", "production")
    assert trigger_inbox_enabled() is False


def test_trigger_inbox_defaults_on_for_a_named_environment(monkeypatch) -> None:
    monkeypatch.delenv("TRIGGER_EVENTS_WSS_ENABLED", raising=False)
    monkeypatch.setenv("CONDUENCE_ENV", "staging")
    assert trigger_inbox_enabled() is True
    monkeypatch.setenv("CONDUENCE_ENV", "production")
    assert trigger_inbox_enabled() is True
    monkeypatch.setenv("TRIGGER_EVENTS_WSS_ENABLED", "1")
    monkeypatch.setenv("CONDUENCE_ENV", "")
    assert trigger_inbox_enabled() is True


@pytest.mark.asyncio
async def test_control_plane_wss_queues_telegram_for_an_unrouted_trigger_owner(
    monkeypatch,
) -> None:
    """An active trigger's owner receives its direct WSS event without an agent route."""
    scheduled: list[dict] = []

    def _schedule(**kwargs) -> None:
        scheduled.append(kwargs)

    import triggers.event_inbox as event_inbox

    monkeypatch.setattr(event_inbox, "utc_now_iso", lambda: "2026-09-26T12:00:00Z")
    runner = TriggerEventInboxRunner(
        inbox=TriggerEventInbox(),
        find_link=lambda provider_strategy_id: _link(),
        notification_scheduler=_schedule,
    )

    await runner._on_message(_frame())
    await asyncio.gather(*tuple(runner._receipt_tasks))
    await runner.stop()

    assert len(scheduled) == 1
    assert scheduled[0]["user_id"] == "trigger-owner"
    assert scheduled[0]["trigger_id"] == "t1"
    assert scheduled[0]["trigger_name"] == "Inflation alert"
    assert scheduled[0]["provider_strategy_id"] == 42
    assert scheduled[0]["event_id"] == "nl-42-6f9339f203459e84f1468b94"
    assert scheduled[0]["params"]["text"] == "headline one"
    assert scheduled[0]["received_at"] == "2026-09-26T12:00:00Z"


@pytest.mark.asyncio
async def test_a_trigger_with_no_agent_route_is_never_left_unbilled(monkeypatch) -> None:
    """The receipt bills the trigger owner from the durable link alone.

    Billing used to be gated on trigger_sandbox_routes, so a trigger with no
    agent delivered its Telegram alert and charged nothing.
    """
    billed: list[dict] = []

    import triggers.event_inbox as event_inbox

    monkeypatch.setattr(event_inbox, "utc_now_iso", lambda: "2026-09-26T12:00:00Z")
    runner = TriggerEventInboxRunner(
        inbox=TriggerEventInbox(writer=billed.append),
        find_link=lambda provider_strategy_id: _link(),
        notification_scheduler=lambda **kwargs: None,
    )

    await runner._on_message(_frame())
    await asyncio.gather(*tuple(runner._receipt_tasks))
    await runner.stop()

    assert len(billed) == 1
    assert billed[0]["user_id"] == "trigger-owner"
    assert billed[0]["trigger_id"] == "t1"
    assert billed[0]["event_id"] == "nl-42-6f9339f203459e84f1468b94"


@pytest.mark.asyncio
async def test_control_plane_wss_neither_bills_nor_queues_an_inactive_trigger() -> None:
    """A paused or deleted trigger cannot emit a Telegram receipt alert or a charge."""
    billed: list[dict] = []
    scheduled: list[dict] = []

    handled = await handle_trigger_receipt(
        _frame(),
        received_at="2026-09-26T12:00:00Z",
        find_link=lambda provider_strategy_id: _link(is_active=False),
        bill=billed.append,
        notification_scheduler=lambda **kwargs: scheduled.append(kwargs),
    )

    assert handled is False
    assert billed == []
    assert scheduled == []


@pytest.mark.asyncio
async def test_telegram_notify_off_records_the_firing_without_asking_to_deliver() -> None:
    """An active strategy with Telegram notifications off is not sent."""
    scheduled: list[dict] = []
    billed: list[dict] = []

    handled = await handle_trigger_receipt(
        _frame(),
        received_at="2026-09-27T15:15:00.000Z",
        find_link=lambda provider_strategy_id: _link(telegram_notify=False),
        bill=billed.append,
        notification_scheduler=lambda **kwargs: scheduled.append(kwargs),
    )

    assert handled is True
    assert len(billed) == 1
    assert scheduled[0]["deliver"] is False
    assert scheduled[0]["trigger_id"] == "t1"


def test_insert_trigger_event_bills_once_via_rpc_only(monkeypatch) -> None:
    from fleet.route_store import SupabaseRouteStore

    rpc_calls: list[tuple[str, dict]] = []
    store = object.__new__(SupabaseRouteStore)

    def _rpc(name, body):
        rpc_calls.append((name, body))
        return "evt-uuid"

    store._rpc = _rpc

    def _http(*_args, **_kwargs):
        raise AssertionError("REST insert must not run")

    store._http = _http
    pauses: list[str] = []
    monkeypatch.setattr(
        "billing.meter.pause_after_durable_debit", lambda uid: pauses.append(uid)
    )
    store.insert_trigger_event(
        {
            "event_id": "src-1",
            "trigger_id": "t1",
            "user_id": "u1",
            "headline": "hi",
            "payload": {"text": "hi"},
            "triggered_at": "2026-01-01T00:00:00Z",
        }
    )
    assert len(rpc_calls) == 1
    assert rpc_calls[0][0] == "record_billable_trigger_event"
    body = rpc_calls[0][1]
    assert body["p_source_event_id"] == "src-1"
    assert body["p_payload"] == {"text": "hi"}
    assert body["p_triggered_at"] == "2026-01-01T00:00:00Z"
    assert pauses == ["u1"]
