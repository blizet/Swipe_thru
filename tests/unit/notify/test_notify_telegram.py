"""``app/notify/`` — Telegram formatting (Tier 1), dispatch + update planning (Tier 3).

The formatting half pins the message contract: an owner must be able to read
agent, side, entry, stake and PnL off one alert without opening the app, and
nothing user-authored (titles, theses) may break Telegram's HTML subset.

The Tier-3 half drives the two real control flows with a scripted fake at
every I/O boundary — ``httpx.MockTransport`` for Telegram, in-memory stores
for the activity log and links:

* dispatch: insert-first de-dupe (a lost insert race never sends), unlinked
  owners are logged not messaged, Telegram refusals mark ``failed`` and never
  raise, and a busy wake collapses into one digest;
* planning: a Telegram update maps to exactly the replies the bot should
  send, an unlinked chat gets instructions and never a data read, and a
  button press edits its own message instead of spamming a new one.

The waitlist tests at the bottom cover ``notify.waitlist``: the address check
(Tier 1) and the two Resend sends behind ``httpx.MockTransport`` (Tier 3).
The onboarding welcome (``notify.welcome``) rides the same Resend fake.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

import pytest

from notify import formatting
from notify.client import TelegramClient
from notifications.telegram_delivery import (
    apply_english_trigger_copy,
    build_close_notification,
    build_payload_notifications,
    build_proposal_notifications,
    build_trigger_notification,
    english_formatting_available,
    prepare_notification_rows,
    record_and_notify,
    rewrite_outbox_rows,
)
from notify.updates import _detail_reply, _positions_reply, _trades_reply, plan_replies
from notify.waitlist import build_notification_email, send_waitlist_emails, validate_email
from notify.agent_access import review_token, verify_review_token, send_access_request_emails
from notify import welcome

FROZEN_NOW = datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fakes — every I/O boundary the Tier-3 half crosses.
# ---------------------------------------------------------------------------

class FakeActivityStore:
    def __init__(self, *, insert_result: bool = True) -> None:
        self.rows: list[dict[str, Any]] = []
        self.marks: list[tuple[str, str]] = []
        self._insert_result = insert_result

    def insert(self, row: dict[str, Any]) -> bool:
        self.rows.append(row)
        return self._insert_result

    def mark_notified(self, activity_id: str, *, status: str) -> None:
        self.marks.append((activity_id, status))

    def list_recent(
        self, user_id: str, *, limit: int = 15, before: str = ""
    ) -> list[dict[str, Any]]:
        return [r for r in self.rows if r.get("user_id") == user_id][:limit]


class FakeLinkStore:
    def __init__(
        self,
        *,
        chat_for_user: int | None = None,
        user_for_chat: str | None = None,
        redeem_user: str | None = None,
    ) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.linked: list[tuple[int, str]] = []
        self._chat_for_user = chat_for_user
        self._user_for_chat = user_for_chat
        self._redeem_user = redeem_user

    def create_code(self, user_id: str, code: str, *, expires_at: str) -> None:
        self.calls.append(("create_code", code))

    def redeem_code(self, code: str, chat_id: int, *, now_iso: str) -> str | None:
        self.calls.append(("redeem_code", code))
        return self._redeem_user

    def link(self, chat_id: int, user_id: str) -> None:
        self.linked.append((chat_id, user_id))

    def unlink_user(self, user_id: str) -> bool:
        self.calls.append(("unlink_user", user_id))
        return True

    def unlink_chat(self, chat_id: int) -> bool:
        self.calls.append(("unlink_chat", chat_id))
        return True

    def user_for_chat(self, chat_id: int) -> str | None:
        self.calls.append(("user_for_chat", chat_id))
        return self._user_for_chat

    def chat_for_user(self, user_id: str) -> int | None:
        self.calls.append(("chat_for_user", user_id))
        return self._chat_for_user

    def link_info(self, user_id: str) -> dict[str, Any] | None:
        return None


class FakeReader:
    def __init__(
        self,
        *,
        agents: list[dict[str, Any]] | None = None,
        positions: list[dict[str, Any]] | None = None,
        activity: list[dict[str, Any]] | None = None,
        summaries: list[dict[str, Any]] | None = None,
        triggers: list[dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.trigger_filters: list[str] = []
        self._agents = agents or []
        self._positions = positions or []
        self._activity = activity or []
        self._summaries = summaries or []
        self._triggers = triggers or []

    def list_agents(self, user_id: str) -> list[dict[str, Any]]:
        self.calls.append("list_agents")
        return self._agents

    def list_triggers(self, user_id: str) -> list[dict[str, Any]]:
        self.calls.append("list_triggers")
        return self._triggers

    def open_positions(self, user_id: str, *, agent_id: str = "") -> list[dict[str, Any]]:
        self.calls.append("open_positions")
        if not agent_id:
            return self._positions
        return [p for p in self._positions if p.get("agent_id") == agent_id]

    def realized_summaries(self, user_id: str) -> list[dict[str, Any]]:
        self.calls.append("realized_summaries")
        return self._summaries

    def recent_activity(
        self,
        user_id: str,
        *,
        limit: int = 10,
        before: str = "",
        event_types: tuple[str, ...] = (),
        trigger_id: str = "",
    ) -> list[dict[str, Any]]:
        self.calls.append("recent_activity")
        self.trigger_filters.append(trigger_id)
        # Same semantics as JsonFileActivityStore: newest first as scripted,
        # event-type, trigger and exclusive-cursor filtering before the limit.
        rows = self._activity
        if event_types:
            rows = [r for r in rows if str(r.get("event_type") or "") in event_types]
        if trigger_id:
            rows = [r for r in rows if str(r.get("trigger_id") or "") == trigger_id]
        if before:
            rows = [r for r in rows if str(r.get("created_at") or "") < before]
        return rows[:limit]


class TelegramCapture:
    """Records every Bot API call; ``httpx.MockTransport`` keeps sockets shut."""

    def __init__(self, *, envelope: dict[str, Any] | None = None, exc: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._envelope = envelope if envelope is not None else {"ok": True, "result": {"message_id": 1}}
        self._exc = exc

    def transport(self):
        # Imported here, not at module scope: tests/contract/test_repo_conventions.py
        # fails on a module-scope network-client import, by design.
        import httpx

        return httpx.MockTransport(self._handle)

    def _handle(self, request):
        import httpx

        if self._exc is not None:
            raise self._exc
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((method, json.loads(request.content)))
        return httpx.Response(200, json=self._envelope)


def _client(capture: TelegramCapture) -> TelegramClient:
    return TelegramClient("test-token", transport=capture.transport())


# ---------------------------------------------------------------------------
# Fixtures shaped exactly like the producers emit them.
# ---------------------------------------------------------------------------

def _activity_row(activity_id: str, event_type: str = "opened", **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "activity_id": activity_id,
        "user_id": "u1",
        "agent_id": "a1",
        "agent_name": "Trader",
        "position_id": "sim-1",
        "condition_id": "0x1",
        "title": "Will it rain on Tuesday?",
        "market_url": "https://polymarket.com/event/rain",
        "trading_mode": "live",
        "event_type": event_type,
        "side": "yes",
        "price": 0.43,
        "stake_usd": 250.0,
        "pnl_usd": None,
        "pnl_pct": None,
        "detail": {},
        "run_id": "run-1",
        "trigger_id": "t1",
        "source": "wake",
        "created_at": "2026-09-13T12:00:00Z",
        "notify_status": "pending",
    }
    row.update(over)
    return row


def _proposal_row(
    activity_id: str, event_type: str = "suggested_buy", **over: Any
) -> dict[str, Any]:
    detail = {
        "confidence": 0.72,
        "reasoning_summary": "Weather models support the position.",
    }
    detail.update(over.pop("detail", {}))
    return _activity_row(activity_id, event_type=event_type, detail=detail, **over)


def _trigger_firing_row(
    activity_id: str,
    *,
    trigger_id: str,
    trigger_name: str,
    headline: str,
    source_url: str = "",
    created_at: str = "2026-09-13T12:00:00Z",
) -> dict[str, Any]:
    """One trigger firing, shaped like build_trigger_notification's row."""
    return {
        "activity_id": activity_id,
        "user_id": "u1",
        "agent_id": "",
        "agent_name": "",
        "position_id": "",
        "condition_id": "",
        "title": trigger_name,
        "market_url": None,
        "trading_mode": "",
        "event_type": "triggered",
        "side": "",
        "price": None,
        "stake_usd": None,
        "pnl_usd": None,
        "pnl_pct": None,
        "detail": {"headline": headline, "source_url": source_url},
        "run_id": "",
        "trigger_id": trigger_id,
        "source": "trigger",
        "created_at": created_at,
        "notify_status": "sent",
    }


OPEN_PATCH: dict[str, Any] = {
    "_kind": "open",
    "position_id": "sim-1",
    "condition_id": "0x1",
    "status": "open",
    "user_id": "u1",
    "agent_id": "a1",
    "trigger_id": "t1",
    "title": "Will it rain on Tuesday?",
    "market_url": "https://polymarket.com/event/rain",
    "side": "yes",
    "entry_price": 0.43,
    "stake_usd": 250.0,
    "exit_plan": [
        {"type": "take_profit", "threshold": 0.78},
        {"type": "stop_loss", "threshold": 0.30},
    ],
    "target_sell_order_id": "ord-9",
    "live_order_status": "matched",
}

