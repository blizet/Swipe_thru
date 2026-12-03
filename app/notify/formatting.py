"""Pure Telegram message construction and update parsing.

No I/O, no clock, no stores: every function here maps plain dicts (position
rows, ``position_activity`` rows, Telegram updates) to message text or reply
plans. Telegram renders a small HTML subset (``b``, ``i``, ``a``, ``code``),
so titles are escaped and prices are pre-formatted here rather than in the
senders. Prices are binary-market probabilities: stored 0..1, displayed in
cents; PnL is USD with an explicit sign.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from vendors.polymarket.urls import repair_polymarket_url

TITLE_LIMIT = 60
THESIS_LIMIT = 160

MENU_ACTIVITY = "Activity"
MENU_AGENTS = "Agents"
MENU_TRIGGERS = "Triggers"
MENU_TRADES = "Trades"
MENU_POSITIONS = "Positions"
MENU_PNL = "PnL"
MENU_HELP = "Help"

MAIN_MENU_KEYBOARD: dict[str, Any] = {
    "keyboard": [
        [{"text": MENU_ACTIVITY}, {"text": MENU_TRIGGERS}],
        [{"text": MENU_TRADES}, {"text": MENU_HELP}],
    ],
    "resize_keyboard": True,
}

#: Every command the bot answers, in the order Help lists them.
HELP_COMMANDS: tuple[tuple[str, str], ...] = (
    ("activity", "latest 10 events"),
    ("triggers", "pick all triggers or one, then see its events"),
    ("trades", "latest agent buy and sell proposals"),
    ("start", "show the menu again"),
    ("unlink", "disconnect this chat"),
    ("help", "this list"),
)

COMING_SOON_TEXT = "This feature is coming soon."

#: First line of every received-event push.
EVENT_RECEIVED_HEADER = "\U0001f514 Event Received"

#: ``/start`` payload prefix that opens one trigger's events. Link codes are
#: 8 characters from an alphabet without ``_``, so the two never collide.
TRIGGER_START_PREFIX = "t_"
#: Telegram start payloads: at most 64 of ``A-Za-z0-9_-``, prefix included.
_START_PAYLOAD = re.compile(r"[A-Za-z0-9_-]{1,64}")

#: Card rows: a monospace label column padded to one width, so values line
#: up and indent the same on every screen and push.
FIELD_INDENT = "   "
FIELD_WIDTH = 8

WELCOME_BODY = "\n".join(
    [
        "Conduence will message you here whenever one of your triggers catches "
        "something: a market move, a headline, a signal you asked it to watch.",
        "",
        "\U0001f514 <b>Live alerts:</b> every trigger firing is sent here as it happens",
        "\U0001f4dc <b>Activity:</b> your latest events, newest first",
        "\U0001f3af <b>Triggers:</b> pick all triggers or one, and see its history",
        "\U0001f4c8 <b>Trades:</b> agent buy and sell proposals",
        "",
        "Tap a button below to start, or send /help for every command.",
    ]
)


def escape_html(text: Any) -> str:
    raw = str(text or "")
    return raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def screen_title(title: str, subtitle: str = "") -> str:
    """Editorial screen header: bold title, optional muted subtitle."""
    lines = [f"<b>{escape_html(title)}</b>"]
    if subtitle.strip():
        lines.append(f"<i>{escape_html(subtitle.strip())}</i>")
    return "\n".join(lines)


def _field(label: str, value: str, *, width: int = FIELD_WIDTH) -> str:
    """One aligned row. ``value`` is already-escaped HTML."""
    return f"<code>{FIELD_INDENT}{label:<{width}} </code> {value}"


def welcome_message() -> str:
    """Primary welcome after link or /start when already connected."""
    return "\n".join(
        ["<b>\U0001f44b Hi, You are connected.</b>", "<b>Welcome to Conduence!!</b>", "", WELCOME_BODY]
    )


HELP_TEXT = (
    screen_title("Conduence", "A quiet command center inside Telegram.")
    + "\n\n<b>Commands</b>\n"
    + "\n".join(
        _field(f"/{name}", what, width=max(len(n) for n, _ in HELP_COMMANDS) + 1)
        for name, what in HELP_COMMANDS
    )
    + "\n\n<i>Push alerts arrive automatically. Manage them in the Conduence app "
    "under Settings \u2192 Notifications.</i>"
)


def truncate(text: Any, limit: int) -> str:
    raw = str(text or "").strip()
    if len(raw) <= limit:
        return raw
    return raw[: max(0, limit - 1)].rstrip() + "\u2026"


def format_cents(price: Any) -> str:
    """Probability 0..1 → cents. ``0.435`` → ``43.5¢``; ``0.43`` → ``43¢``."""
    try:
        value = float(price)
    except (TypeError, ValueError):
        return "?"
    cents = round(value * 100.0, 1)
    if cents == int(cents):
        return f"{int(cents)}\u00a2"
    return f"{cents}\u00a2"


def format_usd(value: Any) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "?"
    text = f"${abs(amount):,.2f}"
    if text.endswith(".00"):
        text = text[:-3]
    return f"-{text}" if amount < 0 else text


def format_signed_usd(value: Any) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "?"
    sign = "+" if amount >= 0 else "-"
    return f"{sign}{format_usd(abs(amount))}"


def format_signed_pct(value: Any) -> str:
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return "?"
    sign = "+" if pct >= 0 else "-"
    return f"{sign}{abs(pct):.1f}%"


def _linked_title(row: dict[str, Any], limit: int) -> str:
    """Escaped title, hyperlinked to ``market_url`` when the row carries one."""
    title = escape_html(truncate(row.get("title") or row.get("question"), limit))
    url = repair_polymarket_url(str(row.get("market_url") or "").strip())
    if url.startswith("http") and title:
        return f'<a href="{escape_html(url)}">{title}</a>'
    return title


def _title_link(row: dict[str, Any]) -> str:
    return _linked_title(row, TITLE_LIMIT) or "Untitled market"


def _mode(row: dict[str, Any]) -> str:
    mode = str(row.get("trading_mode") or "").strip().lower()
    return mode if mode in {"paper", "live"} else "paper"


def _agent(row: dict[str, Any]) -> str:
    return escape_html(str(row.get("agent_name") or "Agent"))


def summarize_exit_plan(exit_plan: Any) -> str:
    """``[{type, threshold}, ...]`` → ``TP 78¢ · SL 30¢``.

    Thresholds are side-relative probabilities (see
    ``trading.simulation.default_exit_plan``). An empty plan is a real answer
    — the agent rides to resolution — and is named as such rather than blank.
    """
    if not isinstance(exit_plan, list) or not exit_plan:
        return ""
    parts: list[str] = []
    for item in exit_plan:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").strip().lower()
        threshold = item.get("threshold")
        if kind == "take_profit" and threshold is not None:
            parts.append(f"TP {format_cents(threshold)}")
        elif kind == "stop_loss" and threshold is not None:
            parts.append(f"SL {format_cents(threshold)}")
    return " \u00b7 ".join(parts)


def unrealized_pnl(row: dict[str, Any]) -> tuple[float, float] | None:
    """Display-only (usd, pct) from the last mark. ``None`` when unpriceable.

    Same side-relative arithmetic as ``contracts.markets.simulate_pnl``:
    ``entry_price``/``last_mark_price`` are YES prices, a NO position enters at
    ``1 - entry`` and exits at ``1 - mark``.
    """
    try:
        entry = float(row.get("entry_price"))
        mark = float(row.get("last_mark_price"))
        stake = float(row.get("stake_usd") or 0.0)
    except (TypeError, ValueError):
        return None
    if entry <= 0 or stake <= 0 or mark < 0:
        return None
    side = str(row.get("side") or "yes").strip().lower()
    entry_side = max(1.0 - entry, 0.01) if side == "no" else entry
    exit_side = max(1.0 - mark, 0.0) if side == "no" else mark
    shares = stake / entry_side
    pnl_usd = shares * exit_side - stake
    return round(pnl_usd, 4), round((pnl_usd / stake) * 100.0, 2)


# ---------------------------------------------------------------------------
# Push notifications — one activity row → one concise message.
# ---------------------------------------------------------------------------

def _event_kicker(label: str, row: dict[str, Any], *, suffix: str = "") -> str:
    tail = f" {suffix}" if suffix else ""
    return f"<b>{escape_html(label)}</b>{tail} \u00b7 {_agent(row)} \u00b7 {_mode(row)}"


def format_opened(row: dict[str, Any]) -> str:
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    lines = [
        _event_kicker("OPEN", row),
        "",
        _title_link(row),
        "",
    ]
    side = str(row.get("side") or "yes").strip().upper() or "YES"
    stake = format_usd(row.get("stake_usd"))
    lines.append(f"{side} @ {format_cents(row.get('price'))} \u00b7 Stake {stake}")
    conviction = detail.get("conviction")
    if conviction is not None:
        try:
            lines.append(f"Conviction {round(float(conviction) * 100.0)}%")
        except (TypeError, ValueError):
            pass
    plan = str(detail.get("exit_plan") or "")
    lines.append(f"Exit plan: {plan}" if plan else "Exit plan: ride to resolution")
    target = str(detail.get("target_sell_order_id") or "")
    if target:
        lines.append("Take-profit sell order resting on the venue")
    return "\n".join(lines)


def format_closed(row: dict[str, Any]) -> str:
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    kind = str(detail.get("exit_kind") or "agent").strip() or "agent"
    header = _event_kicker("CLOSE", row, suffix=f"({escape_html(kind)})")
    lines = [header, "", _title_link(row), ""]
    entry = detail.get("entry_price")
    side = str(row.get("side") or "yes").strip().upper() or "YES"
    move = f"{side} {format_cents(entry)} \u2192 {format_cents(row.get('price'))}"
    pnl = row.get("pnl_usd")
    if pnl is not None:
        move += f" \u00b7 PnL <b>{format_signed_usd(pnl)}</b> ({format_signed_pct(row.get('pnl_pct'))})"
    lines.append(move)
    reason = str(detail.get("reason") or "").strip()
    if reason and reason != kind:
        lines.append(f"Reason: {escape_html(truncate(reason, 80))}")
    return "\n".join(lines)


def format_adjusted(row: dict[str, Any]) -> str:
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    lines = [
        _event_kicker("ADJUST", row),
        "",
        _title_link(row),
        "",
    ]
    old_plan = str(detail.get("old_exit_plan") or "").strip()
    new_plan = str(detail.get("new_exit_plan") or "").strip()
    if old_plan != new_plan:
        left = old_plan or "none"
        right = new_plan or "ride to resolution"
        lines.append(f"Exit plan: {left} \u2192 {right}")
    old_target = str(detail.get("old_target_sell_order_id") or "")
    new_target = str(detail.get("new_target_sell_order_id") or "")
    if old_target and new_target and old_target != new_target:
        lines.append("Take-profit order replaced on the venue")
    elif new_target and not old_target:
        lines.append("Take-profit order placed on the venue")
    elif old_target and not new_target:
        lines.append("Take-profit order cancelled on the venue")
    if len(lines) == 4:
        lines.append("Position revised")
    return "\n".join(lines)


def format_trade_proposal(row: dict[str, Any]) -> str:
    """One agent decision, explicitly presented as an unexecuted proposal."""
    event_type = str(row.get("event_type") or "")
    verb = "BUY" if event_type == "suggested_buy" else "SELL"
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    lines = [
        _event_kicker(f"SUGGESTED {verb}", row),
        "",
        _title_link(row),
        "",
    ]
    side = str(row.get("side") or "YES").strip().upper() or "YES"
    quote = row.get("price")
    summary = side
    if quote is not None:
        summary += f" at current market {format_cents(quote)}"
    stake = row.get("stake_usd")
    if stake is not None:
        size_label = "Intended stake" if verb == "BUY" else "Position"
        summary += f" · {size_label} {format_usd(stake)}"
    lines.append(summary)

    confidence = detail.get("confidence")
    if confidence is not None:
        try:
            lines.append(f"Confidence {round(float(confidence) * 100.0)}%")
        except (TypeError, ValueError):
            pass
    rationale = str(detail.get("reasoning_summary") or "").strip()
    if rationale:
        lines.append(f"<i>{escape_html(truncate(rationale, THESIS_LIMIT))}</i>")
    lines.append("Proposal only · execution may differ or fail")
    return "\n".join(lines)


def _source_host(url: str) -> str:
    host = url.split("://", 1)[-1].split("/", 1)[0]
    if host.lower().startswith("www."):
        host = host[4:]
    return host or url


def _source_link(detail: dict[str, Any]) -> str:
    """``Source: …`` anchor — the source name when the frame carries one,
    the host otherwise, plain text when there is a name but no URL, and
    empty (caller omits the line) when the frame carried neither."""
    source_url = str(detail.get("source_url") or "").strip()
    source_name = str(detail.get("source") or "").strip()
    if source_url.startswith(("http://", "https://")):
        label = escape_html(truncate(source_name or _source_host(source_url), 120))
        href = escape_html(source_url).replace('"', "&quot;")
        return f'<a href="{href}">{label}</a>'
    if source_name:
        return escape_html(truncate(source_name, 120))
    return ""


def trigger_deeplink(bot_username: str, trigger_id: str) -> str:
    """Tap target that opens one trigger's events (``/start t_<id>``), or
    ``""`` when there is no bot username or the id cannot ride in a start
    payload — the caller then prints the name as plain text."""
    payload = f"{TRIGGER_START_PREFIX}{str(trigger_id or '').strip()}"
    if not str(bot_username or "").strip() or payload == TRIGGER_START_PREFIX:
        return ""
    if not _START_PAYLOAD.fullmatch(payload):
        return ""
    return start_deeplink(bot_username, payload)


def trigger_display_name(name: Any) -> str:
    """A trigger's name as every screen and push shows it: in capitals.
    Plain text — callers escape it, after this, so ``&lt;`` never becomes
    the invalid ``&LT;``."""
    return truncate(name or "Trigger", TITLE_LIMIT).upper()


def _trigger_link(row: dict[str, Any], bot_username: str) -> str:
    name = f"<b>{escape_html(trigger_display_name(row.get('title')))}</b>"
    href = trigger_deeplink(bot_username, str(row.get("trigger_id") or ""))
    return f'<a href="{escape_html(href)}">{name}</a>' if href else name


def format_triggered(row: dict[str, Any], *, bot_username: str = "") -> str:
    """One received provider trigger → push alert. A fixed "Event Received"
    line leads, then the bold headline; the description follows when it adds
    something; then aligned Trigger / Source rows, Source left out when the
    frame did not carry it. Telegram has no font sizes, so bold is the only
    emphasis the headline can get."""
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    headline = str(detail.get("headline") or "").strip()
    summary = str(detail.get("summary") or "").strip()
    title = headline or (
        trigger_display_name(row.get("title")) if row.get("title") else "Trigger fired"
    )
    lines = [EVENT_RECEIVED_HEADER, "", f"<b>{escape_html(truncate(title, 1_500))}</b>"]
    if summary and summary != headline:
        lines.append(escape_html(truncate(summary, 1_500)))
    lines.extend(["", _field("Trigger", _trigger_link(row, bot_username))])
    source = _source_link(detail)
    if source:
        lines.append(_field("Source", source))
    return "\n".join(lines)


def format_event(row: dict[str, Any], *, bot_username: str = "") -> str:
    event_type = str(row.get("event_type") or "")
    if event_type == "execution_rejected":
        reason = (row.get("detail") or {}).get("error") or "Execution was refused"
        return f"{_agent(row)}: <b>Execution rejected</b>\n{escape_html(truncate(reason, 1600))}"
    if event_type == "opened":
        return format_opened(row)
    if event_type == "closed":
        return format_closed(row)
    if event_type == "adjusted":
        return format_adjusted(row)
    if event_type in {"suggested_buy", "suggested_sell"}:
        return format_trade_proposal(row)
    if event_type == "triggered":
        return format_triggered(row, bot_username=bot_username)
    return f"{_agent(row)}: {escape_html(event_type or 'update')}"


def digest_line(row: dict[str, Any]) -> str:
    event_type = str(row.get("event_type") or "")
    if event_type == "execution_rejected":
        return f"Execution rejected: {escape_html(truncate((row.get('detail') or {}).get('error'), 180))}"
    title = _linked_title(row, 44)
    if event_type == "opened":
        side = str(row.get("side") or "yes").strip().upper() or "YES"
        return (
            f"<b>Open</b> {title} \u00b7 {side} "
            f"{format_cents(row.get('price'))} \u00b7 {format_usd(row.get('stake_usd'))}"
        )
    if event_type == "closed":
        pnl = row.get("pnl_usd")
        tail = f" \u00b7 {format_signed_usd(pnl)}" if pnl is not None else ""
        return f"<b>Close</b> {title}{tail}"
    if event_type == "adjusted":
        return f"<b>Adjust</b> {title}"
    if event_type in {"suggested_buy", "suggested_sell"}:
        verb = "Buy" if event_type == "suggested_buy" else "Sell"
        side = str(row.get("side") or "YES").strip().upper() or "YES"
        return f"<b>Suggested {verb}</b> {title} · {side}"
    if event_type == "triggered":
        return f"<b>Event</b> {title}"
    return f"{escape_html(event_type or 'update')}: {title}"


def format_digest(rows: list[dict[str, Any]]) -> str:
    agent = _agent(rows[0]) if rows else "Agent"
    lines = [f"<b>{agent}</b> \u2014 {len(rows)} updates"]
    lines.extend(digest_line(row) for row in rows)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Bot query surface — /positions, /activity, /agents, /pnl.
# ---------------------------------------------------------------------------

def format_position_line(row: dict[str, Any]) -> str:
    side = str(row.get("side") or "yes").strip().upper() or "YES"
    parts = [
        escape_html(truncate(row.get("title"), TITLE_LIMIT)),
        f"{side} @ {format_cents(row.get('entry_price'))}",
        format_usd(row.get("stake_usd")),
    ]
    unrealized = unrealized_pnl(row)
    if unrealized is not None:
        parts.append(f"{format_signed_usd(unrealized[0])} ({format_signed_pct(unrealized[1])})")
    return " \u00b7 ".join(parts)


def format_position_card(row: dict[str, Any], *, agent_name: str = "") -> str:
    name = escape_html(agent_name or str(row.get("agent_name") or "Agent"))
    side = str(row.get("side") or "yes").strip().upper() or "YES"
    mode = str(row.get("trading_mode") or row.get("mode") or "").strip().lower()
    lines = [
        f"<b>{_title_link(row)}</b>",
        f"{name}" + (f" \u00b7 {mode}" if mode in {"paper", "live"} else ""),
        f"{side} @ {format_cents(row.get('entry_price'))} \u00b7 Stake {format_usd(row.get('stake_usd'))}",
    ]
    mark = row.get("last_mark_price")
    if mark is not None:
        line = f"Mark {format_cents(mark)}"
        unrealized = unrealized_pnl(row)
        if unrealized is not None:
            line += f" \u00b7 Unrealized {format_signed_usd(unrealized[0])} ({format_signed_pct(unrealized[1])})"
        lines.append(line)
    shares = row.get("shares")
    if shares:
        lines.append(f"Shares {float(shares):,.1f}")
    plan = summarize_exit_plan(row.get("exit_plan"))
    lines.append(f"Exit plan: {plan}" if plan else "Exit plan: ride to resolution")
    order_status = str(row.get("live_order_status") or "").strip()
    target = str(row.get("target_sell_order_id") or "").strip()
    if target:
        lines.append("Take-profit sell order resting on the venue")
    elif order_status:
        lines.append(f"Order status: {escape_html(order_status)}")
    thesis = str(row.get("entry_thesis") or "").strip()
    if thesis:
        lines.append(f"<i>{escape_html(truncate(thesis, THESIS_LIMIT))}</i>")
    return "\n".join(lines)


def format_activity_line(row: dict[str, Any], *, age: str = "") -> str:
    event_type = str(row.get("event_type") or "")
    if event_type == "execution_rejected":
        reason = str((row.get("detail") or {}).get("error") or "Execution refused")
        return f"Execution rejected: {escape_html(truncate(reason, 180))}"
    title = _linked_title(row, 44)
    when = f" \u00b7 {escape_html(age)}" if age else ""
    if event_type == "opened":
        side = str(row.get("side") or "yes").strip().upper() or "YES"
        return (
            f"<b>Open</b> {title} \u00b7 {side} "
            f"{format_cents(row.get('price'))} \u00b7 {format_usd(row.get('stake_usd'))}"
            f" \u00b7 {_agent(row)}{when}"
        )
    if event_type == "closed":
        pnl = row.get("pnl_usd")
        tail = f" \u00b7 {format_signed_usd(pnl)}" if pnl is not None else ""
        return f"<b>Close</b> {title}{tail} \u00b7 {_agent(row)}{when}"
    if event_type == "adjusted":
        return f"<b>Adjust</b> {title} \u00b7 {_agent(row)}{when}"
    if event_type in {"suggested_buy", "suggested_sell"}:
        verb = "Buy" if event_type == "suggested_buy" else "Sell"
        side = str(row.get("side") or "YES").strip().upper() or "YES"
        quote = (
            f" \u00b7 {format_cents(row.get('price'))}"
            if row.get("price") is not None
            else ""
        )
        return (
            f"<b>Suggested {verb}</b> {title} \u00b7 {side}{quote}"
            f" \u00b7 {_agent(row)}{when}"
        )
    if event_type == "triggered":
        return f"<b>Event</b> {title}{when}"
    return f"{escape_html(event_type or 'update')}: {title} \u00b7 {_agent(row)}{when}"


def format_event_card(
    row: dict[str, Any],
    *,
    number: int,
    age: str = "",
    bot_username: str = "",
    show_trigger: bool = True,
) -> str:
    """One trigger firing as an aligned card for the Activity and Triggers
    screens: numbered headline (the trigger's name when the frame had none),
    then Trigger / Source / Time rows. The Trigger row is the tap target for
    that trigger's events; a one-trigger screen hides it. Rows the firing did
    not carry are left out. The caller supplies the age against an injected
    now."""
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    headline = str(detail.get("headline") or "").strip() or trigger_display_name(row.get("title"))
    lines = [f"<b>{int(number)}. {escape_html(truncate(headline, TITLE_LIMIT))}</b>"]
    if show_trigger:
        lines.append(_field("Trigger", _trigger_link(row, bot_username)))
    source = _source_link(detail)
    if source:
        lines.append(_field("Source", source))
    if age:
        lines.append(_field("Time", escape_html(age)))
    return "\n".join(lines)


def format_age(created_at: Any, *, now: datetime) -> str:
    """``created_at`` (ISO) → ``5m ago``. ``now`` is injected; the sender
    passes ``core.utc_clock.utc_now()`` so tests can freeze it."""
    raw = str(created_at or "").strip()
    if not raw:
        return ""
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if when.tzinfo is None:
        from datetime import timezone

        when = when.replace(tzinfo=timezone.utc)
    seconds = max(0, int((now - when).total_seconds()))
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def format_agents_message(agents: list[dict[str, Any]]) -> str:
    if not agents:
        return (
            screen_title("Agents", "None yet.")
            + "\n\n"
            "<i>Create an agent in the Conduence app to begin.</i>"
        )
    lines = [
        screen_title("Agents", "Tap a name to see open positions."),
    ]
    for agent in agents:
        name = escape_html(str(agent.get("name") or agent.get("agent_id") or "?"))
        mode = str(agent.get("trading_mode") or "paper")
        open_count = int(agent.get("open_positions") or 0)
        summary = agent.get("realized") if isinstance(agent.get("realized"), dict) else {}
        pnl = summary.get("realized_pnl_usd")
        tail = f" \u00b7 PnL {format_signed_usd(pnl)}" if pnl is not None else ""
        lines.append(f"\u2022 {name} \u00b7 {mode} \u00b7 {open_count} open{tail}")
    return "\n".join(lines)


def format_pnl_message(summaries: list[dict[str, Any]]) -> str:
    if not summaries:
        return "No realized P&L yet."
    lines = ["<b>Realized P&amp;L</b>"]
    total = 0.0
    closed = wins = losses = 0
    for item in summaries:
        summary = item.get("realized") if isinstance(item.get("realized"), dict) else {}
        name = escape_html(str(item.get("name") or "?"))
        pnl = float(summary.get("realized_pnl_usd") or 0.0)
        total += pnl
        closed += int(summary.get("closed_positions") or 0)
        wins += int(summary.get("wins") or 0)
        losses += int(summary.get("losses") or 0)
        lines.append(
            f"\u2022 {name}: {format_signed_usd(pnl)} "
            f"({int(summary.get('closed_positions') or 0)} closed)"
        )
    lines.append(
        f"\n<b>Total {format_signed_usd(round(total, 4))}</b> \u00b7 {closed} closed "
        f"\u00b7 {wins}W / {losses}L"
    )
    return "\n".join(lines)


def positions_header(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No open positions."
    stake = sum(float(r.get("stake_usd") or 0.0) for r in rows)
    unrealized = 0.0
    priced = False
    for row in rows:
        pnl = unrealized_pnl(row)
        if pnl is not None:
            unrealized += pnl[0]
            priced = True
    header = f"<b>Positions</b> \u00b7 {len(rows)} \u00b7 Stake {format_usd(stake)}"
    if priced:
        header += f" \u00b7 Unrealized {format_signed_usd(round(unrealized, 4))}"
    return header


# ---------------------------------------------------------------------------
# Update parsing — Telegram update → intent. Pure; the router lives in
# ``updates``.
# ---------------------------------------------------------------------------

def parse_command(text: Any) -> tuple[str, str]:
    """/start CODE → ("start", "CODE"); "Positions" → ("positions", "")."""
    raw = str(text or "").strip()
    if not raw:
        return "", ""
    if raw.startswith("/"):
        head, _, rest = raw.partition(" ")
        command = head[1:].split("@")[0].strip().lower()
        return command, rest.strip()
    menu = {
        MENU_TRIGGERS.lower(): "triggers",
        MENU_TRADES.lower(): "trades",
        MENU_POSITIONS.lower(): "positions",
        MENU_ACTIVITY.lower(): "activity",
        MENU_AGENTS.lower(): "agents",
        MENU_PNL.lower(): "pnl",
        MENU_HELP.lower(): "help",
    }
    return menu.get(raw.lower()) or "", ""


def parse_callback(data: Any) -> dict[str, Any] | None:
    """``p:<agent|all>:<page>`` / ``d:<position_id>:<agent>:<page>`` /
    ``a:<cursor>`` / ``t:<trigger|all>:<before>`` / ``tp`` (trigger picker)
    / ``r:<agent|all>:<before>`` / ``g:<agent_id>`` / ``noop`` → intent dict; anything else
    → None. The detail callback carries its page context so the detail view
    can offer a working "back" button."""
    raw = str(data or "").strip()
    if raw == "noop":
        return {"cmd": "noop"}
    if raw == "tp":
        return {"cmd": "trigger_picker"}
    if not raw:
        return None
    kind, _, rest = raw.partition(":")
    if kind == "p":
        agent, _, page = rest.partition(":")
        try:
            page_no = max(0, int(page or 0))
        except ValueError:
            page_no = 0
        return {"cmd": "positions", "agent": agent or "all", "page": page_no}
    if kind == "d":
        parts = rest.split(":")
        position_id = parts[0] if parts else ""
        if not position_id:
            return None
        return {
            "cmd": "detail",
            "position_id": position_id,
            "agent": parts[1] if len(parts) > 1 and parts[1] else "all",
            "page": _safe_page(parts[2] if len(parts) > 2 else "0"),
        }
    if kind == "a":
        return {"cmd": "activity", "cursor": rest}
    if kind == "t":
        # Single-letter kinds keep the payload inside Telegram's 64-byte
        # callback limit: t:<36-char uuid>:<20-char cursor> = 59 bytes.
        trigger, _, before = rest.partition(":")
        return {"cmd": "triggers", "trigger": trigger or "all", "before": before}
    if kind == "r":
        agent, _, before = rest.partition(":")
        return {"cmd": "trades", "agent": agent or "all", "before": before}
    if kind == "g":
        return {"cmd": "agent", "agent_id": rest} if rest else None
    return None


def _safe_page(raw: Any) -> int:
    try:
        return max(0, int(str(raw or 0)))
    except ValueError:
        return 0


def positions_callback(agent: str, page: int) -> str:
    return f"p:{agent or 'all'}:{max(0, int(page))}"


def detail_callback(position_id: str, agent: str = "all", page: int = 0) -> str:
    return f"d:{position_id}:{agent or 'all'}:{max(0, int(page))}"


def activity_callback(cursor: str) -> str:
    return f"a:{cursor}"


def triggers_callback(trigger: str, before: str = "") -> str:
    return f"t:{trigger or 'all'}:{before}"


def trigger_picker_callback() -> str:
    return "tp"


def trades_callback(agent: str, before: str = "") -> str:
    return f"r:{agent or 'all'}:{before}"


def agent_callback(agent_id: str) -> str:
    return f"g:{agent_id}"


def mask_chat_id(chat_id: Any) -> str:
    raw = str(chat_id or "").strip()
    if len(raw) <= 4:
        return raw
    return "\u2026" + raw[-4:]


def start_deeplink(bot_username: str, code: str) -> str:
    return f"https://t.me/{str(bot_username).strip().lstrip('@')}?start={code}"


def unlinked_instructions(bot_username: str = "") -> str:
    name = str(bot_username or "").strip()
    if name:
        where = f"Settings \u2192 Notifications in the Conduence app, or send /start here with the code the app gives you."
    else:
        where = "Settings \u2192 Notifications in the Conduence app."
    return (
        "This chat is not linked to a Conduence account.\n\n"
        f"Connect from {where}"
    )
