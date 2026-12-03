"""Record position lifecycle events, then push them to the owner's chat.

Four producers, one pipeline:

* paper booking (``agents.settlement.book_paper_intent``, run from the wake
  callbacks) — every paper open / close / adjust, including the book worker's
  resolution closes, as position events plus patch-shaped rows;
* ``settle_agent.close_position_on_demand`` — manual close from the UI;
* ``wallet_reconcile`` — a filled live take-profit, and a paused agent's
  closes on page reload.
* the control-plane NewsLiquid WSS listener — every trigger frame is sent to
  the trigger record's owner, even if no agent currently uses it. That row is
  also the trigger's event record (``trigger_events`` is gone), so it is
  stored even when no bot token is configured.

The de-dupe is the ``notification_outbox`` primary key: insert first, send
only if the insert won. A retried sandbox callback or a re-run hook computes
the same ``activity_id`` and the second attempt is a no-op, which is what
makes this safe across control-plane replicas. The trade is deliberate: a send that
dies after a winning insert leaves the row ``failed`` (a missed message,
visible in the Telegram activity history) rather than risking a duplicate
money alert on retry.

Everything here is best-effort by contract — ``record_*`` never raises into
trading code, and the actual I/O runs detached (event-loop task when there is
a loop, daemon thread otherwise) so a Telegram outage cannot slow a wake
callback or a close.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

from core.utc_clock import format_utc_timestamp
from notify import config, formatting
from notify.activity import (
    NOTIFY_FAILED,
    NOTIFY_PENDING,
    NOTIFY_SENT,
    NOTIFY_SKIPPED,
    get_activity_store,
)
from notify.client import TelegramClient, get_client
from notify.links import get_link_store
from triggers.event_identity import parse_created_at_ms

logger = logging.getLogger(__name__)

DIGEST_THRESHOLD = 3


# ---------------------------------------------------------------------------
# Row construction — pure.
# ---------------------------------------------------------------------------

def _base_row(
    *,
    activity_id: str,
    user_id: str,
    agent_id: str,
    event_type: str,
    source: str,
    agent_name: str = "",
    trading_mode: str = "",
    position_id: str = "",
    condition_id: str = "",
    title: str = "",
    market_url: str | None = None,
    side: str = "",
    price: float | None = None,
    stake_usd: float | None = None,
    pnl_usd: float | None = None,
    pnl_pct: float | None = None,
    detail: dict[str, Any] | None = None,
    run_id: str = "",
    trigger_id: str = "",
) -> dict[str, Any]:
    return {
        "activity_id": activity_id,
        "user_id": user_id,
        "agent_id": agent_id,
        "agent_name": agent_name,
        "position_id": position_id,
        "condition_id": str(condition_id or "").strip().lower(),
        "title": title,
        "market_url": market_url,
        "trading_mode": trading_mode or "paper",
        "event_type": event_type,
        "side": side,
        "price": price,
        "stake_usd": stake_usd,
        "pnl_usd": pnl_usd,
        "pnl_pct": pnl_pct,
        "detail": detail or {},
        "run_id": run_id,
        "trigger_id": trigger_id,
        "source": source,
        "created_at": format_utc_timestamp(),
        "notify_status": NOTIFY_PENDING,
    }


def _param_text(params: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = params.get(key)
        if value in (None, ""):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _news_outlet(params: dict[str, Any]) -> str:
    """Publisher on a news-engine frame. Market frames set ``newsType`` to ``strategy``."""
    engine = str(params.get("engineType") or params.get("engine_type") or "").strip().lower()
    if engine != "news":
        return ""
    raw = params.get("newsType")
    if raw in (None, ""):
        raw = params.get("news_type")
    if not isinstance(raw, str):
        return ""
    name = raw.strip()
    if not name or name.lower() == "strategy":
        return ""
    return name


def event_fields_from_params(params: dict[str, Any]) -> dict[str, str]:
    """Heading, description, and source — each empty when the frame lacks it.

    A short heading wins over the body. ``text`` fills the description only
    when it is not already the heading. A ``source`` string is a URL when it
    looks like one, otherwise a source name. News-engine frames name the
    outlet on ``newsType`` (Reuters, Bloomberg); that wins over ``source``.
    """
    heading = _param_text(params, ("heading", "headline", "title"))
    description = _param_text(params, ("description", "summary"))
    body = _param_text(params, ("text", "message"))
    if not heading:
        heading = body or description
    if not description and body and body != heading:
        description = body
    if description == heading:
        description = ""
    source_url = _param_text(params, ("url", "link", "source_url"))
    source_name = ""
    raw_source = params.get("source")
    if isinstance(raw_source, str):
        source = raw_source.strip()
        if source.startswith(("http://", "https://")):
            if not source_url:
                source_url = source
        elif source:
            source_name = source
    outlet = _news_outlet(params)
    if outlet:
        source_name = outlet
    return {
        "headline": heading,
        "summary": description,
        "source_url": source_url,
        "source": source_name,
    }


def apply_english_trigger_copy(
    row: dict[str, Any], copy: dict[str, str] | None
) -> dict[str, Any]:
    """Swap in English headline/summary. The original text stays on the row."""
    if str(row.get("event_type") or "") != "triggered" or not copy:
        return row
    headline = str(copy.get("headline") or "").strip()
    summary = str(copy.get("summary") or "").strip()
    if not headline or not summary:
        return row
    detail = dict(row.get("detail") or {})
    prior_headline = str(detail.get("headline") or "").strip()
    prior_summary = str(detail.get("summary") or "").strip()
    if prior_headline and "raw_headline" not in detail:
        detail["raw_headline"] = prior_headline
    if prior_summary and "raw_summary" not in detail:
        detail["raw_summary"] = prior_summary
    detail["headline"] = headline
    detail["summary"] = summary
    detail["formatted"] = True
    updated = dict(row)
    updated["detail"] = detail
    return updated


def build_trigger_notification(
    *,
    user_id: str,
    trigger_id: str,
    trigger_name: str,
    provider_strategy_id: int,
    event_id: str,
    params: dict[str, Any],
    received_at: str = "",
    deliver: bool = True,
) -> dict[str, Any]:
    """One received provider frame → a durable, de-duplicated alert row.

    The control-plane WSS listener supplies provider identity and event
    contents. It resolves the user from the durable trigger link, never from
    the frame, so a provider payload cannot choose a Telegram recipient.

    The row is also the trigger's event record, so ``detail`` carries every
    field the trigger page shows. ``triggered_at`` is the provider's
    ``createdAt`` normalized to ISO-8601 (it may arrive as epoch s or ms), or
    empty when unparseable so readers fall back to ``received_at``.
    """
    fields = event_fields_from_params(params)
    created_ms = parse_created_at_ms(params.get("createdAt"))
    triggered_at = (
        format_utc_timestamp(datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc))
        if created_ms is not None
        else ""
    )
    row = _base_row(
        activity_id=f"trigger:{trigger_id}:{event_id}",
        user_id=str(user_id or ""),
        agent_id="",
        event_type="triggered",
        source="trigger",
        title=str(trigger_name or f"Trigger {provider_strategy_id}"),
        detail={
            "headline": fields["headline"],
            "summary": fields["summary"],
            "source_url": fields["source_url"],
            "source": fields["source"],
            "triggered_at": triggered_at,
            "provider_strategy_id": int(provider_strategy_id),
            "provider_event_id": str(event_id or ""),
            "received_at": str(received_at or ""),
        },
        trigger_id=str(trigger_id or ""),
    )
    if not deliver:
        # Not an outbox column. ``record_and_notify`` stores the firing and
        # skips the Telegram send.
        row["deliver_telegram"] = False
    return row


def build_proposal_notifications(
    *,
    user_id: str,
    agent_id: str,
    run_id: str,
    trigger_id: str = "",
    agent_name: str = "",
    trading_mode: str = "",
    decisions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Persisted kept decisions as clearly labelled buy/sell proposals.

    The decision id is part of the activity id, so a retried run callback can
    safely schedule the same proposal again without sending it twice. Vetoed
    decisions are represented as ``ignore_event`` upstream and are omitted.
    """
    event_types = {
        "enter_position": "suggested_buy",
        "exit_position": "suggested_sell",
    }
    rows: list[dict[str, Any]] = []
    for decision in decisions:
        action = str(decision.get("action") or "")
        event_type = event_types.get(action)
        decision_id = str(decision.get("decision_id") or "").strip()
        if event_type is None or not decision_id:
            continue
        title = str(
            decision.get("title")
            or decision.get("question")
            or decision.get("slug")
            or decision.get("condition_id")
            or "Market proposal"
        ).strip()
        detail = {
            "decision_id": decision_id,
            "confidence": _float(decision.get("confidence")),
            "estimated_prob": _float(decision.get("estimated_prob")),
            "edge": _float(decision.get("edge")),
            "reasoning_summary": str(decision.get("reasoning_summary") or "").strip(),
        }
        row = _base_row(
            activity_id=f"proposal:{run_id}:{decision_id}",
            user_id=user_id,
            agent_id=agent_id,
            agent_name=agent_name,
            trading_mode=trading_mode,
            event_type=event_type,
            source="wake",
            position_id=str(decision.get("position_id") or ""),
            condition_id=str(decision.get("condition_id") or ""),
            title=title,
            market_url=decision.get("market_url"),
            side=str(decision.get("side") or "YES"),
            price=_float(decision.get("market_implied_prob")),
            stake_usd=_float(decision.get("stake_usd")),
            detail=detail,
            run_id=run_id,
            trigger_id=str(decision.get("trigger_id") or trigger_id),
        )
        if decision.get("created_at"):
            row["created_at"] = str(decision["created_at"])
        rows.append(row)
    return rows