# Real close patches are sparse: _patch_header + _CLOSE_PATCH_FIELDS only.
CLOSE_PATCH: dict[str, Any] = {
    "_kind": "close",
    "position_id": "sim-2",
    "condition_id": "0x2",
    "status": "closed",
    "user_id": "u1",
    "agent_id": "a1",
    "trigger_id": "t1",
    "exit_price": 0.70,
    "exit_at": 1757760000000,
    "exit_reason": "market_closed",
    "exit_criteria_met": [],
    "realized_pnl_usd": 36.9,
    "realized_pnl_pct": 14.8,
}

ADJUST_PATCH: dict[str, Any] = {
    "_kind": "adjust",
    "position_id": "sim-3",
    "condition_id": "0x3",
    "status": "open",
    "user_id": "u1",
    "agent_id": "a1",
    "trigger_id": "t1",
    "exit_plan": [{"type": "take_profit", "threshold": 0.78}],
    "target_sell_order_id": "ord-10",
}

PRE_SNAPSHOTS: dict[str, dict[str, Any]] = {
    "sim-2": {
        "position_id": "sim-2",
        "title": "Will the fed hold?",
        "market_url": "https://polymarket.com/event/fed",
        "side": "no",
        "entry_price": 0.61,
        "stake_usd": 250.0,
    },
    "sim-3": {
        "position_id": "sim-3",
        "title": "Will BTC close above 100k?",
        "market_url": "https://polymarket.com/event/btc",
        "side": "yes",
        "stake_usd": 100.0,
        "exit_plan": [
            {"type": "take_profit", "threshold": 0.74},
            {"type": "stop_loss", "threshold": 0.30},
        ],
        "target_sell_order_id": "ord-5",
    },
}

OPEN_EVENT: dict[str, Any] = {
    "position_event_id": "pe-1",
    "position_id": "sim-1",
    "user_id": "u1",
    "agent_id": "a1",
    "event_type": "opened",
    "trigger_id": "t1",
    "run_id": "run-1",
    "price": 0.43,
    "stake_usd": 250.0,
    "conviction": 0.72,
    "created_at": "2026-09-13T12:00:00Z",
}

CLOSE_EVENT: dict[str, Any] = {
    "position_event_id": "pe-2",
    "position_id": "sim-2",
    "user_id": "u1",
    "agent_id": "a1",
    "event_type": "closed",
    "trigger_id": "t1",
    "run_id": "run-1",
    "price": 0.70,
    "stake_usd": 250.0,
    "pnl_usd": 36.9,
    "pnl_pct": 14.8,
    "detail": {"exit_kind": "resolution", "reason": "market_closed"},
    "created_at": "2026-09-13T12:00:00Z",
}


def _build_rows() -> list[dict[str, Any]]:
    return build_payload_notifications(
        user_id="u1",
        agent_id="a1",
        run_id="run-1",
        trigger_id="t1",
        agent_name="Trader",
        trading_mode="live",
        events=[OPEN_EVENT, CLOSE_EVENT],
        patches=[CLOSE_PATCH, OPEN_PATCH, ADJUST_PATCH],
        pre_snapshots=PRE_SNAPSHOTS,
    )


def _message_update(text: str, chat_id: int = 42) -> dict[str, Any]:
    return {"message": {"message_id": 5, "chat": {"id": chat_id}, "text": text}}


def _callback_update(data: str, chat_id: int = 42, message_id: int = 7) -> dict[str, Any]:
    return {
        "callback_query": {
            "id": "cbq-1",
            "data": data,
            "message": {"message_id": message_id, "chat": {"id": chat_id}},
        }
    }


# ---------------------------------------------------------------------------
# Tier 1 — message formatting.
# ---------------------------------------------------------------------------

def test_opened_message_names_agent_side_entry_stake_and_plan() -> None:
    text = formatting.format_opened(
        _activity_row(
            "pe-1",
            detail={
                "conviction": 0.72,
                "exit_plan": "TP 78\u00a2 \u00b7 SL 30\u00a2",
                "target_sell_order_id": "ord-9",
            },
        )
    )
    assert "<b>OPEN</b> \u00b7 Trader \u00b7 live" in text
    assert "YES @ 43\u00a2 \u00b7 Stake $250" in text
    assert "Conviction 72%" in text
    assert "Exit plan: TP 78\u00a2 \u00b7 SL 30\u00a2" in text
    assert "Take-profit sell order resting" in text
    assert '<a href="https://polymarket.com/event/rain">Will it rain on Tuesday?</a>' in text


def test_closed_message_shows_signed_pnl_and_exit_kind() -> None:
    text = formatting.format_closed(
        _activity_row(
            "pe-2",
            event_type="closed",
            side="no",
            price=0.70,
            pnl_usd=36.9,
            pnl_pct=14.8,
            detail={"exit_kind": "resolution", "reason": "market_closed", "entry_price": 0.61},
        )
    )
    assert "<b>CLOSE</b> (resolution) \u00b7 Trader \u00b7 live" in text
    assert "NO 61\u00a2 \u2192 70\u00a2" in text
    assert "<b>+$36.90</b> (+14.8%)" in text
    assert "Reason: market_closed" in text


def test_adjusted_message_shows_old_to_new_plan_and_replaced_order() -> None:
    text = formatting.format_adjusted(
        _activity_row(
            "run-1:sim-3:adjust",
            event_type="adjusted",
            detail={
                "old_exit_plan": "TP 74\u00a2 \u00b7 SL 30\u00a2",
                "new_exit_plan": "TP 78\u00a2",
                "old_target_sell_order_id": "ord-5",
                "new_target_sell_order_id": "ord-10",
            },
        )
    )
    assert "<b>ADJUST</b> \u00b7 Trader \u00b7 live" in text
    assert "Exit plan: TP 74\u00a2 \u00b7 SL 30\u00a2 \u2192 TP 78\u00a2" in text
    assert "Take-profit order replaced on the venue" in text


def test_trade_proposal_message_is_explicitly_unexecuted_and_html_safe() -> None:
    text = formatting.format_event(
        _proposal_row(
            "proposal:run-1:dec-1",
            title="Will <rain> win?",
            side="no",
            detail={
                "confidence": 0.81,
                "reasoning_summary": "Signal <strong> improved & held.",
            },
        )
    )
    assert "<b>SUGGESTED BUY</b> · Trader · live" in text
    assert "Will &lt;rain&gt; win?" in text
    assert "NO at current market 43¢ · Intended stake $250" in text
    assert "Confidence 81%" in text
    assert "Signal &lt;strong&gt; improved &amp; held." in text
    assert "Proposal only · execution may differ or fail" in text


def test_trigger_received_message_preserves_the_provider_headline_safely() -> None:
    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed <watch>",
        provider_strategy_id=42,
        event_id="nl-42-abc",
        params={"text": "Rate decision <now>"},
        received_at="2026-09-26T12:00:00.000Z",
    )

    assert row["activity_id"] == "trigger:t1:nl-42-abc"
    assert row["event_type"] == "triggered"
    assert row["source"] == "trigger"
    assert row["detail"]["provider_strategy_id"] == 42
    text = formatting.format_triggered(row)
    assert text.splitlines()[0] == formatting.EVENT_RECEIVED_HEADER
    assert text.splitlines()[2] == "<b>Rate decision &lt;now&gt;</b>"
    # Capitalised before escaping: "&lt;" stays a valid entity, never "&LT;".
    assert "Trigger  </code> <b>FED &lt;WATCH&gt;</b>" in text


def test_trigger_message_shows_description_and_source_link_in_the_body() -> None:
    """The alert body carries the description and the source link — nothing
    hides behind an expandable quote anymore."""
    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-42-abc",
        params={
            "heading": "Fed holds rates",
            "description": "The committee left the target unchanged.",
            "text": "Le comité a laissé le taux inchangé.",
            "url": "https://www.reuters.com/fed",
        },
        received_at="2026-09-26T14:47:40.123Z",
    )
    text = formatting.format_triggered(row)
    assert "Fed holds rates" in text
    assert "The committee left the target unchanged." in text
    assert (
        '<code>   Source   </code> <a href="https://www.reuters.com/fed">reuters.com</a>'
        in text
    )
    assert "Received </code>" not in text
    assert "blockquote" not in text
    # The trigger name is the tap target for that trigger's events — when the
    # bot has a username to link to; plain text otherwise.
    assert "<code>   Trigger  </code> <b>FED WATCH</b>" in text
    linked = formatting.format_triggered(row, bot_username="ConduenceTestBot")
    assert (
        '<code>   Trigger  </code> <a href="https://t.me/ConduenceTestBot?start=t_t1">'
        "<b>FED WATCH</b></a>" in linked
    )
    assert row["detail"]["headline"] == "Fed holds rates"
    assert row["detail"]["summary"] == "The committee left the target unchanged."


def test_trigger_message_labels_the_source_link_with_the_source_name() -> None:
    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-1",
        params={
            "heading": "Fed holds rates",
            "source": "Reuters",
            "source_url": "https://www.reuters.com/fed",
        },
    )
    assert 'Source   </code> <a href="https://www.reuters.com/fed">Reuters</a>' in (
        formatting.format_triggered(row)
    )

    name_only = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-2",
        params={"heading": "Fed holds rates", "source": "Reuters"},
    )
    name_text = formatting.format_triggered(name_only)
    assert "Source   </code> Reuters" in name_text
    assert "<a href" not in name_text

    bare = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-3",
        params={"heading": "Fed holds rates"},
    )
    assert "Source " not in formatting.format_triggered(bare)


