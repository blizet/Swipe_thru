"""Telegram update handling: commands, buttons, and the query surface.

Two layers, deliberately split:

* :func:`plan_replies` — pure decision: one Telegram update dict plus an
  injected :class:`BotReader` / link store → the list of :class:`BotReply` to
  send. Tests drive this with scripted fakes; no socket, no clock of its own
  (``format_age`` takes the injected now).
* :func:`handle_update` / :func:`schedule_update` — the thin I/O shell the
  webhook route calls: resolve real stores, plan, deliver, log. Swallows
  everything; Telegram retries a webhook only on a non-2xx, and the route
  answers 200 before this runs, so a failure here is a missed reply, never a
  retry storm.

The bot is read-only: no command places, modifies, or closes anything. The
only mutations are link/unlink of the chat itself.
"""
from __future__ import annotations

import asyncio
import logging
import math
import threading
from dataclasses import dataclass
from typing import Any, Protocol

from core.utc_clock import utc_now
from notify import config, formatting
from notify.client import TelegramClient, get_client
from notify.links import LinkStore, get_link_store

logger = logging.getLogger(__name__)

POSITIONS_PAGE_SIZE = 4
ACTIVITY_PAGE_SIZE = 10
LIST_PAGE_SIZE = 10
EVENT_WINDOW = 30
BUTTON_TITLE_LIMIT = 26
CHIP_LABEL_LIMIT = 20
#: Telegram rejects callback_data over 64 bytes; the button is dropped, not
#: the message, when a uuid + cursor would cross it.
CALLBACK_DATA_LIMIT = 64

#: Agent views are switched off in Telegram for now. Their builders stay
#: below, so turning one back on is deleting it from these sets. A disabled
#: command is answered like unknown text; a disabled button like a stale one.
DISABLED_COMMANDS = frozenset({"positions", "pnl", "agents"})
DISABLED_CALLBACKS = frozenset({"positions", "detail", "agent"})
COMING_SOON: frozenset[str] = frozenset()


@dataclass
class BotReply:
    chat_id: int
    text: str
    parse_mode: str = "HTML"
    reply_markup: dict[str, Any] | None = None
    # Set on callback_query updates: answered first, then the originating
    # message is edited in place instead of posting a new one.
    callback_query_id: str = ""
    edit_message_id: int | None = None


class BotReader(Protocol):
    """The query seam. The real implementation reads the same stores the web
    UI reads; tests substitute a scripted fake."""

    def list_agents(self, user_id: str) -> list[dict[str, Any]]:
        """[{agent_id, name, trading_mode, open_positions, realized}]"""

    def list_triggers(self, user_id: str) -> list[dict[str, Any]]:
        """[{trigger_id, name}] — the owner's saved triggers."""

    def open_positions(self, user_id: str, *, agent_id: str = "") -> list[dict[str, Any]]:
        """Open position rows (SimulatedPosition dicts) + agent_name/trading_mode."""

    def realized_summaries(self, user_id: str) -> list[dict[str, Any]]:
        """[{name, realized}] per agent."""

    def recent_activity(
        self,
        user_id: str,
        *,
        limit: int = ACTIVITY_PAGE_SIZE,
        before: str = "",
        event_types: tuple[str, ...] = (),
        trigger_id: str = "",
    ) -> list[dict[str, Any]]:
        """position_activity rows, newest first, optionally filtered by event
        type and by trigger."""


