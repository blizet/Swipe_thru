"""Trigger and strategy schemas, lifecycle, evidence, events, runs.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter

from api.deps import (
    AgentRegistry,
    Any,
    AuthedUser,
    Depends,
    JSONResponse,
    NewsLiquidTriggerError,
    Request,
    asyncio,
    config_status,
    create_trigger,
    delete_trigger,
    delete_user_trigger,
    find_trigger_by_id,
    get_current_user,
    list_user_triggers,
    logger,
    save_user_trigger,
    update_trigger,
    update_user_trigger,
    trigger_form_schema,
    zep,
)

router = APIRouter()

@router.get("/api/triggers/schema")
@router.get("/api/strategies/schema")
def triggers_schema():
    """Trigger create form schema (NewsLiquid source types + multi-group notes)."""
    return JSONResponse(trigger_form_schema())


@router.get("/api/triggers")
@router.get("/api/strategies")
def triggers_list(user: AuthedUser = Depends(get_current_user)):
    """List triggers saved for this user in Conduence DB."""
    try:
        from persistence import get_ledger

        rows = list_user_triggers(user.user_id)
        first_event_by_trigger: dict[str, str] = {}
        try:
            first_event_by_trigger = get_ledger().first_run_created_at_by_trigger(
                user.user_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("first event lookup failed: %s", exc)
        triggers = []
        for row in rows:
            payload = row.to_api_dict()
            first_event_at = first_event_by_trigger.get(row.trigger_id)
            if not first_event_at and row.newsliquid_strategy_id is not None:
                first_event_at = first_event_by_trigger.get(
                    str(row.newsliquid_strategy_id)
                )
            if first_event_at:
                payload["first_event_at"] = first_event_at
            triggers.append(payload)
        return JSONResponse({"triggers": triggers})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=502)


@router.post("/api/triggers")
@router.post("/api/strategies")
async def triggers_create(request: Request, user: AuthedUser = Depends(get_current_user)):
    """Create on NewsLiquid and save under the current user in Conduence DB.

    Dual-write: NewsLiquid (for triggers / dashboard) + local link (for agent routing).
    Agent assignment is optional; agents can also attach triggers on deploy.
    """
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)

    name = str(body.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "Trigger name is required."}, status_code=400)

    agent_id = str(body.get("agent_id") or body.get("suggested_agent_id") or "").strip()
    agent = None
    if agent_id:
        registry = AgentRegistry(user.user_id, zep=zep)
        agent = registry.get(agent_id)
        if agent is None:
            return JSONResponse({"error": "agent not found"}, status_code=404)

    # The v2 schema FKs triggers.user_id to user_profiles; make sure the
    # profile row exists before the link insert.
    from storage.user_profile_store import ensure_user_profile

    ensure_user_profile(user)

    try:
        newsliquid_data = create_trigger(body)
    except NewsLiquidTriggerError as exc:
        return JSONResponse(
            {"error": str(exc)},
            status_code=exc.status_code or 502,
        )

    try:
        link = save_user_trigger(
            user_id=user.user_id,
            form=body,
            agent_id=agent.agent_id if agent is not None else "",
            newsliquid_data=newsliquid_data,
        )
    except Exception as exc:  # noqa: BLE001
        _remote_id = newsliquid_data.get("id")
        if _remote_id:
            try:
                delete_trigger(str(_remote_id))
            except Exception as del_exc:  # noqa: BLE001
                logger.warning(
                    "orphan rollback failed for remote trigger %s: %s",
                    _remote_id,
                    del_exc,
                )
        return JSONResponse(
            {"error": f"Conduence save failed (remote trigger rolled back): {exc}"},
            status_code=502,
        )

    nl_id = newsliquid_data.get("id")
    if agent is not None:
        reply = (
            f"{link.name or 'Trigger'} created (id {nl_id}) "
            f"and linked to {agent.name}."
        )
    else:
        reply = (
            f"{link.name or 'Trigger'} created (id {nl_id}) "
            "and saved to your account."
        )
    return JSONResponse(
        {
            "action": "trigger_created",
            "reply": reply,
            "trigger": link.to_api_dict(),
            "agent": agent.to_api_dict() if agent is not None else None,
            "newsliquid": {
                "id": nl_id,
                "name": newsliquid_data.get("name"),
                "sourceType": newsliquid_data.get("sourceType"),
            },
        }
    )


@router.patch("/api/triggers/{trigger_id}")
@router.patch("/api/strategies/{trigger_id}")
async def triggers_update(
    trigger_id: str, request: Request, user: AuthedUser = Depends(get_current_user)
):
    """Edit a trigger on NewsLiquid and store the same form locally."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    link = find_trigger_by_id(trigger_id)
    if link is None or link.user_id != user.user_id:
        return JSONResponse({"error": "trigger not found"}, status_code=404)
    if link.newsliquid_strategy_id is None:
        return JSONResponse({"error": "trigger has no remote strategy"}, status_code=409)

    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    form = dict(body)
    name = str(form.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "Trigger name is required."}, status_code=400)

    stored = link.raw_config.get("newsliquid") if isinstance(link.raw_config, dict) else None
    if isinstance(stored, dict):
        if form.get("intervalSeconds") is None and stored.get("intervalSeconds") is not None:
            form["intervalSeconds"] = stored["intervalSeconds"]
        if not isinstance(form.get("notifyConfig"), dict) and isinstance(
            stored.get("notifyConfig"), dict
        ):
            form["notifyConfig"] = stored["notifyConfig"]

    try:
        newsliquid_data = update_trigger(str(link.newsliquid_strategy_id), form)
    except NewsLiquidTriggerError as exc:
        return JSONResponse(
            {"error": str(exc)},
            status_code=exc.status_code or 502,
        )

    try:
        saved = update_user_trigger(
            user_id=user.user_id,
            trigger_id=link.trigger_id,
            form=form,
            newsliquid_data=newsliquid_data,
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": f"Conduence save failed after the remote trigger was updated: {exc}"},
            status_code=502,
        )
    if saved is None:
        return JSONResponse({"error": "trigger not found"}, status_code=404)
    return JSONResponse({"action": "trigger_updated", "trigger": saved.to_api_dict()})