def test_a_news_category_event_used_to_drop_the_outlet_stored_only_on_news_type() -> None:
    """News frames name the publisher on newsType. An empty source string dropped it."""
    from notify.activity import _to_outbox_row, trigger_event_from_notification

    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-42-fed",
        params={
            "engineType": "news",
            "newsType": "Reuters",
            "text": "Fed seeks comment on stablecoin issuer proposals",
            "link": "https://www.reuters.com/fed",
        },
    )
    event = trigger_event_from_notification(_to_outbox_row(row))

    assert row["detail"]["source"] == "Reuters"
    assert row["detail"]["source_url"] == "https://www.reuters.com/fed"
    assert event["source"] == "Reuters"
    assert event["source_url"] == "https://www.reuters.com/fed"
    assert 'Source   </code> <a href="https://www.reuters.com/fed">Reuters</a>' in (
        formatting.format_triggered(row)
    )


def test_a_market_frame_does_not_label_its_source_with_the_strategy_placeholder() -> None:
    """Market frames set newsType to "strategy". The exchange stays on source."""
    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Funding",
        provider_strategy_id=42,
        event_id="nl-42-mkt",
        params={
            "engineType": "market",
            "newsType": "strategy",
            "source": "binance",
            "text": "BTC funding rate 0.15%",
            "link": "",
        },
    )
    assert row["detail"]["source"] == "binance"
    assert row["detail"]["source_url"] == ""


def test_trigger_message_does_not_repeat_the_description_when_it_is_the_headline() -> None:
    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-4",
        params={"text": "Fed holds rates"},
    )
    assert formatting.format_triggered(row).count("Fed holds rates") == 1


def test_trigger_message_omits_detail_lines_the_frame_does_not_carry() -> None:
    heading_only = formatting.format_triggered(
        build_trigger_notification(
            user_id="u1",
            trigger_id="t1",
            trigger_name="Fed watch",
            provider_strategy_id=42,
            event_id="nl-1",
            params={"heading": "Fed holds rates"},
        )
    )
    assert "<blockquote" not in heading_only
    assert "Source " not in heading_only

    no_clock = formatting.format_triggered(
        build_trigger_notification(
            user_id="u1",
            trigger_id="t1",
            trigger_name="Fed watch",
            provider_strategy_id=42,
            event_id="nl-2",
            params={"heading": "Fed holds rates", "description": "Rates unchanged today."},
            received_at="not-a-time",
        )
    )
    assert "Received </code>" not in no_clock
    assert "Rates unchanged today." in no_clock


def test_prepare_notification_rows_stores_english_copy_and_keeps_the_original() -> None:
    async def fake_format(*, source_text: str, heading: str = "", trigger_name: str = ""):
        assert source_text == "La décision est tombée ce matin"
        assert heading == "La décision est tombée ce matin"
        assert trigger_name == "Fed watch"
        return {"headline": "Decision is out", "summary": "The bank announced its decision."}

    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-42-abc",
        params={"text": "La décision est tombée ce matin"},
    )
    opened = {"event_type": "opened", "detail": {"headline": "leave me"}}
    prepared = prepare_notification_rows([row, opened], format_copy=fake_format)
    detail = prepared[0]["detail"]
    assert detail["headline"] == "Decision is out"
    assert detail["summary"] == "The bank announced its decision."
    assert detail["raw_headline"] == "La décision est tombée ce matin"
    assert detail["formatted"] is True
    assert prepared[1] is opened


def test_prepare_notification_rows_keeps_provider_text_when_formatting_fails() -> None:
    async def fake_format(**_kwargs):
        return None

    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-42-abc",
        params={"text": "La décision est tombée ce matin"},
    )
    prepared = prepare_notification_rows([row], format_copy=fake_format)
    assert prepared[0]["detail"]["headline"] == "La décision est tombée ce matin"
    assert prepared[0]["detail"].get("formatted") is not True


def test_stored_trigger_rows_are_rewritten_to_english_and_keep_the_original() -> None:
    """Rows already in the outbox are patched in English; finished rows are left alone."""
    calls: list[str] = []

    async def fake_format(*, source_text: str, heading: str = "", trigger_name: str = ""):
        calls.append(source_text)
        assert heading == source_text
        assert trigger_name == ""
        return {
            "headline": "Report: Hamas leader killed",
            "summary": "A report says a Hamas leader was killed.",
        }

    patched: dict[str, dict[str, Any]] = {}

    def patch(notification_id: str, detail: dict[str, Any]) -> None:
        patched[notification_id] = detail

    original = "דיווח: חוסל מחבל חמאס שחטף ב-7 באוקטובר"
    failed = asyncio.run(
        rewrite_outbox_rows(
            [
                {
                    "notification_id": "n-raw",
                    "detail": {
                        "headline": original,
                        "summary": "",
                        "trigger_id": "t1",
                        "provider_event_id": "e1",
                    },
                },
                {
                    "notification_id": "n-done",
                    "detail": {
                        "headline": "Already English",
                        "summary": "Already summarized in English.",
                        "formatted": True,
                        "trigger_id": "t1",
                    },
                },
                {
                    "notification_id": "n-short",
                    "detail": {"headline": "Hi", "trigger_id": "t1"},
                },
            ],
            patch=patch,
            format_copy=fake_format,
        )
    )
    assert failed == []
    assert calls == [original]
    saved = patched["n-raw"]
    assert saved["headline"] == "Report: Hamas leader killed"
    assert saved["summary"] == "A report says a Hamas leader was killed."
    assert saved["raw_headline"] == original
    assert saved["formatted"] is True
    assert saved["trigger_id"] == "t1"
    assert saved["provider_event_id"] == "e1"
    assert "n-done" not in patched
    assert "n-short" not in patched


def test_stored_trigger_rows_stay_put_when_english_formatting_fails() -> None:
    """A formatter miss does not overwrite the provider headline."""

    async def fake_format(**_kwargs: object) -> None:
        return None

    patched: list[str] = []

    def patch(notification_id: str, detail: dict[str, Any]) -> None:
        patched.append(notification_id)

    failed = asyncio.run(
        rewrite_outbox_rows(
            [
                {
                    "notification_id": "n-raw",
                    "detail": {"headline": "Российские военные сообщили об ударе"},
                }
            ],
            patch=patch,
            format_copy=fake_format,
        )
    )
    assert patched == []
    assert failed == ["n-raw"]


def test_english_formatting_waits_on_foundry_credentials(monkeypatch) -> None:
    """An OpenAI key does not enable the rewrite. Foundry key and endpoint do."""
    monkeypatch.delenv("AZURE_AI_FOUNDRY_API_KEY", raising=False)
    monkeypatch.delenv("AZURE_AI_FOUNDRY_ENDPOINT", raising=False)
    monkeypatch.setenv("LLM_API_KEY", "sk-not-used")
    assert english_formatting_available() is False
    monkeypatch.setenv("AZURE_AI_FOUNDRY_API_KEY", "foundry-key")
    assert english_formatting_available() is False
    monkeypatch.setenv(
        "AZURE_AI_FOUNDRY_ENDPOINT",
        "https://example.openai.azure.com/openai/v1",
    )
    assert english_formatting_available() is True


def test_english_copy_is_not_applied_to_an_empty_formatter_result() -> None:
    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-1",
        params={"text": "La décision est tombée ce matin"},
    )
    assert apply_english_trigger_copy(row, {"headline": "", "summary": "x"}) is row


def test_digest_lists_every_event_under_one_header() -> None:
    rows = [
        _activity_row("pe-1", title="Alpha"),
        _activity_row("pe-2", event_type="closed", title="Beta", pnl_usd=36.9),
        _activity_row("run-1:sim-3:adjust", event_type="adjusted", title="Gamma"),
        _activity_row("pe-4", event_type="closed", title="Delta", pnl_usd=-12.0),
    ]
    text = formatting.format_digest(rows)
    assert "<b>Trader</b> \u2014 4 updates" in text
    for title in ("Alpha", "Beta", "Gamma", "Delta"):
        assert text.count(title) == 1
    assert "+$36.90" in text
    assert "-$12" in text
    assert '<a href="https://polymarket.com/event/rain">Alpha</a>' in text


def test_activity_lines_and_event_cards_link_the_market_source_and_trigger() -> None:
    """A trade row links its title to the market. A firing's card links its
    source row to the article and its trigger row to that trigger's events;
    a row the firing does not carry is left out, never printed empty."""
    trade = _activity_row("pe-1", title="Will it rain?")
    assert '<a href="https://polymarket.com/event/rain">Will it rain?</a>' in (
        formatting.format_activity_line(trade, age="5m ago")
    )
    plain = _activity_row("pe-2", title="No-link market", market_url=None)
    plain_line = formatting.format_activity_line(plain, age="5m ago")
    assert "No-link market" in plain_line
    assert "<a href" not in plain_line

    firing = _trigger_firing_row(
        "tr-1",
        trigger_id="t1",
        trigger_name="Fed watch",
        headline="Fed holds rates",
        source_url="https://example.com/fed",
    )
    card = formatting.format_event_card(
        firing, number=1, age="2h ago", bot_username="ConduenceTestBot"
    )
    assert card == (
        "<b>1. Fed holds rates</b>\n"
        '<code>   Trigger  </code> <a href="https://t.me/ConduenceTestBot?start=t_t1">'
        "<b>FED WATCH</b></a>\n"
        '<code>   Source   </code> <a href="https://example.com/fed">example.com</a>\n'
        "<code>   Time     </code> 2h ago"
    )

    urlless = _trigger_firing_row(
        "tr-2",
        trigger_id="t1",
        trigger_name="Fed watch",
        headline="Fed holds rates",
    )
    assert formatting.format_event_card(urlless, number=2) == (
        "<b>2. Fed holds rates</b>\n<code>   Trigger  </code> <b>FED WATCH</b>"
    )
    headless = _trigger_firing_row(
        "tr-3", trigger_id="t1", trigger_name="Fed watch", headline=""
    )
    assert formatting.format_event_card(headless, number=3, show_trigger=False) == (
        "<b>3. FED WATCH</b>"
    )