def build_payload_notifications(
    *,
    user_id: str,
    agent_id: str,
    run_id: str,
    trigger_id: str = "",
    agent_name: str = "",
    trading_mode: str = "",
    events: list[dict[str, Any]],
    patches: list[dict[str, Any]],
    pre_snapshots: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """One wake's booked positions → notification-outbox rows.

    Patches drive: every open / close / adjust produces exactly one patch
    (``agents.settlement.book_paper_intent`` builds events and patches together),
    so iterating patches cannot double-count a position that both closed and
    re-opened in one wake. ``position_events`` enrich by position_id — they
    carry the PnL and conviction the patches lack. An event with no matching
    patch still produces a (sparse) row; the reverse never happens.

    ``pre_snapshots`` maps position_id → stored row *before* patch
    application. Close patches are sparse (header + exit fields only), so the
    snapshot hydrates their title/side/entry/stake; adjusts diff the old exit
    plan / resting take-profit order against the patch's new one.
    """
    snapshots = pre_snapshots or {}
    events_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for event in events:
        key = (str(event.get("position_id") or ""), str(event.get("event_type") or ""))
        events_by_key.setdefault(key, event)

    rows: list[dict[str, Any]] = []
    covered: set[tuple[str, str]] = set()

    for patch in patches:
        kind = str(patch.get("_kind") or "")
        position_id = str(patch.get("position_id") or "")
        if kind not in {"open", "close", "adjust"} or not position_id:
            continue
        common = {
            "user_id": str(patch.get("user_id") or user_id),
            "agent_id": str(patch.get("agent_id") or agent_id),
            "agent_name": agent_name,
            "trading_mode": trading_mode,
            "position_id": position_id,
            "condition_id": str(patch.get("condition_id") or ""),
            "run_id": run_id,
            "trigger_id": str(patch.get("trigger_id") or trigger_id),
            "source": "wake",
        }
        if kind == "open":
            event = events_by_key.get((position_id, "opened")) or {}
            covered.add((position_id, "opened"))
            detail: dict[str, Any] = {
                "exit_plan": formatting.summarize_exit_plan(patch.get("exit_plan")),
                "target_sell_order_id": str(patch.get("target_sell_order_id") or ""),
                "live_order_status": str(patch.get("live_order_status") or ""),
            }
            if event.get("conviction") is not None:
                detail["conviction"] = event.get("conviction")
            rows.append(
                _base_row(
                    activity_id=str(event.get("position_event_id") or "")
                    or f"{run_id}:{position_id}:open",
                    event_type="opened",
                    title=str(patch.get("title") or ""),
                    market_url=patch.get("market_url"),
                    side=str(patch.get("side") or ""),
                    price=_float(patch.get("entry_price")),
                    stake_usd=_float(patch.get("stake_usd")),
                    detail=detail,
                    **common,
                )
            )
        elif kind == "close":
            event = events_by_key.get((position_id, "closed")) or {}
            covered.add((position_id, "closed"))
            event_detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
            pre = snapshots.get(position_id) or {}
            detail = {
                "exit_kind": str(event_detail.get("exit_kind") or "agent"),
                "reason": str(patch.get("exit_reason") or event_detail.get("reason") or ""),
                "entry_price": _float(pre.get("entry_price") if pre else None),
            }
            rows.append(
                _base_row(
                    activity_id=str(event.get("position_event_id") or "")
                    or f"{run_id}:{position_id}:close",
                    event_type="closed",
                    title=str(patch.get("title") or pre.get("title") or ""),
                    market_url=patch.get("market_url") or pre.get("market_url"),
                    side=str(patch.get("side") or pre.get("side") or ""),
                    price=_float(patch.get("exit_price")),
                    stake_usd=_float(pre.get("stake_usd") if pre else None),
                    pnl_usd=_float(
                        patch.get("realized_pnl_usd")
                        if patch.get("realized_pnl_usd") is not None
                        else event.get("pnl_usd")
                    ),
                    pnl_pct=_float(
                        patch.get("realized_pnl_pct")
                        if patch.get("realized_pnl_pct") is not None
                        else event.get("pnl_pct")
                    ),
                    detail=detail,
                    **common,
                )
            )
        else:  # adjust
            covered.add((position_id, "adjusted"))
            pre = snapshots.get(position_id) or {}
            old_target = str(pre.get("target_sell_order_id") or "")
            new_target = str(patch.get("target_sell_order_id") or "")
            detail = {
                "old_exit_plan": formatting.summarize_exit_plan(pre.get("exit_plan")),
                "new_exit_plan": formatting.summarize_exit_plan(patch.get("exit_plan")),
                "old_target_sell_order_id": old_target,
                "new_target_sell_order_id": new_target,
            }
            rows.append(
                _base_row(
                    activity_id=f"{run_id}:{position_id}:adjust",
                    event_type="adjusted",
                    title=str(pre.get("title") or ""),
                    market_url=pre.get("market_url"),
                    side=str(pre.get("side") or ""),
                    stake_usd=_float(pre.get("stake_usd") if pre else None),
                    detail=detail,
                    **common,
                )
            )

    # Belt: an event the patches did not cover (producer drift) still notifies.
    for event in events:
        key = (str(event.get("position_id") or ""), str(event.get("event_type") or ""))
        if key in covered or key[1] not in {"opened", "closed", "adjusted"}:
            continue
        event_detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
        rows.append(
            _base_row(
                activity_id=str(event.get("position_event_id") or "")
                or f"{run_id}:{key[0]}:{key[1]}",
                event_type=key[1],
                position_id=key[0],
                agent_name=agent_name,
                trading_mode=trading_mode,
                price=_float(event.get("price")),
                stake_usd=_float(event.get("stake_usd")),
                pnl_usd=_float(event.get("pnl_usd")),
                pnl_pct=_float(event.get("pnl_pct")),
                detail={
                    "exit_kind": str(event_detail.get("exit_kind") or ""),
                    "reason": str(event_detail.get("reason") or ""),
                    "conviction": event.get("conviction"),
                },
                run_id=run_id,
                trigger_id=str(event.get("trigger_id") or trigger_id),
                source="wake",
                user_id=str(event.get("user_id") or user_id),
                agent_id=str(event.get("agent_id") or agent_id),
            )
        )
    return rows


def build_close_notification(
    position: Any,
    *,
    source: str,
    agent_name: str = "",
    trading_mode: str = "",
    exit_kind: str = "",
) -> dict[str, Any]:
    """One booked close (SimulatedPosition or its dict) → activity row.

    ``activity_id`` derives from (position_id, exit_at) alone: ``exit_at`` is
    stamped once, by ``close_position``, so every producer that reports the
    same booked close — a retried hook, reconcile and the settle sweep racing
    the same row — computes the same id and loses the insert race, while a
    genuinely new close of the same position has a new ``exit_at`` and is its
    own event. The producer is recorded in ``source``, not in the id.
    """
    row = position if isinstance(position, dict) else getattr(position, "to_dict", lambda: {})()
    position_id = str(row.get("position_id") or "")
    exit_at = row.get("exit_at") or ""
    kind = exit_kind or source
    return _base_row(
        activity_id=f"close:{position_id}:{exit_at}",
        user_id=str(row.get("user_id") or ""),
        agent_id=str(row.get("agent_id") or ""),
        agent_name=agent_name,
        trading_mode=trading_mode,
        event_type="closed",
        source=source,
        position_id=position_id,
        condition_id=str(row.get("condition_id") or ""),
        title=str(row.get("title") or ""),
        market_url=row.get("market_url"),
        side=str(row.get("side") or ""),
        price=_float(row.get("exit_price")),
        stake_usd=_float(row.get("stake_usd")),
        pnl_usd=_float(row.get("realized_pnl_usd")),
        pnl_pct=_float(row.get("realized_pnl_pct")),
        detail={
            "exit_kind": kind,
            "reason": str(row.get("exit_reason") or ""),
            "entry_price": _float(row.get("entry_price")),
        },
        trigger_id=str(row.get("trigger_id") or ""),
    )


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Send pipeline.
# ---------------------------------------------------------------------------

def record_and_notify(
    rows: list[dict[str, Any]],
    *,
    store: Any = None,
    links: Any = None,
    client: TelegramClient | None = None,
) -> None:
    """Blocking insert → send → mark. Injectables exist for tests; defaults
    resolve from the environment. Never raises: every stage swallows and logs,
    because a notification failure must not surface in trading code."""
    if not rows:
        return
    activity = store or get_activity_store()
    link_store = links or get_link_store()
    tg = client if client is not None else get_client()

    fresh: list[dict[str, Any]] = []
    for row in rows:
        activity_id = str(row.get("activity_id") or "")
        if not activity_id or not row.get("user_id"):
            continue
        try:
            inserted = bool(activity.insert(row))
        except Exception as exc:  # noqa: BLE001
            logger.warning("notification_outbox insert failed id=%s: %s", activity_id, exc)
            continue
        if not inserted:
            continue  # duplicate — a previous attempt already owns this event
        fresh.append(row)

    if not fresh:
        return
    if tg is None:
        for row in fresh:
            _mark(activity, row, NOTIFY_SKIPPED)
        return

    pending: list[tuple[dict[str, Any], int]] = []
    for row in fresh:
        if (
            row.get("deliver_telegram") is False
            or str(row.get("event_type") or "") in {"opened", "closed"}
        ):
            _mark(activity, row, NOTIFY_SKIPPED)
            continue
        try:
            chat_id = link_store.chat_for_user(str(row.get("user_id")))
        except Exception as exc:  # noqa: BLE001
            logger.warning("telegram link lookup failed: %s", exc)
            chat_id = None
        if chat_id is None:
            _mark(activity, row, NOTIFY_SKIPPED)
            continue
        pending.append((row, int(chat_id)))

    if not pending:
        return

    # One message per event; a single wake that produced more than a few
    # collapses into one digest per chat so a busy agent cannot machine-gun
    # the owner.
    by_chat: dict[int, list[dict[str, Any]]] = {}
    for row, chat_id in pending:
        by_chat.setdefault(chat_id, []).append(row)

    for chat_id, chat_rows in by_chat.items():
        if len(chat_rows) > DIGEST_THRESHOLD:
            _send_group(activity, tg, chat_id, chat_rows, formatting.format_digest(chat_rows))
        else:
            for row in chat_rows:
                _send_group(
                    activity,
                    tg,
                    chat_id,
                    [row],
                    formatting.format_event(row, bot_username=config.bot_username()),
                )


def _send_group(
    activity: Any,
    client: TelegramClient,
    chat_id: int,
    rows: list[dict[str, Any]],
    text: str,
) -> None:
    try:
        envelope = client.send_message(chat_id, text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram send failed chat=%s: %s", chat_id, exc)
        for row in rows:
            _mark(activity, row, NOTIFY_FAILED)
        return
    status = NOTIFY_SENT if envelope.get("ok") else NOTIFY_FAILED
    if status == NOTIFY_FAILED:
        logger.warning(
            "telegram sendMessage rejected chat=%s: %s",
            chat_id,
            str(envelope.get("description") or "")[:200],
        )
    for row in rows:
        _mark(activity, row, status)


def _mark(activity: Any, row: dict[str, Any], status: str) -> None:
    try:
        activity.mark_notified(str(row.get("activity_id") or ""), status=status)
    except Exception as exc:  # noqa: BLE001
        logger.warning("notification_outbox mark failed: %s", exc)


# ---------------------------------------------------------------------------
# Producer entry points — schedule detached, never raise.
# ---------------------------------------------------------------------------

def schedule_rows(rows: list[dict[str, Any]]) -> None:
    """Run :func:`record_and_notify` detached, only while the bot is armed."""
    if not rows:
        return
    if not config.enabled():
        return
    _run_detached(rows)


def _run_detached(rows: list[dict[str, Any]]) -> None:
    """Event-loop task when called from async code (every current producer),
    daemon thread otherwise."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        threading.Thread(
            target=_guarded_run, args=(rows,), name="telegram-notify", daemon=True
        ).start()
        return
    loop.create_task(asyncio.to_thread(_guarded_run, rows))


async def _english_trigger_rows(
    rows: list[dict[str, Any]],
    *,
    format_copy: Any = None,
) -> list[dict[str, Any]]:
    """Translate trigger copy before it is stored or sent. Other rows pass through.

    A formatter miss leaves the provider text in place so the alert is not dropped.
    ``format_copy`` is the English headline/summary call; tests pass a fake.
    """
    if format_copy is None:
        from agents.event_formatter import format_event_copy

        format_copy = format_event_copy

    prepared: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("event_type") or "") != "triggered":
            prepared.append(row)
            continue
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        if detail.get("formatted") is True:
            prepared.append(row)
            continue
        heading = str(detail.get("headline") or "").strip()
        summary = str(detail.get("summary") or "").strip()
        source_text = summary if len(summary) >= 8 else heading
        if len(source_text) < 8:
            prepared.append(row)
            continue
        try:
            copy = await format_copy(
                source_text=source_text,
                heading=heading,
                trigger_name=str(row.get("title") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("trigger english format failed: %s", exc)
            copy = None
        prepared.append(apply_english_trigger_copy(row, copy))
    return prepared


def prepare_notification_rows(
    rows: list[dict[str, Any]],
    *,
    format_copy: Any = None,
) -> list[dict[str, Any]]:
    """English trigger copy, then the original rows when formatting cannot run."""
    if not any(str(row.get("event_type") or "") == "triggered" for row in rows):
        return rows
    try:
        return asyncio.run(_english_trigger_rows(rows, format_copy=format_copy))
    except Exception as exc:  # noqa: BLE001
        logger.warning("trigger english format skipped: %s", exc)
        return rows


def detail_needs_english(detail: dict[str, Any] | None) -> bool:
    """True when a stored firing still has provider-language copy to rewrite."""
    if not isinstance(detail, dict) or detail.get("formatted") is True:
        return False
    summary = str(detail.get("summary") or "").strip()
    heading = str(detail.get("headline") or "").strip()
    source = summary if len(summary) >= 8 else heading
    return len(source) >= 8


def english_formatting_available() -> bool:
    """Foundry key and endpoint the event formatter uses. Empty means leave the row."""
    key = (os.environ.get("AZURE_AI_FOUNDRY_API_KEY") or "").strip()
    endpoint = (os.environ.get("AZURE_AI_FOUNDRY_ENDPOINT") or "").strip()
    return bool(key and endpoint)


_outbox_english_lock = threading.Lock()
_outbox_english_inflight: set[str] = set()
_outbox_english_retry_after: dict[str, float] = {}
_OUTBOX_ENGLISH_RETRY_S = 30.0


async def rewrite_outbox_rows(
    rows: list[dict[str, Any]],
    *,
    patch: Any,
    format_copy: Any = None,
) -> list[str]:
    """Write English headline/summary back onto stored trigger rows.

    ``patch(notification_id, detail)`` persists one detail object. A formatter
    miss returns that id and leaves the stored text alone. Already-English
    rows are not sent to the formatter. Returns the ids that still need a retry.
    """
    if format_copy is None:
        from agents.event_formatter import format_event_copy

        format_copy = format_event_copy

    failed: list[str] = []
    sem = asyncio.Semaphore(4)

    async def one(row: dict[str, Any]) -> None:
        nid = str(row.get("notification_id") or "").strip()
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        if not nid or not detail_needs_english(detail):
            return
        heading = str(detail.get("headline") or "").strip()
        summary = str(detail.get("summary") or "").strip()
        source_text = summary if len(summary) >= 8 else heading
        try:
            copy = await format_copy(
                source_text=source_text,
                heading=heading,
                trigger_name="",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("outbox english format failed id=%s: %s", nid, exc)
            failed.append(nid)
            return
        updated = apply_english_trigger_copy(
            {"event_type": "triggered", "detail": detail},
            copy,
        )
        new_detail = updated.get("detail") if isinstance(updated.get("detail"), dict) else {}
        if new_detail.get("formatted") is not True:
            failed.append(nid)
            return
        try:
            await asyncio.to_thread(patch, nid, new_detail)
        except Exception as exc:  # noqa: BLE001
            logger.warning("outbox english patch failed id=%s: %s", nid, exc)
            failed.append(nid)

    await asyncio.gather(*(one(row) for row in rows))
    return failed


def schedule_outbox_english(
    rows: list[dict[str, Any]],
    *,
    patch: Any,
    format_copy: Any = None,
) -> None:
    """Rewrite stored trigger headlines in the background. Does not block the read."""
    now = time.monotonic()
    pending: list[dict[str, Any]] = []
    with _outbox_english_lock:
        for row in rows:
            nid = str(row.get("notification_id") or "").strip()
            detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
            if not nid or not detail_needs_english(detail):
                continue
            if nid in _outbox_english_inflight:
                continue
            if _outbox_english_retry_after.get(nid, 0.0) > now:
                continue
            _outbox_english_inflight.add(nid)
            pending.append(row)
    if not pending:
        return

    async def _runner() -> None:
        failed: list[str] = []
        try:
            failed = await rewrite_outbox_rows(
                pending, patch=patch, format_copy=format_copy
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("outbox english rewrite failed: %s", exc)
            failed = [
                str(row.get("notification_id") or "").strip() for row in pending
            ]
        finally:
            retry_at = time.monotonic() + _OUTBOX_ENGLISH_RETRY_S
            with _outbox_english_lock:
                for row in pending:
                    nid = str(row.get("notification_id") or "").strip()
                    _outbox_english_inflight.discard(nid)
                    if nid and nid in failed:
                        _outbox_english_retry_after[nid] = retry_at

    def _on_done(task: asyncio.Task[Any]) -> None:
        try:
            task.result()
        except Exception as exc:  # noqa: BLE001
            logger.warning("outbox english task failed: %s", exc)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        with _outbox_english_lock:
            for row in pending:
                _outbox_english_inflight.discard(
                    str(row.get("notification_id") or "").strip()
                )
        logger.warning("outbox english schedule skipped (no event loop)")
        return
    task = loop.create_task(_runner(), name="outbox-english")
    task.add_done_callback(_on_done)


def _guarded_run(rows: list[dict[str, Any]]) -> None:
    try:
        record_and_notify(prepare_notification_rows(rows))
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram notify run failed: %s", exc)


def schedule_payload_notifications(
    *,
    user_id: str,
    agent_id: str,
    run_id: str,
    trigger_id: str = "",
    events: list[dict[str, Any]],
    patches: list[dict[str, Any]],
    pre_snapshots: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Wake-callback producer. Agent name / mode resolve lazily inside the
    detached job (one registry read off the request path)."""
    if not config.enabled():
        return
    if not events and not patches:
        return

    def _build() -> list[dict[str, Any]]:
        agent_name, trading_mode = _resolve_agent(user_id, agent_id)
        return build_payload_notifications(
            user_id=user_id,
            agent_id=agent_id,
            run_id=run_id,
            trigger_id=trigger_id,
            agent_name=agent_name,
            trading_mode=trading_mode,
            events=events,
            patches=patches,
            pre_snapshots=pre_snapshots,
        )

    _schedule_deferred(_build)


def schedule_proposal_notifications(
    *,
    user_id: str,
    agent_id: str,
    run_id: str,
    trigger_id: str = "",
    decisions: list[dict[str, Any]],
) -> None:
    """Record and deliver kept agent proposals after their run is durable."""
    if not config.enabled() or not decisions:
        return

    def _build() -> list[dict[str, Any]]:
        agent_name, trading_mode = _resolve_agent(user_id, agent_id)
        return build_proposal_notifications(
            user_id=user_id,
            agent_id=agent_id,
            run_id=run_id,
            trigger_id=trigger_id,
            agent_name=agent_name,
            trading_mode=trading_mode,
            decisions=decisions,
        )

    _schedule_deferred(_build)


def schedule_execution_rejection(intent: Any, *, run_id: str, outcome: dict) -> None:
    """A separate, deduplicated result; never a buy confirmation."""
    if not config.enabled():
        return
    def _build() -> list[dict[str, Any]]:
        name, mode = _resolve_agent(intent.user_id, intent.agent_id)
        return [_base_row(
            activity_id=f"execution:{intent.intent_id}:{outcome['status']}",
            user_id=intent.user_id, agent_id=intent.agent_id, agent_name=name,
            trading_mode=mode, event_type="execution_rejected", source="wake",
            title="Execution rejected" if outcome['status'] == 'rejected' else "Some execution operations rejected",
            run_id=run_id, detail=outcome,
        )]
    _schedule_deferred(_build)


def schedule_trigger_notification(
    *,
    user_id: str,
    trigger_id: str,
    trigger_name: str,
    provider_strategy_id: int,
    event_id: str,
    params: dict[str, Any],
    received_at: str = "",
    deliver: bool = True,
) -> None:
    """Record one trigger firing and queue its alert, off the WSS receipt path.

    The outbox row is the trigger's event record — the trigger page reads it
    and the receipt charge shares its (trigger, event) identity — so it is
    written even when no bot token is configured; ``record_and_notify`` then
    marks it skipped instead of sending.
    """
    if not user_id or not trigger_id or not event_id:
        return
    _run_detached(
        [
            build_trigger_notification(
                user_id=user_id,
                trigger_id=trigger_id,
                trigger_name=trigger_name,
                provider_strategy_id=provider_strategy_id,
                event_id=event_id,
                params=params,
                received_at=received_at,
                deliver=deliver,
            )
        ]
    )


def record_position_close(
    position: Any,
    *,
    source: str,
    agent_name: str = "",
    trading_mode: str = "",
    exit_kind: str = "",
) -> None:
    """Hook producers (manual close, reconcile, settle sweep) call this right
    after the closed row is persisted. ``source`` is the migration's CHECK
    vocabulary: ``manual`` / ``reconcile`` / ``sweep``."""
    if not config.enabled():
        return
    try:
        row = build_close_notification(
            position,
            source=source,
            agent_name=agent_name,
            trading_mode=trading_mode,
            exit_kind=exit_kind,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram close row build failed: %s", exc)
        return
    if not row.get("user_id"):
        user_id = str(getattr(position, "user_id", "") or "")
        if not user_id:
            return
        row["user_id"] = user_id
    schedule_rows([row])


def _schedule_deferred(build: Any) -> None:
    """Build rows inside the detached job: the registry read for the agent
    name must not land on the request path."""

    def _run() -> None:
        try:
            record_and_notify(build())
        except Exception as exc:  # noqa: BLE001
            logger.warning("telegram notify run failed: %s", exc)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        threading.Thread(target=_run, name="telegram-notify", daemon=True).start()
        return
    loop.create_task(asyncio.to_thread(_run))


def _resolve_agent(user_id: str, agent_id: str) -> tuple[str, str]:
    """(name, trading_mode) for one agent; ("", "") when unresolvable."""
    if not user_id or not agent_id:
        return "", ""
    try:
        from agents.store import AgentRegistry

        config_obj = AgentRegistry(user_id).get(agent_id)
        if config_obj is None:
            return "", ""
        return (
            str(getattr(config_obj, "name", "") or ""),
            str(getattr(config_obj, "trading_mode", "") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram agent resolve failed agent=%s: %s", agent_id, exc)
        return "", ""