@router.delete("/api/triggers/{trigger_id}")
@router.delete("/api/strategies/{trigger_id}")
def triggers_delete(trigger_id: str, user: AuthedUser = Depends(get_current_user)):
    """Delete a library trigger from NewsLiquid and all Conduence routing data."""
    link = find_trigger_by_id(trigger_id)
    if link is None or link.user_id != user.user_id:
        return JSONResponse({"error": "trigger not found"}, status_code=404)

    try:
        if link.newsliquid_strategy_id is not None:
            delete_trigger(str(link.newsliquid_strategy_id))
        if not delete_user_trigger(link.trigger_id):
            return JSONResponse({"error": "trigger not found"}, status_code=404)
    except NewsLiquidTriggerError as exc:
        return JSONResponse(
            {"error": str(exc)}, status_code=exc.status_code or 502
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("trigger deletion cleanup failed trigger=%s", trigger_id)
        return JSONResponse(
            {"error": f"Trigger was removed remotely but local cleanup failed: {exc}"},
            status_code=502,
        )

    return JSONResponse({"action": "trigger_deleted", "trigger_id": link.trigger_id})


@router.patch("/api/triggers/{trigger_id}/lifecycle")
@router.patch("/api/strategies/{trigger_id}/lifecycle")
async def triggers_set_lifecycle(
    trigger_id: str,
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Transition trigger lifecycle with immediate route/cache invalidation."""
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    lifecycle = str(body.get("lifecycle") or "").strip().lower()
    from triggers.store import find_trigger_by_id, set_trigger_lifecycle

    link = find_trigger_by_id(trigger_id)
    if link is None or link.user_id != user.user_id:
        return JSONResponse({"error": "trigger not found"}, status_code=404)
    try:
        saved = set_trigger_lifecycle(trigger_id, lifecycle)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except NewsLiquidTriggerError as exc:
        return JSONResponse(
            {"error": str(exc)},
            status_code=exc.status_code or 502,
        )
    return JSONResponse({"trigger": saved.to_api_dict() if saved else None})


@router.get("/api/triggers/{trigger_id}/evidence")
@router.get("/api/strategies/{trigger_id}/evidence")
async def trigger_evidence(
    trigger_id: str,
    user: AuthedUser = Depends(get_current_user),
    limit: int = 100,
):
    from persistence import get_ledger
    from triggers.store import find_trigger_by_id

    link = find_trigger_by_id(trigger_id)
    if link is None or link.user_id != user.user_id:
        return JSONResponse({"error": "trigger not found"}, status_code=404)
    rows = get_ledger().list_evidence(trigger_id=trigger_id, limit=min(limit, 200))
    return JSONResponse({"evidence": [e.to_dict() for e in rows]})


@router.get("/api/triggers/{trigger_id}/events")
async def trigger_events(
    trigger_id: str,
    user: AuthedUser = Depends(get_current_user),
    limit: int | None = None,
    offset: int = 0,
):
    """Firings for one trigger, from the notification outbox.

    ``detail.trigger_id`` matches the trigger. An agent's events are the
    notifications for the trigger ids in that agent's ``enabled_triggers``.
    """
    from fleet.route_store import get_route_store
    from triggers.store import find_trigger_by_id

    link = find_trigger_by_id(trigger_id)
    if link is None or link.user_id != user.user_id:
        return JSONResponse({"error": "trigger not found"}, status_code=404)
    store = get_route_store(require=False)
    if store is None:
        return JSONResponse(
            {
                "events": [],
                "limit": limit,
                "offset": offset,
                "has_more": False,
                "total": 0,
            }
        )
    start = max(0, int(offset or 0))
    # The store serves at most 200 rows per call; one of them is the has_more probe.
    page_limit = None if limit is None else min(199, max(0, int(limit)))
    fetch_limit = 200 if page_limit is None else page_limit + 1

    def _load() -> tuple[list, int]:
        notes = store.list_triggered_notifications(
            trigger_id,
            limit=fetch_limit,
            offset=start,
        )
        total = store.count_triggered_notifications(trigger_id)
        return notes, total

    try:
        # Paginate in the store, newest first. Slicing one capped fetch taken
        # at offset 0 stopped the trigger page at 50 events with has_more=false.
        # ``total`` is the outbox count, not the length of this page.
        notifications, total = await asyncio.to_thread(_load)
    except Exception as exc:  # noqa: BLE001
        logger.warning("trigger events load failed trigger=%s: %s", trigger_id, exc)
        return JSONResponse({"error": "trigger events unavailable"}, status_code=502)
    from notify.activity import trigger_event_from_notification

    # The extra row is only the has_more probe. English rewrite covers the
    # page the client will render; stored headlines stay in the provider
    # language until this pass patches them.
    page_notes = notifications if page_limit is None else notifications[:page_limit]
    events = [trigger_event_from_notification(note) for note in page_notes]
    has_more = page_limit is not None and len(notifications) > len(page_notes)
    formatting = False
    try:
        from notifications.telegram_delivery import (
            detail_needs_english,
            english_formatting_available,
            schedule_outbox_english,
        )

        if english_formatting_available() and any(
            detail_needs_english(
                note.get("detail") if isinstance(note.get("detail"), dict) else {}
            )
            for note in page_notes
        ):
            schedule_outbox_english(
                page_notes,
                patch=store.patch_notification_detail,
            )
            formatting = True
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "trigger english schedule failed trigger=%s: %s", trigger_id, exc
        )
    return JSONResponse(
        {
            "events": events,
            "limit": page_limit,
            "offset": start,
            "has_more": has_more,
            "formatting": formatting,
            "total": total,
        }
    )


@router.get("/api/triggers/{trigger_id}/events/series")
async def trigger_event_series(
    trigger_id: str,
    user: AuthedUser = Depends(get_current_user),
    window: str = "15m",
    tz_offset_min: int = 0,
):
    """Bucketed firings for the trigger chart. Not the loaded event page."""
    from fleet.route_store import get_route_store
    from triggers.event_series import SERIES_WINDOWS, series_buckets
    from triggers.store import find_trigger_by_id

    link = find_trigger_by_id(trigger_id)
    if link is None or link.user_id != user.user_id:
        return JSONResponse({"error": "trigger not found"}, status_code=404)
    selected = str(window or "15m").strip().lower()
    if selected not in SERIES_WINDOWS:
        return JSONResponse({"error": "unknown window"}, status_code=400)
    now = datetime.now(timezone.utc)
    empty = series_buckets([], now=now, window=selected, tz_offset_min=tz_offset_min)
    store = get_route_store(require=False)
    if store is None:
        return JSONResponse(
            {"window": selected, "total": 0, "buckets": empty}
        )
    since = str(empty[0]["start"])

    def _load() -> list[str]:
        times: list[str] = []
        offset = 0
        page_size = 1000
        while offset < 20000:
            page = store.list_triggered_notification_times(
                trigger_id,
                since=since,
                limit=page_size,
                offset=offset,
            )
            times.extend(page)
            if len(page) < page_size:
                break
            offset += len(page)
        return times

    try:
        times = await asyncio.to_thread(_load)
    except Exception as exc:  # noqa: BLE001
        logger.warning("trigger series load failed trigger=%s: %s", trigger_id, exc)
        return JSONResponse({"error": "trigger events unavailable"}, status_code=502)
    buckets = series_buckets(
        times,
        now=now,
        window=selected,
        tz_offset_min=tz_offset_min,
    )
    return JSONResponse(
        {
            "window": selected,
            "total": sum(int(bar["count"]) for bar in buckets),
            "buckets": buckets,
        }
    )


@router.get("/api/triggers/{trigger_id}/runs")
@router.get("/api/strategies/{trigger_id}/runs")
async def trigger_runs(
    trigger_id: str,
    user: AuthedUser = Depends(get_current_user),
    limit: int | None = None,
    offset: int = 0,
):
    """Orchestrator runs (wake events + decisions) for one trigger.

    Supports ``limit`` / ``offset`` for paginated UI loads. When ``limit`` is
    set, fetches ``limit + 1`` rows so the response can include ``has_more``.
    """
    from persistence import get_ledger
    from triggers.store import find_trigger_by_id

    link = find_trigger_by_id(trigger_id)
    if link is None or link.user_id != user.user_id:
        return JSONResponse({"error": "trigger not found"}, status_code=404)
    start = max(0, int(offset or 0))
    page_limit = None if limit is None else max(0, int(limit))
    fetch_limit = None if page_limit is None else page_limit + 1
    rows = get_ledger().list_runs(
        user.user_id,
        trigger_id=trigger_id,
        limit=fetch_limit,
        offset=start,
        slim=True,
    )
    has_more = False
    if page_limit is not None:
        has_more = len(rows) > page_limit
        rows = rows[:page_limit]
    return JSONResponse(
        {
            "runs": [r.to_dict() for r in rows],
            "limit": page_limit,
            "offset": start,
            "has_more": has_more,
        }
    )