def test_activity_store_filters_recent_rows_by_event_type_and_trigger(tmp_path) -> None:
    from notify.activity import JsonFileActivityStore

    store = JsonFileActivityStore(root=tmp_path)
    store.insert(_activity_row("pe-1", event_type="opened", created_at="2026-09-13T10:00:00Z"))
    store.insert(_activity_row("pe-2", event_type="closed", created_at="2026-09-13T11:00:00Z"))
    firing = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Fed watch",
        provider_strategy_id=42,
        event_id="nl-1",
        params={"text": "Fed holds rates"},
    )
    firing["created_at"] = "2026-09-13T12:00:00Z"
    store.insert(firing)

    trades = store.list_recent("u1", limit=10, event_types=("opened", "closed", "adjusted"))
    assert [r["event_type"] for r in trades] == ["closed", "opened"]
    triggers = store.list_recent("u1", limit=10, event_types=("triggered",))
    assert [r["event_type"] for r in triggers] == ["triggered"]
    everything = store.list_recent("u1", limit=10)
    assert [r["event_type"] for r in everything] == ["triggered", "closed", "opened"]

    # A quiet trigger keeps its own history however busy another one is: the
    # trigger filter runs before the limit, not on a fetched window.
    for i in range(12):
        busy = build_trigger_notification(
            user_id="u1",
            trigger_id="t2",
            trigger_name="Busy",
            provider_strategy_id=43,
            event_id=f"nl-busy-{i}",
            params={"text": f"Busy {i}"},
        )
        busy["created_at"] = f"2026-09-13T13:{i:02d}:00Z"
        store.insert(busy)
    quiet = store.list_recent("u1", limit=10, event_types=("triggered",), trigger_id="t1")
    assert [r["activity_id"] for r in quiet] == ["trigger:t1:nl-1"]


def test_user_authored_titles_are_html_escaped() -> None:
    text = formatting.format_opened(
        _activity_row("pe-1", title='<script>alert("x")</script> & more', market_url=None)
    )
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    assert "&amp; more" in text


def test_exit_plan_summary_converts_side_relative_thresholds_to_cents() -> None:
    assert (
        formatting.summarize_exit_plan(
            [
                {"type": "take_profit", "threshold": 0.78},
                {"type": "stop_loss", "threshold": 0.30},
                {"type": "market_closed"},
            ]
        )
        == "TP 78\u00a2 \u00b7 SL 30\u00a2"
    )
    assert formatting.summarize_exit_plan([]) == ""
    assert formatting.summarize_exit_plan(None) == ""


def test_price_and_pnl_formatters_print_exact_literals() -> None:
    assert formatting.format_cents(0.435) == "43.5\u00a2"
    assert formatting.format_cents(0.43) == "43\u00a2"
    assert formatting.format_cents(None) == "?"
    assert formatting.format_usd(250.0) == "$250"
    assert formatting.format_usd(36.9) == "$36.90"
    assert formatting.format_signed_usd(-12.0) == "-$12"
    assert formatting.format_signed_usd(36.9) == "+$36.90"
    assert formatting.format_signed_pct(-4.8) == "-4.8%"
    assert formatting.format_signed_pct(14.8) == "+14.8%"


def test_parse_command_splits_payloads_mentions_and_menu_text() -> None:
    assert formatting.parse_command("/start abc123") == ("start", "abc123")
    assert formatting.parse_command("/help@ConduenceBot") == ("help", "")
    assert formatting.parse_command("Triggers") == ("triggers", "")
    assert formatting.parse_command("trades") == ("trades", "")
    assert formatting.parse_command("Positions") == ("positions", "")
    assert formatting.parse_command("pnl") == ("pnl", "")
    assert formatting.parse_command("hello there") == ("", "")
    assert formatting.parse_command("") == ("", "")


def test_main_menu_offers_activity_triggers_trades_and_help() -> None:
    keyboard = formatting.MAIN_MENU_KEYBOARD["keyboard"]
    assert [[button["text"] for button in row] for row in keyboard] == [
        ["Activity", "Triggers"],
        ["Trades", "Help"],
    ]
    assert all(
        formatting.parse_command(button["text"])[0] for row in keyboard for button in row
    )


def test_parse_callback_round_trips_the_button_grammar() -> None:
    assert formatting.parse_callback(formatting.positions_callback("ag1", 2)) == {
        "cmd": "positions",
        "agent": "ag1",
        "page": 2,
    }
    assert formatting.parse_callback(formatting.detail_callback("sim-1", "ag1", 1)) == {
        "cmd": "detail",
        "position_id": "sim-1",
        "agent": "ag1",
        "page": 1,
    }
    assert formatting.parse_callback(formatting.activity_callback("2026-09-13T12:00:00Z")) == {
        "cmd": "activity",
        "cursor": "2026-09-13T12:00:00Z",
    }
    assert formatting.parse_callback(formatting.agent_callback("ag1")) == {
        "cmd": "agent",
        "agent_id": "ag1",
    }
    # The t:/r: cursors keep their colons: partition splits on the first only.
    assert formatting.parse_callback(
        formatting.triggers_callback("trig-1", "2026-09-13T12:00:00Z")
    ) == {
        "cmd": "triggers",
        "trigger": "trig-1",
        "before": "2026-09-13T12:00:00Z",
    }
    assert formatting.parse_callback(formatting.trades_callback("all", "")) == {
        "cmd": "trades",
        "agent": "all",
        "before": "",
    }
    # A 36-char trigger id + a 20-char cursor stays inside Telegram's 64 bytes.
    assert (
        len(
            formatting.triggers_callback(
                "b037cf2f-edeb-4ee2-a701-ca26ae34976b",
                "2026-09-26T14:47:40Z",
            ).encode("utf-8")
        )
        <= 64
    )
    assert formatting.parse_callback("noop") == {"cmd": "noop"}
    assert formatting.parse_callback(formatting.trigger_picker_callback()) == {
        "cmd": "trigger_picker"
    }
    assert formatting.parse_callback("bogus:garbage") is None
    assert formatting.parse_callback("") is None


def test_unrealized_pnl_is_side_relative() -> None:
    yes = formatting.unrealized_pnl(
        {"side": "yes", "entry_price": 0.40, "last_mark_price": 0.50, "stake_usd": 100.0}
    )
    assert yes == (25.0, 25.0)
    no = formatting.unrealized_pnl(
        {"side": "no", "entry_price": 0.60, "last_mark_price": 0.50, "stake_usd": 100.0}
    )
    assert no == (25.0, 25.0)
    assert formatting.unrealized_pnl({"side": "yes", "entry_price": None}) is None


# ---------------------------------------------------------------------------
# Tier 1 — notification row builders (pure).
# ---------------------------------------------------------------------------

def test_proposal_builder_keeps_only_buy_and_sell_decisions_with_stable_ids() -> None:
    decisions = [
        {
            "decision_id": "dec-buy",
            "action": "enter_position",
            "condition_id": "0xBUY",
            "title": "Will it rain?",
            "side": "YES",
            "market_implied_prob": 0.43,
            "stake_usd": 250.0,
            "confidence": 0.72,
            "reasoning_summary": "Forecast moved.",
        },
        {
            "decision_id": "dec-sell",
            "action": "exit_position",
            "condition_id": "0xSELL",
            "title": "Will rates fall?",
            "side": "NO",
            "market_implied_prob": 0.61,
            "stake_usd": 100.0,
            "position_id": "sim-2",
        },
        {"decision_id": "dec-veto", "action": "ignore_event"},
    ]
    rows = build_proposal_notifications(
        user_id="u1",
        agent_id="a1",
        run_id="run-1",
        trigger_id="t1",
        agent_name="Trader",
        trading_mode="paper",
        decisions=decisions,
    )
    assert [(row["activity_id"], row["event_type"]) for row in rows] == [
        ("proposal:run-1:dec-buy", "suggested_buy"),
        ("proposal:run-1:dec-sell", "suggested_sell"),
    ]
    assert rows[0]["title"] == "Will it rain?"
    assert rows[0]["price"] == 0.43
    assert rows[0]["detail"]["confidence"] == 0.72
    assert rows[1]["position_id"] == "sim-2"


def test_payload_builder_emits_one_row_per_patch_hydrated_and_diffed() -> None:
    rows = _build_rows()
    by_type = {row["event_type"]: row for row in rows}
    assert len(rows) == 3

    opened = by_type["opened"]
    assert opened["activity_id"] == "pe-1"  # the event's id wins for de-dupe
    assert opened["price"] == 0.43
    assert opened["detail"]["conviction"] == 0.72
    assert opened["detail"]["exit_plan"] == "TP 78\u00a2 \u00b7 SL 30\u00a2"
    assert opened["detail"]["target_sell_order_id"] == "ord-9"
    assert opened["agent_name"] == "Trader"
    assert opened["trading_mode"] == "live"

    closed = by_type["closed"]
    assert closed["activity_id"] == "pe-2"
    # Sparse close patch: title/side/stake/entry come from the pre-snapshot.
    assert closed["title"] == "Will the fed hold?"
    assert closed["side"] == "no"
    assert closed["stake_usd"] == 250.0
    assert closed["pnl_usd"] == 36.9
    assert closed["detail"]["exit_kind"] == "resolution"
    assert closed["detail"]["entry_price"] == 0.61

    adjusted = by_type["adjusted"]
    assert adjusted["activity_id"] == "run-1:sim-3:adjust"
    assert adjusted["title"] == "Will BTC close above 100k?"
    assert adjusted["detail"]["old_exit_plan"] == "TP 74\u00a2 \u00b7 SL 30\u00a2"
    assert adjusted["detail"]["new_exit_plan"] == "TP 78\u00a2"
    assert adjusted["detail"]["old_target_sell_order_id"] == "ord-5"
    assert adjusted["detail"]["new_target_sell_order_id"] == "ord-10"


