"""Dispatcher reconciliation and run callbacks.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import (
    AgentRegistry,
    JSONResponse,
    Request,
    _authorize_wake_callback,
    asyncio,
    logger,
)

router = APIRouter()


def _config_is_substantive(config: object) -> bool:
    """Whether this ``AgentConfig`` describes a real agent or is a shell.

    Not "is the snapshot non-empty": ``config_snapshot_from_mapping`` emits a
    fixed key set and is never empty, so that test passes for everything.
    And not merely "is it not None": ``SupabaseAgentStore.load``'s fallback
    path seeds ``{"config": {}}`` when the joined read degrades, which yields
    a fully-defaulted AgentConfig for an agent whose config row is null.
    Treating that as real is how a defaults blob gets written over the null.
    """
    if config is None:
        return False
    name = str(getattr(config, "name", "") or "").strip()
    if not name:
        return False
    return bool(
        str(getattr(config, "user_prompt", "") or "").strip()
        or str(getattr(config, "model", "") or "").strip()
        or list(getattr(config, "graphs", None) or [])
    )


@router.post("/api/internal/reconcile-routes")
async def internal_reconcile_routes(request: Request):
    """Re-upsert enabled trigger→sandbox routes for Active healthy agents.

    Ops recovery after stale-prune empties the ingestion mapping while agents
    are still Active with live sandboxes.

    Body: ``{"user_id": "..."}`` or
    ``{"user_id": "...", "agent_ids": ["agent-...", ...]}``.
    """
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    user_id = str(body.get("user_id") or "").strip()
    if not user_id:
        return JSONResponse({"error": "user_id is required"}, status_code=400)
    raw_ids = body.get("agent_ids")
    agent_ids: list[str] | None = None
    if isinstance(raw_ids, list):
        agent_ids = [str(a).strip() for a in raw_ids if str(a).strip()]
    from agents.lifecycle import reconcile_active_agent_routes

    try:
        summary = await asyncio.to_thread(
            reconcile_active_agent_routes,
            user_id=user_id,
            agent_ids=agent_ids,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("reconcile-routes failed")
        return JSONResponse({"error": str(exc)}, status_code=502)
    return JSONResponse({"ok": True, **summary})


@router.post("/api/internal/orchestrator-runs/check-batch")
async def internal_orchestrator_run_check_batch(request: Request):
    """Sandbox → control-plane restart-requeue idempotency check.

    Given (trigger_id, event_id) pairs recovered from a sandbox's on-disk wake
    queue after a process restart, return the subset that already have a
    persisted run — those wakes already committed a decision and must be
    dropped rather than re-run from scratch (a fresh LLM call would produce
    an independent second decision, not a replay of the first). See
    ``main.py::_requeue_reloaded_envelopes``.

    Registered before ``/{event_id}`` below on purpose: that route's
    single-segment wildcard would otherwise swallow this path first, with
    ``event_id="check-batch"``.
    """
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    body = await request.json()
    if not isinstance(body, dict) or not isinstance(body.get("pairs"), list):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    pairs = [
        (str(p.get("trigger_id") or "").strip(), str(p.get("event_id") or "").strip())
        for p in body["pairs"]
        if isinstance(p, dict) and str(p.get("event_id") or "").strip()
    ]
    if not pairs:
        return JSONResponse({"ok": True, "existing": []})
    from persistence import get_runs_existing

    try:
        existing = await asyncio.to_thread(get_runs_existing, pairs)
    except Exception as exc:  # noqa: BLE001
        logger.exception("orchestrator run check-batch failed")
        return JSONResponse({"error": str(exc)}, status_code=502)
    return JSONResponse(
        {
            "ok": True,
            "existing": [{"trigger_id": t, "event_id": e} for t, e in sorted(existing)],
        }
    )


@router.post("/api/internal/orchestrator-runs/{event_id}")
async def internal_orchestrator_run_persist(
    event_id: str,
    request: Request,
):
    """Sandbox → control-plane run ledger write (sandboxes stay credential-less)."""
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    from persistence import RunPayload, persist_run_payload

    try:
        payload = RunPayload.from_dict(body)
        # Ensure event_id from path wins for idempotency.
        if not payload.run.event_id:
            payload.run.event_id = event_id
        if payload.execution_intent is not None:
            from contracts.runtime.orders import OrderIntentV1

            intent = OrderIntentV1.from_dict(payload.execution_intent)
            if intent.user_id != payload.run.user_id or intent.agent_id != payload.run.agent_id:
                raise ValueError("execution intent identity does not match persisted run")
        # Blocking HTTP to Supabase (and the billing RPC behind it): off the
        # event loop, like the sibling routes, so one slow write cannot stall
        # every other request this process is serving.
        run = await asyncio.to_thread(persist_run_payload, payload)
        # A proposal is user-visible only after the exact run that produced it
        # is durable. Same-run retries are safe: notification_id includes the
        # decision id and the outbox insert owns de-duplication. If a duplicate
        # event arrived with a different run id, persist_run_payload returned
        # the canonical earlier run and this callback must not invent alerts
        # for decisions that were not stored.
        if run.run_id == payload.run.run_id:
            try:
                from notifications.telegram_delivery import (
                    schedule_proposal_notifications,
                )

                decisions = list(payload.decisions)
                seen_ids = {decision.decision_id for decision in decisions}
                if (
                    payload.decision is not None
                    and payload.decision.decision_id not in seen_ids
                ):
                    decisions.append(payload.decision)
                schedule_proposal_notifications(
                    user_id=run.user_id,
                    agent_id=run.agent_id,
                    run_id=run.run_id,
                    trigger_id=run.trigger_id,
                    decisions=[decision.to_dict() for decision in decisions],
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("trade proposal notification schedule failed: %s", exc)
        # A paper intent was booked at commit, through
        # /api/internal/trading/paper-intents; the run only records it.
        if payload.execution_intent is not None and intent.trading_mode == "live":
            # The report is the one-way worker boundary.  Validate and persist
            # the high-level intent before scheduling any CLOB work; the
            # response below deliberately contains no execution result.
            from trading.intent_processor import (
                enqueue_execution_intent,
                schedule_execution_intent_drain,
            )

            # A failure here answers 502 and the worker re-delivers; the run
            # write is idempotent and the enqueue ignores a duplicate intent_id,
            # so the run and its live intent converge instead of one being lost.
            await asyncio.to_thread(enqueue_execution_intent, payload.execution_intent)
            schedule_execution_intent_drain()
        if run.agent_id:
            from agents.agent_stream import publish as publish_agent_event

            await publish_agent_event(
                run.agent_id,
                {"type": "run_persisted", "run_id": run.run_id, "event_id": event_id},
            )
        # UI hygiene: format multilingual/noisy event copy in the background.
        # Detached from agent OTel context; must not appear on agent traces.
        try:
            from agents.event_formatter import schedule_event_formatting

            details = (
                run.event_details
                if isinstance(run.event_details, dict)
                else payload.run.event_details
            )
            schedule_event_formatting(
                run_id=str(run.run_id or ""),
                event_details=details if isinstance(details, dict) else {},
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("event format schedule failed: %s", exc)
        return JSONResponse(
            {
                "ok": True,
                "run_id": run.run_id,
                "event_id": event_id,
                # False when this event already had a run (a re-run); the
                # worker treats either as acknowledged.
                "inserted": run.run_id == payload.run.run_id,
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("orchestrator run persist failed")
        return JSONResponse({"error": str(exc)}, status_code=502)


@router.post("/api/internal/agents/{agent_id}/unservable")
async def internal_agent_unservable(agent_id: str, request: Request):
    """The event dispatcher reports it cannot serve this agent.

    A report, not a command. The dispatcher knows one thing nobody else can
    -- that an agent is routed, was asked to run, and has no config to run
    with -- but it reads the same tables this does, so its claim is a hint
    and this handler re-derives it. A dispatcher that is simply wrong gets a
    200 saying so and changes nothing.

    Three outcomes:

    * **resolvable** — the config is really there. Refuse and say why.
    * **config** — the config row exists but is unusable. Ordinary pause.
    * **orphan** — no usable config at all. ``pause_agent_runtime`` needs an
      ``AgentConfig`` it cannot have, so tear the routes down by hand instead.
      Disabling the route rows is the part that matters: it is what stops the
      dispatcher's next hydrate re-adding the agent and asking again forever.
    """
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    aid = str(agent_id or "").strip()
    if not aid:
        return JSONResponse({"error": "agent_id is required"}, status_code=400)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    reason = str(body.get("reason") or "unspecified").strip()

    from billing.cp_wallet import PAUSE_UNHEALTHY
    from fleet.route_store import RouteStoreError, get_route_store

    store = get_route_store(require=False)

    # The dispatcher cannot send user_id -- its route map is
    # provider_strategy_id -> {agent_id} and the config it would have read it
    # from is the missing thing. Resolve it here, preferring the route rows
    # because they are also what has to be disabled.
    user_ids: list[str] = []
    hinted = str(body.get("user_id") or "").strip()
    if hinted:
        user_ids.append(hinted)
    if store is not None:
        try:
            for uid in store.user_ids_for_agent_routes(aid):
                if uid not in user_ids:
                    user_ids.append(uid)
        except RouteStoreError as exc:
            logger.warning("unservable: route owner lookup failed agent=%s: %s", aid, exc)
    if not user_ids:
        logger.error(
            "unservable agent=%s reason=%s: no owner could be resolved; "
            "nothing to tear down", aid, reason,
        )
        return JSONResponse(
            {"ok": True, "paused": False, "branch": "unknown", "reason": "no owner"}
        )

    config = None
    owner = user_ids[0]
    for uid in user_ids:
        try:
            found = AgentRegistry(uid).get(aid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("unservable: registry read failed agent=%s: %s", aid, exc)
            continue
        if found is not None:
            config, owner = found, uid
            break

    if _config_is_substantive(config):
        logger.info(
            "unservable agent=%s refused: config resolves here, so the "
            "dispatcher's copy is stale rather than the row being gone", aid,
        )
        return JSONResponse(
            {"ok": True, "paused": False, "branch": "resolvable",
             "reason": "config resolvable"}
        )

    if config is not None and str(getattr(config, "status", "")).strip() == "Paused":
        already = True
    else:
        already = False

    # Orphan teardown, fence first, mirroring pause_agent_runtime's ordering.
    from agents.lifecycle import delete_agent_provider_strategies
    from fleet.ingestion_client import refresh_ingestion

    refresh_ingestion({"action": "remove_agent", "agent_id": aid})

    routes_disabled = 0
    disable_failed = False
    if store is not None:
        for uid in user_ids:
            try:
                routes_disabled += int(store.disable_agent_routes(uid, aid) or 0)
            except RouteStoreError as exc:
                disable_failed = True
                logger.warning(
                    "unservable: route disable failed agent=%s user=%s: %s",
                    aid, uid, exc,
                )
    for uid in user_ids:
        delete_agent_provider_strategies(uid, aid)

    status_written = False
    if store is not None and not already:
        try:
            status_written = bool(store.mark_agent_paused(owner, aid))
        except RouteStoreError as exc:
            logger.warning("unservable: status write failed agent=%s: %s", aid, exc)

    logger.error(
        "unservable agent=%s reason=%s: routes_disabled=%d status_written=%s "
        "pause_reason=%s (not persisted — it lives in the config blob)",
        aid, reason, routes_disabled, status_written, PAUSE_UNHEALTHY,
    )

    if disable_failed:
        # Leaving the rows enabled means the dispatcher re-adds the agent on
        # its next tick and reports again forever. Say so, so the caller's
        # report cooldown treats this as unfinished rather than done.
        return JSONResponse(
            {"ok": False, "paused": False, "branch": "orphan",
             "error": "route disable failed", "routes_disabled": routes_disabled},
            status_code=502,
        )
    return JSONResponse(
        {
            "ok": True,
            "paused": status_written or already,
            "already": already,
            "branch": "orphan",
            "routes_disabled": routes_disabled,
            "pause_reason": PAUSE_UNHEALTHY,
        }
    )