class StoreReader:
    """Production reader over AgentRegistry + position_activity."""

    def list_agents(self, user_id: str) -> list[dict[str, Any]]:
        from agents.store import AgentRegistry

        registry = AgentRegistry(user_id)
        out: list[dict[str, Any]] = []
        for agent in registry.list_agents():
            agent_id = str(getattr(agent, "agent_id", "") or "")
            try:
                open_rows = registry.list_simulated_positions(
                    agent_id=agent_id, status="open"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("telegram reader positions failed: %s", exc)
                open_rows = []
            try:
                realized = registry.realized_summary(agent_id=agent_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("telegram reader summary failed: %s", exc)
                realized = {}
            out.append(
                {
                    "agent_id": agent_id,
                    "name": str(getattr(agent, "name", "") or ""),
                    "trading_mode": str(getattr(agent, "trading_mode", "") or "paper"),
                    "open_positions": len(open_rows),
                    "realized": realized,
                }
            )
        return out

    def open_positions(self, user_id: str, *, agent_id: str = "") -> list[dict[str, Any]]:
        from agents.store import AgentRegistry

        registry = AgentRegistry(user_id)
        rows = registry.list_simulated_positions(agent_id=agent_id, status="open")
        agents = {
            str(getattr(a, "agent_id", "") or ""): a for a in registry.list_agents()
        }
        out: list[dict[str, Any]] = []
        for position in rows:
            row = position.to_dict()
            agent = agents.get(str(position.agent_id or ""))
            row["agent_name"] = str(getattr(agent, "name", "") or "") if agent else ""
            row["trading_mode"] = (
                str(getattr(agent, "trading_mode", "") or "paper") if agent else "paper"
            )
            out.append(row)
        out.sort(key=lambda r: int(r.get("entry_at") or 0), reverse=True)
        return out

    def realized_summaries(self, user_id: str) -> list[dict[str, Any]]:
        from agents.store import AgentRegistry

        registry = AgentRegistry(user_id)
        out: list[dict[str, Any]] = []
        for agent in registry.list_agents():
            agent_id = str(getattr(agent, "agent_id", "") or "")
            try:
                realized = registry.realized_summary(agent_id=agent_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("telegram reader summary failed: %s", exc)
                realized = {}
            out.append({"name": str(getattr(agent, "name", "") or ""), "realized": realized})
        return out

    def list_triggers(self, user_id: str) -> list[dict[str, Any]]:
        from triggers.store import list_user_triggers

        return [
            {
                "trigger_id": str(getattr(link, "trigger_id", "") or ""),
                "name": str(getattr(link, "name", "") or ""),
            }
            for link in list_user_triggers(user_id)
        ]

    def recent_activity(
        self,
        user_id: str,
        *,
        limit: int = ACTIVITY_PAGE_SIZE,
        before: str = "",
        event_types: tuple[str, ...] = (),
        trigger_id: str = "",
    ) -> list[dict[str, Any]]:
        from notify.activity import get_activity_store

        return get_activity_store().list_recent(
            user_id,
            limit=limit,
            before=before,
            event_types=event_types,
            trigger_id=trigger_id,
        )


# ---------------------------------------------------------------------------
# Pure planning.
# ---------------------------------------------------------------------------

def plan_replies(
    update: dict[str, Any],
    *,
    reader: BotReader | None = None,
    links: LinkStore | None = None,
    username: str = "",
    now: Any = None,
) -> list[BotReply]:
    """One Telegram update → replies to deliver. Never raises: a reader or
    store failure degrades to an apology, because the alternative is an
    unanswered button press."""
    callback = update.get("callback_query") if isinstance(update.get("callback_query"), dict) else None
    if callback is not None:
        return _plan_callback(callback, reader=reader, links=links, username=username, now=now)
    message = update.get("message") if isinstance(update.get("message"), dict) else None
    if message is None:
        return []
    chat_id = _chat_id(message)
    if chat_id is None:
        return []
    text = str(message.get("text") or "")
    if not text.strip():
        return []
    command, argument = formatting.parse_command(text)
    return _plan_command(
        command,
        argument,
        chat_id=chat_id,
        reader=reader,
        links=links,
        username=username,
        now=now,
    )


def _plan_callback(
    callback: dict[str, Any],
    *,
    reader: BotReader | None,
    links: LinkStore | None,
    username: str,
    now: Any,
) -> list[BotReply]:
    callback_id = str(callback.get("id") or "")
    message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
    chat_id = _chat_id(message)
    message_id = message.get("message_id")
    if chat_id is None:
        return []
    intent = formatting.parse_callback(callback.get("data"))
    base = {
        "chat_id": chat_id,
        "callback_query_id": callback_id,
        "edit_message_id": int(message_id) if message_id is not None else None,
    }
    link_store = links or get_link_store()
    user_id = _user_for_chat(link_store, chat_id)
    if user_id is None:
        return [
            BotReply(
                text=formatting.unlinked_instructions(username), **base
            )
        ]
    if intent is None:
        return [BotReply(text="That button is no longer valid.", **base)]
    if intent["cmd"] == "noop":
        return [BotReply(chat_id=chat_id, text="", callback_query_id=callback_id)]
    if intent["cmd"] in DISABLED_CALLBACKS:
        return [BotReply(text="That button is no longer valid.", **base)]
    if intent["cmd"] in COMING_SOON:
        return [BotReply(text=formatting.COMING_SOON_TEXT, **base)]
    query = reader or StoreReader()
    try:
        if intent["cmd"] == "positions":
            reply = _positions_reply(
                query, user_id, intent.get("agent") or "all", int(intent.get("page") or 0)
            )
            return [BotReply(**{**base, **reply})]
        if intent["cmd"] == "agent":
            reply = _positions_reply(query, user_id, str(intent.get("agent_id") or "all"), 0)
            return [BotReply(**{**base, **reply})]
        if intent["cmd"] == "detail":
            reply = _detail_reply(
                query,
                user_id,
                str(intent.get("position_id") or ""),
                str(intent.get("agent") or "all"),
                int(intent.get("page") or 0),
            )
            return [BotReply(**{**base, **reply})]
        if intent["cmd"] == "activity":
            reply = _events_reply(
                query,
                user_id,
                screen=formatting.MENU_ACTIVITY,
                before=str(intent.get("cursor") or ""),
                now=now,
                username=username,
            )
            return [BotReply(**{**base, **reply})]
        if intent["cmd"] == "trigger_picker":
            return [BotReply(**{**base, **_trigger_picker_reply(query, user_id)})]
        if intent["cmd"] == "triggers":
            trigger = str(intent.get("trigger") or "all")
            reply = _events_reply(
                query,
                user_id,
                screen=formatting.MENU_TRIGGERS,
                trigger_id="" if trigger == "all" else trigger,
                before=str(intent.get("before") or ""),
                now=now,
                username=username,
            )
            return [BotReply(**{**base, **reply})]
        if intent["cmd"] == "trades":
            reply = _trades_reply(
                query,
                user_id,
                str(intent.get("agent") or "all"),
                str(intent.get("before") or ""),
                now=now,
            )
            return [BotReply(**{**base, **reply})]
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram callback planning failed: %s", exc)
        return [BotReply(text="Could not load that view. Try again.", **base)]
    return [BotReply(text="Unknown action.", **base)]


def _plan_command(
    command: str,
    argument: str,
    *,
    chat_id: int,
    reader: BotReader | None,
    links: LinkStore | None,
    username: str,
    now: Any,
) -> list[BotReply]:
    link_store = links or get_link_store()
    if command in DISABLED_COMMANDS:
        command = ""  # answered like unknown text: the fallback and a fresh menu
    trigger_id = ""
    if command == "start" and argument.startswith(formatting.TRIGGER_START_PREFIX):
        # A tapped trigger name (formatting.trigger_deeplink), not a link code.
        trigger_id = argument[len(formatting.TRIGGER_START_PREFIX) :]

    if command == "start" and not trigger_id:
        if argument:
            return _plan_start_with_code(argument, chat_id=chat_id, links=link_store)
        user_id = _user_for_chat(link_store, chat_id)
        if user_id is None:
            return [
                BotReply(
                    chat_id=chat_id,
                    text=formatting.unlinked_instructions(username),
                )
            ]
        return [
            BotReply(
                chat_id=chat_id,
                text=formatting.welcome_message(),
                reply_markup=formatting.MAIN_MENU_KEYBOARD,
            )
        ]

    if command == "help":
        return [
            BotReply(
                chat_id=chat_id,
                text=formatting.HELP_TEXT,
                reply_markup=formatting.MAIN_MENU_KEYBOARD,
            )
        ]

    if command in COMING_SOON:
        return [
            BotReply(
                chat_id=chat_id,
                text=formatting.COMING_SOON_TEXT,
                reply_markup=formatting.MAIN_MENU_KEYBOARD,
            )
        ]

    if command == "unlink":
        try:
            removed = link_store.unlink_chat(chat_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("telegram unlink failed chat=%s: %s", chat_id, exc)
            return [BotReply(chat_id=chat_id, text="Unlink failed. Try again later.")]
        text = (
            "This chat is no longer linked. You will stop receiving Conduence notifications."
            if removed
            else "This chat was not linked."
        )
        return [BotReply(chat_id=chat_id, text=text)]

    user_id = _user_for_chat(link_store, chat_id)
    if user_id is None:
        return [
            BotReply(
                chat_id=chat_id,
                text=formatting.unlinked_instructions(username),
            )
        ]

    query = reader or StoreReader()
    try:
        if trigger_id:
            reply = _events_reply(
                query,
                user_id,
                screen=formatting.MENU_TRIGGERS,
                trigger_id=trigger_id,
                now=now,
                username=username,
            )
            return [BotReply(chat_id=chat_id, **reply)]
        if command == "activity":
            reply = _events_reply(
                query, user_id, screen=formatting.MENU_ACTIVITY, now=now, username=username
            )
            return [BotReply(chat_id=chat_id, **reply)]
        if command == "triggers":
            return [BotReply(chat_id=chat_id, **_trigger_picker_reply(query, user_id))]
        if command == "trades":
            reply = _trades_reply(query, user_id, "all", "", now=now)
            return [BotReply(chat_id=chat_id, **reply)]
        if command == "positions":
            reply = _positions_reply(query, user_id, "all", 0)
            return [BotReply(chat_id=chat_id, **reply)]
        if command == "agents":
            reply = _agents_reply(query, user_id)
            return [BotReply(chat_id=chat_id, **reply)]
        if command == "pnl":
            summaries = query.realized_summaries(user_id)
            return [BotReply(chat_id=chat_id, text=formatting.format_pnl_message(summaries))]
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram command planning failed: %s", exc)
        return [BotReply(chat_id=chat_id, text="Could not load that view. Try again later.")]

    return [
        BotReply(
            chat_id=chat_id,
            text=(
                "Use the menu below, or tap "
                f"{formatting.MENU_HELP} for every command."
            ),
            reply_markup=formatting.MAIN_MENU_KEYBOARD,
        )
    ]


def _plan_start_with_code(
    code: str, *, chat_id: int, links: LinkStore
) -> list[BotReply]:
    from core.utc_clock import format_utc_timestamp

    try:
        user_id = links.redeem_code(code, chat_id, now_iso=format_utc_timestamp())
        if user_id:
            links.link(chat_id, user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram link redeem failed chat=%s: %s", chat_id, exc)
        return [BotReply(chat_id=chat_id, text="Linking failed. Try again from the app.")]
    if not user_id:
        return [
            BotReply(
                chat_id=chat_id,
                text=(
                    "That link code is invalid, expired, or already used. Generate a "
                    "fresh one from Settings \u2192 Notifications in the Conduence app."
                ),
            )
        ]
    return [
        BotReply(
            chat_id=chat_id,
            text=formatting.welcome_message(),
            reply_markup=formatting.MAIN_MENU_KEYBOARD,
        )
    ]


# ---------------------------------------------------------------------------
# View builders — pure given the reader.
# ---------------------------------------------------------------------------

def _positions_reply(
    reader: BotReader, user_id: str, agent: str, page: int
) -> dict[str, Any]:
    agent_filter = "" if agent in {"", "all"} else agent
    rows = reader.open_positions(user_id, agent_id=agent_filter)
    agents = reader.list_agents(user_id)
    total_pages = max(1, math.ceil(len(rows) / POSITIONS_PAGE_SIZE))
    page = min(max(0, page), total_pages - 1)
    chunk = rows[page * POSITIONS_PAGE_SIZE : (page + 1) * POSITIONS_PAGE_SIZE]

    header = formatting.positions_header(rows)
    if agent_filter:
        name = next(
            (str(a.get("name") or "") for a in agents if str(a.get("agent_id")) == agent_filter),
            agent_filter,
        )
        header = f"{header}\nAgent: {formatting.escape_html(name)}"

    lines = [header]
    keyboard: list[list[dict[str, Any]]] = []
    if len(agents) > 1:
        chips = [{"text": "All", "callback_data": formatting.positions_callback("all", 0)}]
        for agent_row in agents:
            agent_id = str(agent_row.get("agent_id") or "")
            label = formatting.truncate(agent_row.get("name") or agent_id, 20)
            chips.append(
                {
                    "text": label,
                    "callback_data": formatting.positions_callback(agent_id, 0),
                }
            )
        keyboard.append(chips)

    for index, row in enumerate(chunk):
        position_id = str(row.get("position_id") or "")
        number = page * POSITIONS_PAGE_SIZE + index + 1
        lines.append(f"{number}. {formatting.format_position_line(row)}")
        keyboard.append(
            [
                {
                    "text": formatting.truncate(
                        f"{number}. {row.get('title') or 'Position'}", BUTTON_TITLE_LIMIT
                    ),
                    "callback_data": formatting.detail_callback(
                        position_id, agent or "all", page
                    ),
                }
            ]
        )

    if total_pages > 1:
        nav: list[dict[str, Any]] = []
        if page > 0:
            nav.append(
                {
                    "text": "\u00ab Prev",
                    "callback_data": formatting.positions_callback(agent or "all", page - 1),
                }
            )
        nav.append({"text": f"{page + 1}/{total_pages}", "callback_data": "noop"})
        if page < total_pages - 1:
            nav.append(
                {
                    "text": "Next \u00bb",
                    "callback_data": formatting.positions_callback(agent or "all", page + 1),
                }
            )
        keyboard.append(nav)

    return {
        "text": "\n".join(lines),
        "reply_markup": {"inline_keyboard": keyboard} if keyboard else None,
    }


def _detail_reply(
    reader: BotReader, user_id: str, position_id: str, agent: str, page: int
) -> dict[str, Any]:
    agent_filter = "" if agent in {"", "all"} else agent
    rows = reader.open_positions(user_id, agent_id=agent_filter)
    row = next(
        (r for r in rows if str(r.get("position_id") or "") == position_id),
        None,
    )
    back = {
        "inline_keyboard": [
            [
                {
                    "text": "\u00ab Back to positions",
                    "callback_data": formatting.positions_callback(agent or "all", page),
                }
            ]
        ]
    }
    if row is None:
        return {
            "text": "That position is no longer open (it may have just closed).",
            "reply_markup": back,
        }
    return {"text": formatting.format_position_card(row), "reply_markup": back}


def _older_button(callback_data: str) -> dict[str, Any] | None:
    """``Older »`` button, or None when Telegram's 64-byte callback-data
    limit would refuse it — the view degrades to no button, never a failed
    send."""
    if not callback_data or len(callback_data.encode("utf-8")) > CALLBACK_DATA_LIMIT:
        return None
    return {"text": "Older \u00bb", "callback_data": callback_data}


def _trigger_picker_reply(reader: BotReader, user_id: str) -> dict[str, Any]:
    """The Triggers screen: a choice, not a feed. "All triggers" opens the
    latest events across every trigger; each saved trigger's button opens
    only that trigger's events. A button whose callback would cross
    Telegram's 64-byte limit is left out rather than failing the send."""
    triggers = reader.list_triggers(user_id)
    keyboard: list[list[dict[str, Any]]] = [
        [{"text": "All triggers", "callback_data": formatting.triggers_callback("all")}]
    ]
    for trigger in triggers:
        data = formatting.triggers_callback(str(trigger.get("trigger_id") or ""))
        if not trigger.get("trigger_id") or len(data.encode("utf-8")) > CALLBACK_DATA_LIMIT:
            continue
        label = formatting.truncate(
            formatting.trigger_display_name(trigger.get("name")), BUTTON_TITLE_LIMIT
        )
        keyboard.append([{"text": label, "callback_data": data}])
    subtitle = (
        "Choose which events to show."
        if triggers
        else "No saved triggers yet. Create one in the Conduence app."
    )
    return {
        "text": formatting.screen_title(formatting.MENU_TRIGGERS, subtitle),
        "reply_markup": {"inline_keyboard": keyboard},
    }


def _events_reply(
    reader: BotReader,
    user_id: str,
    *,
    screen: str,
    trigger_id: str = "",
    before: str = "",
    now: Any,
    username: str = "",
) -> dict[str, Any]:
    """The Activity screen and the Triggers picker's "All triggers" choice —
    the same 10 latest trigger firings, each card naming its trigger as a
    tap target — or, with ``trigger_id``, every firing of that one trigger,
    10 per page. Every Triggers view leads back to the picker.

    One store read, filtered by type and trigger in the store. The 11th row
    is only the Older probe, so the button exists exactly when older events
    do. Rows are scoped to ``user_id``, so a deep link to someone else's
    trigger finds nothing.
    """
    rows = reader.recent_activity(
        user_id,
        limit=LIST_PAGE_SIZE + 1,
        before=before,
        event_types=("triggered",),
        trigger_id=trigger_id,
    )
    page = rows[:LIST_PAGE_SIZE]
    if trigger_id:
        name = next(
            (
                str(t.get("name") or "")
                for t in reader.list_triggers(user_id)
                if str(t.get("trigger_id") or "") == trigger_id
            ),
            "",
        )
        header = formatting.screen_title(
            formatting.trigger_display_name(name), "All events, newest first."
        )
        empty = "No events for this trigger yet."
    else:
        header = formatting.screen_title(
            screen, "Older events." if before else f"Latest {LIST_PAGE_SIZE} events."
        )
        empty = "No events yet — trigger firings appear here as they arrive."
    if not page:
        body = f"<i>{'No older events.' if before else empty}</i>"
    else:
        instant = now or utc_now()
        body = "\n\n".join(
            formatting.format_event_card(
                row,
                number=index + 1,
                age=formatting.format_age(row.get("created_at"), now=instant),
                bot_username=username,
                show_trigger=not trigger_id,
            )
            for index, row in enumerate(page)
        )
    nav: list[dict[str, Any]] = []
    oldest = str(page[-1].get("created_at") or "") if page else ""
    if len(rows) > LIST_PAGE_SIZE and oldest:
        if trigger_id:
            data = formatting.triggers_callback(trigger_id, oldest)
        elif screen == formatting.MENU_ACTIVITY:
            data = formatting.activity_callback(oldest)
        else:
            data = formatting.triggers_callback("all", oldest)
        older = _older_button(data)
        if older:
            nav.append(older)
    if trigger_id or screen == formatting.MENU_TRIGGERS:
        nav.append(
            {"text": "\u00ab Triggers", "callback_data": formatting.trigger_picker_callback()}
        )
    return {
        "text": f"{header}\n\n{body}",
        "reply_markup": {"inline_keyboard": [nav]} if nav else None,
    }


def _trades_reply(
    reader: BotReader, user_id: str, agent: str, before: str, *, now: Any
) -> dict[str, Any]:
    """The Trades view: the 10 latest agent buy/sell proposals."""
    agent_filter = "" if agent in {"", "all"} else agent
    window = reader.recent_activity(
        user_id,
        limit=EVENT_WINDOW,
        before=before,
        event_types=("suggested_buy", "suggested_sell"),
    )
    rows = [
        r
        for r in window
        if not agent_filter or str(r.get("agent_id") or "") == agent_filter
    ]
    agents = reader.list_agents(user_id)
    subtitle = "Latest agent trade proposals."
    if agent_filter:
        subtitle = next(
            (
                str(a.get("name") or "")
                for a in agents
                if str(a.get("agent_id") or "") == agent_filter
            ),
            agent_filter,
        )
    if not rows:
        if before:
            lines = [formatting.screen_title("Trades", "No older events.")]
        else:
            lines = [
                formatting.screen_title("Trades", subtitle),
                "",
                "<i>Agent buy and sell proposals appear here.</i>",
            ]
    else:
        lines = [formatting.screen_title("Trades", subtitle)]
        instant = now or utc_now()
        for row in rows[:LIST_PAGE_SIZE]:
            age = formatting.format_age(row.get("created_at"), now=instant)
            lines.append(formatting.format_activity_line(row, age=age))
    keyboard: list[list[dict[str, Any]]] = []
    if len(agents) > 1:
        chips = [{"text": "All", "callback_data": formatting.trades_callback("all")}]
        for agent_row in agents:
            agent_id = str(agent_row.get("agent_id") or "")
            label = formatting.truncate(agent_row.get("name") or agent_id, CHIP_LABEL_LIMIT)
            chips.append(
                {"text": label, "callback_data": formatting.trades_callback(agent_id)}
            )
        keyboard.append(chips)
    if len(rows) > LIST_PAGE_SIZE:
        oldest = str(rows[LIST_PAGE_SIZE - 1].get("created_at") or "")
        older = _older_button(formatting.trades_callback(agent_filter or "all", oldest))
        if older:
            keyboard.append([older])
    return {
        "text": "\n".join(lines),
        "reply_markup": {"inline_keyboard": keyboard} if keyboard else None,
    }


def _agents_reply(reader: BotReader, user_id: str) -> dict[str, Any]:
    agents = reader.list_agents(user_id)
    keyboard: list[list[dict[str, Any]]] = []
    for agent in agents:
        agent_id = str(agent.get("agent_id") or "")
        label = formatting.truncate(agent.get("name") or agent_id, BUTTON_TITLE_LIMIT)
        keyboard.append([{"text": label, "callback_data": formatting.agent_callback(agent_id)}])
    return {
        "text": formatting.format_agents_message(agents),
        "reply_markup": {"inline_keyboard": keyboard} if keyboard else None,
    }


# ---------------------------------------------------------------------------
# I/O shell.
# ---------------------------------------------------------------------------

def _chat_id(message: dict[str, Any]) -> int | None:
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else None
    raw = (chat or {}).get("id")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _user_for_chat(links: LinkStore, chat_id: int) -> str | None:
    try:
        return links.user_for_chat(chat_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram link lookup failed chat=%s: %s", chat_id, exc)
        return None


def deliver_replies(
    replies: list[BotReply], *, client: TelegramClient | None = None
) -> None:
    tg = client if client is not None else get_client()
    if tg is None:
        return
    for reply in replies:
        try:
            if reply.callback_query_id:
                tg.answer_callback_query(reply.callback_query_id)
            if not reply.text:
                continue
            if reply.edit_message_id is not None:
                envelope = tg.edit_message_text(
                    reply.chat_id,
                    reply.edit_message_id,
                    reply.text,
                    parse_mode=reply.parse_mode,
                    reply_markup=reply.reply_markup,
                )
            else:
                envelope = tg.send_message(
                    reply.chat_id,
                    reply.text,
                    parse_mode=reply.parse_mode,
                    reply_markup=reply.reply_markup,
                )
            if not envelope.get("ok"):
                logger.warning(
                    "telegram reply rejected chat=%s: %s",
                    reply.chat_id,
                    str(envelope.get("description") or "")[:200],
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("telegram reply failed chat=%s: %s", reply.chat_id, exc)


def handle_update(update: dict[str, Any]) -> None:
    """Blocking plan + deliver. Called detached from the webhook route."""
    try:
        replies = plan_replies(update, username=config.bot_username())
        deliver_replies(replies)
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram update handling failed: %s", exc)


def schedule_update(update: dict[str, Any]) -> None:
    if not config.enabled():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        threading.Thread(
            target=handle_update, args=(update,), name="telegram-update", daemon=True
        ).start()
        return
    loop.create_task(asyncio.to_thread(handle_update, update))