def test_payload_builder_still_notifies_an_event_no_patch_covered() -> None:
    rows = build_payload_notifications(
        user_id="u1",
        agent_id="a1",
        run_id="run-1",
        events=[CLOSE_EVENT],
        patches=[],
    )
    assert len(rows) == 1
    assert rows[0]["activity_id"] == "pe-2"
    assert rows[0]["event_type"] == "closed"
    assert rows[0]["pnl_usd"] == 36.9
    assert rows[0]["detail"]["exit_kind"] == "resolution"


def test_close_notification_id_is_deterministic_per_close() -> None:
    position = {
        "position_id": "sim-1",
        "user_id": "u1",
        "agent_id": "a1",
        "title": "Will it rain?",
        "side": "yes",
        "entry_price": 0.43,
        "exit_price": 0.70,
        "exit_at": 1757760000000,
        "exit_reason": "manual_close",
        "stake_usd": 250.0,
        "realized_pnl_usd": 36.9,
        "realized_pnl_pct": 14.8,
    }
    first = build_close_notification(position, source="manual", exit_kind="manual")
    again = build_close_notification(position, source="manual", exit_kind="manual")
    assert first["activity_id"] == "close:sim-1:1757760000000"
    assert again["activity_id"] == first["activity_id"]  # retry of one close de-dupes
    # Two producers reporting the SAME booked close (reconcile + sweep racing
    # one row) compute one id — source lives in the row, not in the key.
    raced = build_close_notification(position, source="sweep")
    assert raced["activity_id"] == first["activity_id"]
    assert raced["source"] == "sweep"
    reopened = {**position, "exit_at": 1757769999999}
    later = build_close_notification(reopened, source="manual")
    assert later["activity_id"] != first["activity_id"]  # a new close is a new event
    assert first["event_type"] == "closed"
    assert first["source"] == "manual"
    assert first["detail"]["entry_price"] == 0.43


# ---------------------------------------------------------------------------
# Tier 3 — dispatch control flow.
# ---------------------------------------------------------------------------

def test_dispatch_inserts_then_sends_once_and_marks_sent() -> None:
    store = FakeActivityStore()
    links = FakeLinkStore(chat_for_user=777)
    capture = TelegramCapture()
    record_and_notify(
        [_proposal_row("proposal:run-1:dec-1")],
        store=store,
        links=links,
        client=_client(capture),
    )
    assert [row["activity_id"] for row in store.rows] == ["proposal:run-1:dec-1"]
    assert len(capture.calls) == 1
    method, payload = capture.calls[0]
    assert method == "sendMessage"
    assert payload["chat_id"] == 777
    assert payload["parse_mode"] == "HTML"
    assert "<b>SUGGESTED BUY</b>" in payload["text"]
    assert store.marks == [("proposal:run-1:dec-1", "sent")]


def test_booked_open_and_close_rows_are_recorded_without_duplicate_pushes() -> None:
    store = FakeActivityStore()
    links = FakeLinkStore(chat_for_user=777)
    capture = TelegramCapture()
    rows = [
        _activity_row("pe-open", event_type="opened"),
        _activity_row("pe-close", event_type="closed"),
    ]

    record_and_notify(rows, store=store, links=links, client=_client(capture))

    assert [row["activity_id"] for row in store.rows] == ["pe-open", "pe-close"]
    assert capture.calls == []
    assert store.marks == [("pe-open", "skipped"), ("pe-close", "skipped")]


def test_trigger_dispatch_looks_up_and_sends_only_the_trigger_owner() -> None:
    row = build_trigger_notification(
        user_id="trigger-owner",
        trigger_id="t1",
        trigger_name="Central bank alert",
        provider_strategy_id=42,
        event_id="nl-42-abc",
        params={"text": "The decision is live."},
    )
    store = FakeActivityStore()
    links = FakeLinkStore(chat_for_user=777)
    capture = TelegramCapture()

    record_and_notify([row], store=store, links=links, client=_client(capture))

    assert links.calls == [("chat_for_user", "trigger-owner")]
    assert capture.calls[0][1]["chat_id"] == 777
    assert capture.calls[0][1]["text"].startswith(
        f"{formatting.EVENT_RECEIVED_HEADER}\n\n<b>The decision is live.</b>"
    )
    assert "<b>CENTRAL BANK ALERT</b>" in capture.calls[0][1]["text"]
    assert store.marks == [("trigger:t1:nl-42-abc", "sent")]


def test_a_trigger_firing_with_telegram_delivery_off_is_stored_and_not_sent() -> None:
    """deliver=False keeps the event row and does not call Telegram."""
    row = build_trigger_notification(
        user_id="trigger-owner",
        trigger_id="t1",
        trigger_name="Central bank alert",
        provider_strategy_id=42,
        event_id="nl-42-abc",
        params={"text": "The decision is live."},
        deliver=False,
    )
    store = FakeActivityStore()
    links = FakeLinkStore(chat_for_user=777)
    capture = TelegramCapture()

    record_and_notify([row], store=store, links=links, client=_client(capture))

    assert [row["activity_id"] for row in store.rows] == ["trigger:t1:nl-42-abc"]
    assert capture.calls == []
    assert links.calls == []
    assert store.marks == [("trigger:t1:nl-42-abc", "skipped")]


def test_dispatch_never_sends_a_duplicate_activity_id() -> None:
    store = FakeActivityStore(insert_result=False)  # lost the insert race
    links = FakeLinkStore(chat_for_user=777)
    capture = TelegramCapture()
    record_and_notify(
        [_proposal_row("proposal:run-1:dec-1")],
        store=store,
        links=links,
        client=_client(capture),
    )
    assert capture.calls == []
    assert store.marks == []


def test_dispatch_logs_skipped_and_sends_nothing_without_a_linked_chat() -> None:
    store = FakeActivityStore()
    links = FakeLinkStore(chat_for_user=None)
    capture = TelegramCapture()
    record_and_notify(
        [_proposal_row("proposal:run-1:dec-1")],
        store=store,
        links=links,
        client=_client(capture),
    )
    assert capture.calls == []
    assert store.marks == [("proposal:run-1:dec-1", "skipped")]


def test_dispatch_marks_failed_when_telegram_rejects_the_message() -> None:
    store = FakeActivityStore()
    links = FakeLinkStore(chat_for_user=777)
    capture = TelegramCapture(envelope={"ok": False, "description": "bot was blocked"})
    record_and_notify(
        [_proposal_row("proposal:run-1:dec-1")],
        store=store,
        links=links,
        client=_client(capture),
    )
    assert store.marks == [("proposal:run-1:dec-1", "failed")]


def test_dispatch_marks_failed_and_does_not_raise_on_transport_errors() -> None:
    import httpx

    store = FakeActivityStore()
    links = FakeLinkStore(chat_for_user=777)
    capture = TelegramCapture(exc=httpx.ConnectError("no route"))
    record_and_notify(
        [_proposal_row("proposal:run-1:dec-1")],
        store=store,
        links=links,
        client=_client(capture),
    )
    assert store.marks == [("proposal:run-1:dec-1", "failed")]


def test_dispatch_collapses_more_than_three_events_into_one_digest() -> None:
    store = FakeActivityStore()
    links = FakeLinkStore(chat_for_user=777)
    capture = TelegramCapture()
    rows = [
        _proposal_row("proposal:run-1:dec-1", title="Alpha"),
        _proposal_row("proposal:run-1:dec-2", title="Beta"),
        _proposal_row("proposal:run-1:dec-3", event_type="suggested_sell", title="Gamma"),
        _proposal_row("proposal:run-1:dec-4", event_type="suggested_sell", title="Delta"),
    ]
    record_and_notify(rows, store=store, links=links, client=_client(capture))
    assert len(capture.calls) == 1  # one digest, not four alerts
    text = capture.calls[0][1]["text"]
    assert "4 updates" in text
    assert sorted(store.marks) == [
        ("proposal:run-1:dec-1", "sent"),
        ("proposal:run-1:dec-2", "sent"),
        ("proposal:run-1:dec-3", "sent"),
        ("proposal:run-1:dec-4", "sent"),
    ]


# ---------------------------------------------------------------------------
# Tier 3 — update planning.
# ---------------------------------------------------------------------------

def test_start_with_code_redeems_links_and_sends_the_menu() -> None:
    links = FakeLinkStore(redeem_user="u1")
    replies = plan_replies(
        _message_update("/start code123"),
        reader=FakeReader(),
        links=links,
        username="ConduenceTestBot",
    )
    assert ("redeem_code", "code123") in links.calls
    assert links.linked == [(42, "u1")]
    assert len(replies) == 1
    assert replies[0].chat_id == 42
    assert "Welcome to Conduence" in replies[0].text
    assert replies[0].reply_markup == formatting.MAIN_MENU_KEYBOARD


def test_start_with_a_stale_code_reports_it_without_linking() -> None:
    links = FakeLinkStore(redeem_user=None)
    replies = plan_replies(
        _message_update("/start expired"),
        reader=FakeReader(),
        links=links,
        username="ConduenceTestBot",
    )
    assert links.linked == []
    assert len(replies) == 1
    assert "invalid, expired, or already used" in replies[0].text


def test_an_unlinked_chat_gets_instructions_and_no_data_is_read() -> None:
    reader = FakeReader(positions=[{"position_id": "sim-1", "title": "Secret"}])
    links = FakeLinkStore(user_for_chat=None)
    replies = plan_replies(
        _message_update("/positions"),
        reader=reader,
        links=links,
        username="ConduenceTestBot",
    )
    assert len(replies) == 1
    assert "not linked" in replies[0].text
    assert reader.calls == []  # another user's book is never even fetched


def test_positions_view_lists_open_positions_with_detail_buttons() -> None:
    """Switched off in Telegram for now (DISABLED_COMMANDS); the view is
    driven directly so it still works the day it is switched back on."""
    positions = [
        {
            "position_id": "sim-1",
            "agent_id": "a1",
            "title": "Will it rain on Tuesday?",
            "side": "yes",
            "entry_price": 0.43,
            "stake_usd": 250.0,
            "last_mark_price": 0.50,
        },
        {
            "position_id": "sim-2",
            "agent_id": "a1",
            "title": "Will the fed hold?",
            "side": "no",
            "entry_price": 0.61,
            "stake_usd": 100.0,
        },
    ]
    reader = FakeReader(
        positions=positions,
        agents=[{"agent_id": "a1", "name": "Trader", "trading_mode": "live"}],
    )
    reply = _positions_reply(reader, "u1", "all", 0)
    text = reply["text"]
    assert "<b>Positions</b> \u00b7 2 \u00b7 Stake $350" in text
    assert "Will it rain on Tuesday?" in text
    assert "Will the fed hold?" in text
    buttons = [
        button["callback_data"]
        for row_ in (reply["reply_markup"] or {}).get("inline_keyboard", [])
        for button in row_
    ]
    assert formatting.detail_callback("sim-1", "all", 0) in buttons
    assert formatting.detail_callback("sim-2", "all", 0) in buttons


def test_position_detail_view_offers_a_working_back() -> None:
    """Switched off in Telegram for now (DISABLED_CALLBACKS); driven directly."""
    positions = [
        {
            "position_id": "sim-1",
            "agent_id": "a1",
            "title": "Will it rain on Tuesday?",
            "side": "yes",
            "entry_price": 0.43,
            "stake_usd": 250.0,
            "exit_plan": [{"type": "take_profit", "threshold": 0.78}],
            "entry_thesis": "Front says rain.",
        }
    ]
    reader = FakeReader(positions=positions, agents=[])
    reply = _detail_reply(reader, "u1", "sim-1", "all", 0)
    assert "YES @ 43\u00a2 \u00b7 Stake $250" in reply["text"]
    assert "Exit plan: TP 78\u00a2" in reply["text"]
    assert "<i>Front says rain.</i>" in reply["text"]
    back = reply["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert back == formatting.positions_callback("all", 0)


def test_activity_lists_the_ten_latest_trigger_events_with_trigger_links() -> None:
    firings = [
        _trigger_firing_row(
            f"tr-{i:02d}",
            trigger_id="t1" if i % 2 else "t2",
            trigger_name="Fed watch" if i % 2 else "Earnings watch",
            headline=f"Headline {i:02d}",
            created_at=f"2026-09-13T11:{59 - i:02d}:00Z",
        )
        for i in range(11)
    ]
    trade = _activity_row(
        "pe-1", event_type="closed", title="Will the fed hold?", created_at="2026-09-13T11:59:30Z"
    )
    reader = FakeReader(activity=[trade, *firings])
    replies = plan_replies(
        _message_update("/activity"),
        reader=reader,
        links=FakeLinkStore(user_for_chat="u1"),
        username="ConduenceTestBot",
        now=FROZEN_NOW,
    )
    assert len(replies) == 1
    text = replies[0].text
    assert text.startswith("<b>Activity</b>\n<i>Latest 10 events.</i>")
    assert "Will the fed hold?" not in text  # agent trades stay out while agents are off
    assert "Headline 00" in text and "Headline 09" in text
    assert "Headline 10" not in text  # ten per page
    assert text.index("Headline 00") < text.index("Headline 09")  # newest first
    assert (
        '<a href="https://t.me/ConduenceTestBot?start=t_t2"><b>EARNINGS WATCH</b></a>' in text
    )
    assert "<code>   Time     </code> 1m ago" in text
    assert _view_buttons(replies[0]) == [
        {
            "text": "Older \u00bb",
            "callback_data": formatting.activity_callback("2026-09-13T11:50:00Z"),
        }
    ]


def _view_buttons(reply: Any) -> list[dict[str, Any]]:
    return [
        button
        for row_ in (reply.reply_markup or {}).get("inline_keyboard", [])
        for button in row_
    ]


def test_every_command_help_lists_gets_a_real_answer() -> None:
    reader = FakeReader()

    def answer(text: str) -> str:
        return plan_replies(
            _message_update(text),
            reader=reader,
            links=FakeLinkStore(user_for_chat="u1"),
            username="ConduenceTestBot",
            now=FROZEN_NOW,
        )[0].text

    fallback = answer("/no-such-command")
    for name, _ in formatting.HELP_COMMANDS:
        assert f"<code>   /{name} " in formatting.HELP_TEXT
        assert answer(f"/{name}") != fallback, f"/{name} is in Help but unanswered"


def test_triggers_screen_asks_all_or_one_trigger_before_showing_events() -> None:
    reader = FakeReader(
        triggers=[
            {"trigger_id": "t1", "name": "Fed watch"},
            {"trigger_id": "t2", "name": "Earnings watch"},
        ],
        activity=[
            _trigger_firing_row(
                "tr-1",
                trigger_id="t1",
                trigger_name="Fed watch",
                headline="Fed holds rates",
                source_url="https://example.com/fed",
                created_at="2026-09-13T11:55:00Z",
            ),
            _trigger_firing_row(
                "tr-2",
                trigger_id="t2",
                trigger_name="Earnings watch",
                headline="ACME beats estimates",
                created_at="2026-09-13T10:00:00Z",
            ),
        ],
    )

    def screen(update: dict[str, Any]) -> Any:
        return plan_replies(
            update,
            reader=reader,
            links=FakeLinkStore(user_for_chat="u1"),
            username="ConduenceTestBot",
            now=FROZEN_NOW,
        )[0]

    picker = screen(_message_update("Triggers"))
    assert picker.text == "<b>Triggers</b>\n<i>Choose which events to show.</i>"
    assert "recent_activity" not in reader.calls  # a choice first, no feed
    assert _view_buttons(picker) == [
        {"text": "All triggers", "callback_data": formatting.triggers_callback("all")},
        {"text": "FED WATCH", "callback_data": formatting.triggers_callback("t1")},
        {"text": "EARNINGS WATCH", "callback_data": formatting.triggers_callback("t2")},
    ]
    assert screen(_callback_update(formatting.trigger_picker_callback())).text == picker.text

    everything = screen(_callback_update(formatting.triggers_callback("all")))
    activity = screen(_message_update("Activity"))
    assert everything.text.startswith("<b>Triggers</b>\n")
    assert everything.text.split("\n", 1)[1] == activity.text.split("\n", 1)[1]
    assert _view_buttons(everything) == [
        {"text": "\u00ab Triggers", "callback_data": formatting.trigger_picker_callback()}
    ]
    assert activity.reply_markup is None  # both events fit on one page


def test_a_trigger_link_opens_only_that_triggers_events() -> None:
    rows: list[dict[str, Any]] = []
    for i in range(11):  # interleaved, newest first, as the store returns them
        rows.append(
            _trigger_firing_row(
                f"tr-b{i:02d}",
                trigger_id="t2",
                trigger_name="Earnings watch",
                headline=f"ACME {i:02d}",
                created_at=f"2026-09-13T11:{59 - 2 * i:02d}:00Z",
            )
        )
        rows.append(
            _trigger_firing_row(
                f"tr-a{i:02d}",
                trigger_id="t1",
                trigger_name="Fed watch",
                headline=f"Fed {i:02d}",
                created_at=f"2026-09-13T11:{58 - 2 * i:02d}:00Z",
            )
        )
    reader = FakeReader(
        activity=rows,
        triggers=[
            {"trigger_id": "t1", "name": "Fed watch"},
            {"trigger_id": "t2", "name": "Earnings watch"},
        ],
    )
    links = FakeLinkStore(user_for_chat="u1")
    opened = plan_replies(
        _message_update("/start t_t1"),
        reader=reader,
        links=links,
        username="ConduenceTestBot",
        now=FROZEN_NOW,
    )
    assert len(opened) == 1
    text = opened[0].text
    assert text.startswith("<b>FED WATCH</b>\n<i>All events, newest first.</i>")
    assert not any(call[0] == "redeem_code" for call in links.calls)  # not a link code
    assert reader.trigger_filters == ["t1"]  # filtered in the store, not on a window
    assert "Fed 00" in text and "Fed 09" in text and "Fed 10" not in text
    assert "ACME" not in text  # the other trigger's events stay out
    assert "Trigger  </code>" not in text  # the screen already names its trigger
    older, back = _view_buttons(opened[0])
    assert older == {
        "text": "Older \u00bb",
        "callback_data": formatting.triggers_callback("t1", "2026-09-13T11:40:00Z"),
    }
    assert back == {
        "text": "\u00ab Triggers",
        "callback_data": formatting.trigger_picker_callback(),
    }

    page_two = plan_replies(
        _callback_update(older["callback_data"]),
        reader=reader,
        links=links,
        username="ConduenceTestBot",
        now=FROZEN_NOW,
    )[0]
    assert page_two.edit_message_id == 7  # paging edits its own message
    assert "Fed 10" in page_two.text and "Fed 09" not in page_two.text
    assert _view_buttons(page_two) == [back]  # no Older past the last event


def test_trades_view_lists_the_latest_trades_with_agent_chips() -> None:
    reader = FakeReader(
        activity=[
            _trigger_firing_row(
                "tr-9",
                trigger_id="t1",
                trigger_name="Fed watch",
                headline="Fed holds rates",
                created_at="2026-09-13T11:58:00Z",
            ),
            _proposal_row(
                "proposal:run-2:dec-2",
                event_type="suggested_sell",
                title="Will the fed hold?",
                agent_id="a2",
                agent_name="Scalper",
                market_url="https://polymarket.com/event/fed",
                created_at="2026-09-13T11:55:00Z",
            ),
            _proposal_row(
                "proposal:run-1:dec-1",
                title="Will it rain on Tuesday?",
                created_at="2026-09-13T10:00:00Z",
            ),
        ],
        agents=[
            {"agent_id": "a1", "name": "Trader", "trading_mode": "live"},
            {"agent_id": "a2", "name": "Scalper", "trading_mode": "paper"},
        ],
    )
    reply = _trades_reply(reader, "u1", "all", "", now=FROZEN_NOW)
    text = reply["text"]
    assert "<b>Trades</b>" in text
    assert '<a href="https://polymarket.com/event/fed">Will the fed hold?</a>' in text
    assert "Will it rain on Tuesday?" in text
    assert "Fed holds rates" not in text  # firings never leak into trades
    assert text.index("Will the fed") < text.index("Will it rain")
    buttons = [
        b["callback_data"] for row_ in reply["reply_markup"]["inline_keyboard"] for b in row_
    ]
    assert formatting.trades_callback("all") in buttons
    assert formatting.trades_callback("a1") in buttons
    assert formatting.trades_callback("a2") in buttons


def test_trades_view_filters_to_one_agent_and_names_it() -> None:
    reader = FakeReader(
        activity=[
            _proposal_row(
                "proposal:run-2:dec-2",
                event_type="suggested_sell",
                title="Will the fed hold?",
                agent_id="a2",
                agent_name="Scalper",
                created_at="2026-09-13T11:55:00Z",
            ),
            _proposal_row(
                "proposal:run-1:dec-1",
                title="Will it rain on Tuesday?",
                agent_id="a1",
                agent_name="Trader",
                created_at="2026-09-13T10:00:00Z",
            ),
        ],
        agents=[
            {"agent_id": "a1", "name": "Trader", "trading_mode": "live"},
            {"agent_id": "a2", "name": "Scalper", "trading_mode": "paper"},
        ],
    )
    text = _trades_reply(reader, "u1", "a2", "", now=FROZEN_NOW)["text"]
    assert "<b>Trades</b>" in text
    assert "<i>Scalper</i>" in text
    assert "Will the fed hold?" in text
    assert "Will it rain" not in text  # the other agent's trades stay out


def test_list_views_page_older_events_through_the_cursor() -> None:
    rows = [
        _trigger_firing_row(
            f"tr-{i:02d}",
            trigger_id="t1",
            trigger_name="Fed watch",
            headline=f"Headline {i:02d}",
            created_at=f"2026-09-13T{11 - i:02d}:00:00Z",
        )
        for i in range(12)
    ]
    reader = FakeReader(activity=rows, triggers=[{"trigger_id": "t1", "name": "Fed watch"}])
    links = FakeLinkStore(user_for_chat="u1")

    first = plan_replies(
        _callback_update(formatting.triggers_callback("all")),
        reader=reader,
        links=links,
        username="ConduenceTestBot",
        now=FROZEN_NOW,
    )[0]
    older = [b for b in _view_buttons(first) if b["text"] == "Older \u00bb"]
    assert older == [
        {
            "text": "Older \u00bb",
            # page 1 shows the ten newest; page 2 starts below the tenth
            "callback_data": formatting.triggers_callback("all", "2026-09-13T02:00:00Z"),
        }
    ]

    second = plan_replies(
        _callback_update(older[0]["callback_data"]),
        reader=reader,
        links=links,
        username="ConduenceTestBot",
        now=FROZEN_NOW,
    )[0]
    assert "Headline 10" in second.text
    assert "Headline 11" in second.text
    assert "Headline 00" not in second.text
    assert [b["text"] for b in _view_buttons(second)] == ["\u00ab Triggers"]  # no Older

    third = plan_replies(
        _callback_update(formatting.triggers_callback("all", "2026-09-13T00:00:00Z")),
        reader=reader,
        links=links,
        username="ConduenceTestBot",
        now=FROZEN_NOW,
    )[0]
    assert "No older events." in third.text


def test_event_screens_answer_honestly_when_empty() -> None:
    reader = FakeReader(activity=[], triggers=[])
    links = FakeLinkStore(user_for_chat="u1")

    def reply(text: str) -> Any:
        return plan_replies(
            _message_update(text),
            reader=reader,
            links=links,
            username="ConduenceTestBot",
            now=FROZEN_NOW,
        )[0]

    empty = reply("Activity")
    assert "No events yet" in empty.text
    assert empty.reply_markup is None
    no_triggers = reply("Triggers")
    assert "No saved triggers yet." in no_triggers.text
    assert [b["text"] for b in _view_buttons(no_triggers)] == ["All triggers"]
    # An unknown id — or another user's, since reads are scoped to this
    # chat's owner — names nothing and shows nothing.
    stranger = reply("/start t_t9")
    assert stranger.text.startswith("<b>TRIGGER</b>")
    assert "No events for this trigger yet." in stranger.text


def test_disabled_commands_and_their_old_buttons_read_no_data() -> None:
    reader = FakeReader(positions=[{"position_id": "sim-1", "title": "Secret"}])
    links = FakeLinkStore(user_for_chat="u1")

    def plan(update: dict[str, Any]) -> Any:
        return plan_replies(update, reader=reader, links=links, username="ConduenceTestBot")[0]

    fallback = plan(_message_update("hello there"))
    for text in ("/positions", "/pnl", "/agents", "Positions", "PnL", "Agents"):
        reply = plan(_message_update(text))
        assert (reply.text, reply.reply_markup) == (
            fallback.text,
            formatting.MAIN_MENU_KEYBOARD,
        ), text
    for data in (
        formatting.positions_callback("all", 0),
        formatting.detail_callback("sim-1"),
        formatting.agent_callback("a1"),
    ):
        assert plan(_callback_update(data)).text == "That button is no longer valid.", data
    assert reader.calls == []


def test_trades_command_and_button_show_agent_proposals() -> None:
    reader = FakeReader(activity=[_proposal_row("proposal:run-1:dec-1")])
    links = FakeLinkStore(user_for_chat="u1")
    for update in (
        _message_update("/trades"),
        _message_update("Trades"),
        _callback_update(formatting.trades_callback("all")),
    ):
        reply = plan_replies(update, reader=reader, links=links, username="ConduenceTestBot")[0]
        assert "<b>Trades</b>" in reply.text
        assert "Suggested Buy" in reply.text
    assert "recent_activity" in reader.calls


def test_activity_row_round_trips_through_the_notification_outbox_mapping() -> None:
    """The legacy position_activity row shape must survive the outbox mapping.

    db_updation.md: Supabase storage moved to notification_outbox, keeping the
    display fields in ``detail``. A row that loses its keys on the way in or
    out would break the de-dupe guard (activity_id) and the history command.
    """
    from notify.activity import _from_outbox_row, _to_outbox_row

    row = {
        "activity_id": "close:p1:2",
        "user_id": "u1",
        "agent_id": "a1",
        "agent_name": "Trader",
        "position_id": "p1",
        "condition_id": "cond-1",
        "title": "Will the fed hold?",
        "market_url": "https://polymarket.example/cond-1",
        "trading_mode": "live",
        "event_type": "closed",
        "side": "yes",
        "price": 0.61,
        "stake_usd": 250.0,
        "pnl_usd": 36.9,
        "pnl_pct": 0.16,
        "run_id": "run-1",
        "trigger_id": "trig-1",
        "source": "wake",
        "notify_status": "sent",
        "created_at": "2026-09-13T11:55:00Z",
        "detail": {"custom": "kept"},
    }
    restored = _from_outbox_row(_to_outbox_row(row))
    assert restored["activity_id"] == "close:p1:2"
    assert restored["user_id"] == "u1"
    assert restored["agent_name"] == "Trader"
    assert restored["title"] == "Will the fed hold?"
    assert restored["pnl_usd"] == 36.9
    assert restored["notify_status"] == "sent"
    assert restored["detail"].get("custom") == "kept", (
        "notify.activity mapping must keep extra detail keys untouched"
    )


def test_trigger_notification_is_the_event_row() -> None:
    """A firing on the notification outbox is the event the trigger page shows."""
    from notify.activity import trigger_event_from_notification

    event = trigger_event_from_notification(
        {
            "notification_id": "trigger:b037cf2f-edeb-4ee2-a701-ca26ae34976b:nl-2929-abc",
            "created_at": "2026-09-26T14:47:43+00:00",
            "detail": {
                "headline": "BMONEY Price Rise 6.44%, 1 times in 24h",
                "trigger_id": "b037cf2f-edeb-4ee2-a701-ca26ae34976b",
                "provider_event_id": "nl-2929-abc",
                "received_at": "2026-09-26T14:47:40Z",
            },
        }
    )
    assert event["event_id"] == "nl-2929-abc"
    assert event["trigger_id"] == "b037cf2f-edeb-4ee2-a701-ca26ae34976b"
    assert event["headline"] == "BMONEY Price Rise 6.44%, 1 times in 24h"
    assert event["received_at"] == "2026-09-26T14:47:40Z"
    # A row written before the provider time was stored falls back to receipt.
    assert event["triggered_at"] == "2026-09-26T14:47:40Z"
    assert event["summary"] is None
    assert event["formatted"] is False


def test_trigger_event_reports_whether_the_stored_copy_is_english() -> None:
    """The page only treats a row as English when the stored detail says so."""
    from notify.activity import trigger_event_from_notification

    done = trigger_event_from_notification(
        {
            "notification_id": "n2",
            "detail": {
                "headline": "Report: a Hamas leader was killed",
                "formatted": True,
                "trigger_id": "t1",
            },
        }
    )
    assert done["formatted"] is True
    assert done["headline"] == "Report: a Hamas leader was killed"


def test_a_trigger_firing_round_trips_every_field_the_trigger_page_shows() -> None:
    """build → notification_outbox → trigger page keeps the event's content."""
    from notify.activity import _to_outbox_row, trigger_event_from_notification

    row = build_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Price watch",
        provider_strategy_id=2929,
        event_id="nl-2929-abc",
        params={
            "text": "BMONEY Price Rise 6.44%",
            "summary": "Up 6.44% in 24h",
            "url": "https://example.com/bmoney",
            "createdAt": 1790434051000,
        },
        received_at="2026-09-26T14:47:40Z",
    )
    event = trigger_event_from_notification(_to_outbox_row(row))

    assert event["event_id"] == "nl-2929-abc"
    assert event["trigger_id"] == "t1"
    assert event["headline"] == "BMONEY Price Rise 6.44%"
    assert event["summary"] == "Up 6.44% in 24h"
    assert event["source_url"] == "https://example.com/bmoney"
    assert event["triggered_at"] == "2026-09-26T14:47:31Z"
    assert event["received_at"] == "2026-09-26T14:47:40Z"


def test_a_trigger_firing_was_never_recorded_without_a_bot_token(monkeypatch) -> None:
    """The outbox row is the trigger's event record, so it no longer waits on Telegram.

    ``trigger_events`` is gone; with the old bot-token gate, a deployment with
    no token billed the receipt and stored no event for the trigger page.
    """
    import notifications.telegram_delivery as delivery

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    recorded: list[list[dict[str, Any]]] = []
    monkeypatch.setattr(delivery, "_run_detached", recorded.append)

    delivery.schedule_trigger_notification(
        user_id="u1",
        trigger_id="t1",
        trigger_name="Price watch",
        provider_strategy_id=2929,
        event_id="nl-2929-abc",
        params={"text": "BMONEY Price Rise 6.44%"},
    )

    assert [[r["activity_id"] for r in rows] for rows in recorded] == [
        ["trigger:t1:nl-2929-abc"]
    ]


# ---------------------------------------------------------------------------
# Waitlist — notify.waitlist.
# ---------------------------------------------------------------------------

def _resend_transport(sent: list[tuple[Any, dict[str, Any]]], *, refuse_subject: str = ""):
    """Records every Resend request; ``httpx.MockTransport`` keeps sockets shut."""
    import httpx

    def handle(request):
        payload = json.loads(request.content)
        sent.append((request, payload))
        if payload["subject"] == refuse_subject:
            return httpx.Response(422, json={"name": "validation_error"})
        return httpx.Response(200, json={"id": f"email-{len(sent)}"})

    return httpx.MockTransport(handle)


def test_waitlist_accepts_only_a_trimmed_lowercased_permanent_address() -> None:
    assert validate_email("  Trader@Example.COM \n") == "trader@example.com"
    for malformed in ("", "trader", "trader@example", "a b@example.com", "@example.com"):
        with pytest.raises(ValueError, match=r"^Please enter a valid email address\.$"):
            validate_email(malformed)
    with pytest.raises(ValueError, match=r"^Please use a permanent email address\.$"):
        validate_email("someone@Mailinator.com")


def test_waitlist_notification_cannot_carry_markup_from_the_submitted_address() -> None:
    notice = build_notification_email('a"<b>@x.io')

    assert "<b>" not in notice.html
    assert 'href="mailto:a&quot;&lt;b&gt;@x.io"' in notice.html


def test_one_waitlist_signup_sends_the_welcome_to_the_address_and_the_notice_to_the_team() -> None:
    sent: list[tuple[Any, dict[str, Any]]] = []

    asyncio.run(
        send_waitlist_emails("trader@example.com", "re_test", transport=_resend_transport(sent))
    )

    assert len(sent) == 2
    for request, _ in sent:
        assert (request.method, str(request.url)) == ("POST", "https://api.resend.com/emails")
        assert request.headers["authorization"] == "Bearer re_test"
    by_subject = {payload["subject"]: payload for _, payload in sent}
    welcome = by_subject["Welcome to Conduence!"]
    assert (welcome["from"], welcome["to"], welcome["reply_to"]) == (
        "Sarthak <sarthakden@conduence.xyz>",
        "trader@example.com",
        "Conduence <contact@conduence.xyz>",
    )
    assert welcome["tags"] == [{"name": "category", "value": "waitlist-welcome"}]
    notice = by_subject["New Conduence waitlist signup"]
    assert (notice["from"], notice["to"], notice["reply_to"]) == (
        "Conduence <noreply@conduence.xyz>",
        ["anjalijha2k3@gmail.com", "dengresarthak2002@gmail.com"],
        "trader@example.com",
    )
    assert notice["tags"] == [{"name": "category", "value": "waitlist-notification"}]


def test_a_resend_refusal_raises_instead_of_counting_as_a_signup() -> None:
    import httpx

    sent: list[tuple[Any, dict[str, Any]]] = []
    transport = _resend_transport(sent, refuse_subject="New Conduence waitlist signup")

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(send_waitlist_emails("trader@example.com", "re_test", transport=transport))
    assert len(sent) == 2


def test_agent_access_review_token_binds_request_decision_and_expiry() -> None:
    request_id = "11111111-2222-3333-4444-555555555555"
    token = review_token(request_id, "approved", "secret", expires_at=200)
    assert verify_review_token(token, "secret", now=199) == (request_id, "approved")
    assert verify_review_token(token.replace("approved", "rejected"), "secret", now=199) is None
    assert verify_review_token(token, "secret", now=201) is None
    assert verify_review_token(token.rsplit(".", 1)[0] + ".é", "secret", now=199) is None


def test_agent_access_request_notifies_both_owners_with_review_links() -> None:
    sent: list[tuple[Any, dict[str, Any]]] = []
    row = {
        "request_id": "11111111-2222-3333-4444-555555555555",
        "email": "trader@example.com", "name": "Ada", "status": "pending",
    }
    asyncio.run(send_access_request_emails(
        row, "https://conduence.xyz", "secret", "re_test",
        transport=_resend_transport(sent),
    ))
    assert len(sent) == 2
    team = sent[0][1]
    assert team["from"] == "Conduence <noreply@conduence.xyz>"
    assert team["to"] == ["anjalijha2k3@gmail.com", "dengresarthak2002@gmail.com"]
    assert "Approve:" in team["text"] and "Reject:" in team["text"]
    assert sent[1][1]["to"] == "trader@example.com"


# ---------------------------------------------------------------------------
# Onboarding welcome — notify.welcome.
# ---------------------------------------------------------------------------

def test_the_onboarding_welcome_comes_from_sarthak_and_links_the_docs() -> None:
    sent: list[tuple[Any, dict[str, Any]]] = []

    welcome.send_welcome_email("trader@example.com", "re_test", transport=_resend_transport(sent))

    assert len(sent) == 1
    request, payload = sent[0]
    assert (request.method, str(request.url)) == ("POST", "https://api.resend.com/emails")
    assert request.headers["authorization"] == "Bearer re_test"
    assert (payload["from"], payload["to"], payload["subject"]) == (
        "Sarthak <sarthakden@conduence.xyz>",
        "trader@example.com",
        "Welcome to Conduence!",
    )
    assert payload["tags"] == [{"name": "category", "value": "onboarding-welcome"}]
    assert payload["text"].startswith("Hey,\n\nI'm Sarthak, building Conduence.\n\n")
    assert "Get started with the docs: https://conduence.xyz/docs" in payload["text"]
    assert payload["text"].endswith("Cheers,\nSarthak")
    assert 'href="https://conduence.xyz/docs"' in payload["html"]


def test_a_resend_refusal_of_the_welcome_raises() -> None:
    import httpx

    sent: list[tuple[Any, dict[str, Any]]] = []
    transport = _resend_transport(sent, refuse_subject="Welcome to Conduence!")

    with pytest.raises(httpx.HTTPStatusError):
        welcome.send_welcome_email("trader@example.com", "re_test", transport=transport)


def test_the_welcome_is_skipped_without_an_address_or_a_resend_key(monkeypatch) -> None:
    import threading

    started: list[tuple] = []
    monkeypatch.setattr(welcome, "_send_logged", lambda *args: started.append(args))

    welcome.welcome_new_user("u1", None)
    welcome.welcome_new_user("u1", "trader@example.com")  # conftest blanks RESEND_API_KEY
    assert started == []

    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    welcome.welcome_new_user("u1", None)
    assert started == []
    welcome.welcome_new_user("u1", "trader@example.com")
    for thread in threading.enumerate():
        if thread.name == "welcome-email":
            thread.join(timeout=5)
    assert started == [("u1", "trader@example.com", "re_test")]
