"""Order resolve, submit, cancel, get, and redeem.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import (
    AgentRegistry,
    Any,
    JSONResponse,
    Request,
    _authorize_execution,
    _authorize_wake_callback,
    asyncio,
    logger,
    time,
    zep,
)

router = APIRouter()

def _execution_error(exc: BaseException) -> JSONResponse:
    """Map a refusal to a code the sandbox can re-raise as the same exception."""
    from trading.execution_errors import error_scope_for
    from trading.executor import error_code_for

    code = error_code_for(exc)
    status = 502 if code == "execution_failed" else 409
    if code == "execution_failed":
        logger.exception("live execution failed")
    else:
        logger.warning("live execution refused (%s): %s", code, exc)
    body = {"error": str(exc), "code": code}
    scope = error_scope_for(exc)
    if scope:
        body["scope"] = scope
    return JSONResponse(body, status_code=status)


async def _execution_body(request: Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return None
    return body if isinstance(body, dict) else None


async def _push_and_notify(
    registry,
    *,
    user_id: str,
    agent_id: str,
    events: list | None,
    patches: list[dict],
    pre_snapshots: dict[str, dict],
    run_id: str = "",
    trigger_id: str = "",
) -> JSONResponse | None:
    """Push the post-write book to the dispatcher, then schedule Telegram.

    Returns an error JSONResponse when the dispatcher refused the snapshot.
    """
    from agents.lifecycle import push_current_open_positions
    from fleet.ingestion_client import ingestion_base_url
    from fleet.route_store import get_route_store

    delivered = await asyncio.to_thread(
        push_current_open_positions,
        registry,
        user_id=user_id,
        agent_id=agent_id,
    )
    if not delivered and (
        ingestion_base_url() or get_route_store(require=False) is not None
    ):
        return JSONResponse(
            {"error": "dispatcher did not accept the position snapshot"},
            status_code=502,
        )
    try:
        from notifications.telegram_delivery import schedule_payload_notifications

        event_rows: list[dict] = []
        for event in events or []:
            if isinstance(event, dict):
                event_rows.append(event)
            else:
                to_dict = getattr(event, "to_dict", None)
                if callable(to_dict):
                    row = to_dict()
                    if isinstance(row, dict):
                        event_rows.append(row)
        schedule_payload_notifications(
            user_id=user_id,
            agent_id=agent_id,
            run_id=str(run_id or ""),
            trigger_id=str(trigger_id or ""),
            events=event_rows,
            patches=patches,
            pre_snapshots=pre_snapshots,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram notify schedule failed: %s", exc)
    return None


async def _book_paper_intent(
    registry, config, intent, *, run_id: str = "", trigger_id: str = ""
) -> tuple[dict | None, JSONResponse | None]:
    """Book a paper wake's intent here, then push the book and notify.

    Returns ``(booked, None)`` on success — the rows the sandbox folds into its
    local book — or ``(None, error)``. The dispatcher has the new book before
    this returns, so the sandbox never waits on a book the CP has not pushed.
    """
    from agents.config import normalize_trading_mode
    from agents.settlement import book_paper_intent

    if normalize_trading_mode(getattr(config, "trading_mode", "paper")) != "paper":
        return None, JSONResponse({"error": "agent is not in paper mode"}, status_code=409)
    booking = await asyncio.to_thread(
        book_paper_intent, registry, config, intent, run_id=run_id, trigger_id=trigger_id
    )
    if booking.changed:
        failed = await _push_and_notify(
            registry,
            user_id=intent.user_id,
            agent_id=intent.agent_id,
            events=booking.events,
            patches=booking.patches,
            pre_snapshots=booking.pre_snapshots,
            run_id=run_id,
            trigger_id=trigger_id,
        )
        if failed is not None:
            return None, failed
    return booking.to_response(), None


@router.post("/api/internal/trading/paper-intents")
async def internal_trading_paper_intents(request: Request):
    """Sandbox → control plane: book a paper intent and return the booked rows.

    The paper counterpart of ``/orders``: a real request/response, because the
    sandbox's local book moves only with what the CP booked. Called mid-wake
    (a resolution, a book exit) and at commit. No metering, no run row.
    """
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    body = await _execution_body(request)
    if body is None or not isinstance(body.get("execution_intent"), dict):
        return JSONResponse({"error": "execution_intent is required"}, status_code=400)
    registry, config, denied = await _authorize_execution(request, body)
    if denied is not None:
        return denied
    from contracts.runtime.orders import OrderIntentV1

    try:
        intent = OrderIntentV1.from_dict(body["execution_intent"])
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=400)
    if intent.trading_mode != "paper":
        return JSONResponse({"error": "not a paper intent"}, status_code=400)
    if (intent.user_id, intent.agent_id) != (config.user_id, config.agent_id):
        return JSONResponse({"error": "intent identity does not match the agent"}, status_code=400)
    try:
        booked, failed = await _book_paper_intent(
            registry,
            config,
            intent,
            run_id=str(body.get("run_id") or ""),
            trigger_id=str(body.get("trigger_id") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("paper intent booking failed")
        return JSONResponse({"error": str(exc)}, status_code=502)
    if failed is not None:
        return failed
    return JSONResponse({"ok": True, "booked": booked})


@router.post("/api/internal/trading/resolve-market")
async def internal_trading_resolve_market(request: Request):
    """Resolve condition_id + YES/NO → token id and venue constraints."""
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    body = await _execution_body(request)
    if body is None:
        return JSONResponse({"error": "invalid body"}, status_code=400)
    registry, config, denied = await _authorize_execution(request, body)
    if denied is not None:
        return denied
    from trading.executor import LocalExecutor

    condition_id = str(body.get("condition_id") or "").strip()
    side = str(body.get("side") or "yes").strip()
    if not condition_id:
        return JSONResponse({"error": "condition_id is required"}, status_code=400)
    try:
        market = await LocalExecutor(registry).resolve_market(
            config, condition_id=condition_id, side=side
        )
    except Exception as exc:  # noqa: BLE001
        return _execution_error(exc)
    return JSONResponse({"ok": True, "market": market.model_dump(mode="json")})


async def _commit_live_entry(
    *,
    registry: Any,
    config: Any,
    record: Any,
    requested: Any,
    position_raw: dict[str, Any],
    trigger_id: str,
    run_id: str,
    conviction: Any,
) -> None:
    """Fold an entry result into the authoritative book and publish it.

    The caller has already applied all live-execution gates and obtained the
    venue record.  From this point onward no sandbox state participates: this
    process builds the patch/event, persists the position, and puts the full
    post-commit book in the durable dispatcher outbox.
    """
    from decimal import Decimal

    from contracts.runtime.run import new_id
    from persistence.domain import PositionEvent
    from contracts.runtime.position import SimulatedPosition
    from trading.live import _apply_fill, _maybe_place_target_sell, _record_entry_fill

    position = SimulatedPosition.from_dict(dict(position_raw))
    if position.agent_id and position.agent_id != config.agent_id:
        raise ValueError("entry position agent does not match authenticated agent")
    position.user_id = config.user_id
    position.agent_id = config.agent_id
    # The row names the wake that opened it, so the position's detail shows
    # that run's reasoning. Only the PositionEvent below carried it, and those
    # events are not stored in Supabase, so the panel had to guess the run.
    if run_id and not position.entry_run_id:
        position.entry_run_id = run_id
    if not (position_raw.get("position_id") or position_raw.get("id")):
        position.position_id = f"sim-{position.idempotency_key}"
    positions = await asyncio.to_thread(registry.list_simulated_positions, agent_id=config.agent_id)
    stored = next((p for p in positions if (
        (position.idempotency_key and p.idempotency_key == position.idempotency_key)
        or (record.exchange_order_id and p.exchange_order_id == record.exchange_order_id)
    )), None)
    already_booked = stored is not None
    # A publication retry must neither reopen a closed row nor overwrite a
    # partial exit, later fill, or adjustment with the original entry draft.
    if already_booked:
        from agents.lifecycle import push_current_open_positions

        if not await asyncio.to_thread(
            push_current_open_positions, registry, user_id=config.user_id, agent_id=config.agent_id
        ):
            raise RuntimeError("dispatcher did not accept the position snapshot")
        return
    if record.ended_unfilled:
        # The intent processor refuses such a record before calling, so only the
        # sandbox ``entry`` route gets here. A failure to record raises, which
        # keeps its outbox row pending until the run exists.
        from trading.intent_processor import record_entry_refusal

        await record_entry_refusal(
            config, record, key=position.idempotency_key or record.id,
            condition_id=position.condition_id, run_id=run_id, trigger_id=trigger_id,
        )
        return
    position.live_order_status = _apply_fill(
        position, record, requested=Decimal(str(requested))
    )
    _record_entry_fill(position, record)

    # A take-profit is an order placement too, so it belongs to the same
    # control-plane commit rather than being returned for the sandbox to place.
    # A failed placement never rolls the confirmed inventory back; a later
    # adjustment places the sell.
    from types import SimpleNamespace

    from trading.executor import LocalExecutor

    refused_targets: list[Any] = []
    target_errors: list[Exception] = []
    if not position.target_sell_order_id:
        position.target_sell_order_id = await _maybe_place_target_sell(
            SimpleNamespace(config=config), LocalExecutor(registry), position,
            on_refused=refused_targets.append, on_error=target_errors.append,
        )

    patch = position.to_dict()
    patch.update(
        {
            "_kind": "open",
            "user_id": config.user_id,
            "agent_id": config.agent_id,
            "trigger_id": trigger_id,
        }
    )
    event = PositionEvent(
        position_event_id=new_id("pe"),
        position_id=position.position_id,
        user_id=config.user_id,
        agent_id=config.agent_id,
        event_type="opened",
        trigger_id=trigger_id,
        run_id=run_id,
        price=position.entry_price,
        stake_usd=position.stake_usd,
        conviction=float(conviction) if conviction is not None else None,
        detail={
            "live_order_status": position.live_order_status,
            "exchange_order_id": position.exchange_order_id,
            "filled_shares": float(record.filled_size),
            "requested_shares": float(requested),
            "limit_price": str(record.price) if record.price is not None else "",
        },
    )
    await asyncio.to_thread(registry.apply_position_patch, patch)
    # Reported before publication: a publication retry returns early above.
    if refused_targets or target_errors:
        from trading.intent_processor import record_target_refusal

        stored = await record_target_refusal(
            config, refused_targets[0] if refused_targets else target_errors[0], position_id=position.position_id,
            run_id=run_id, trigger_id=trigger_id,
        )
        if not stored:
            # Usually the run is not saved yet (a wake saves it at its end). It
            # cannot be retried from here: a retry of this commit returns early,
            # the position being booked. The position has a take-profit in its
            # plan and no sell, so the restore pass places it again, and tells
            # the owner if that is refused too.
            logger.warning(
                "take-profit refusal not recorded position_id=%s; the restore pass will retry it",
                position.position_id,
            )

    from agents.lifecycle import push_current_open_positions
    from fleet.ingestion_client import ingestion_base_url
    from fleet.route_store import get_route_store

    delivered = await asyncio.to_thread(
        push_current_open_positions,
        registry,
        user_id=config.user_id,
        agent_id=config.agent_id,
    )
    if (
        not delivered
        and (ingestion_base_url() or get_route_store(require=False) is not None)
    ):
        raise RuntimeError("dispatcher did not accept the position snapshot")

    # The notification subsystem writes its own durable activity row before
    # sending. It is intentionally after the position commit: UI delivery can
    # fail or retry without changing the authoritative book.
    try:
        from notifications.telegram_delivery import schedule_payload_notifications

        schedule_payload_notifications(
            user_id=config.user_id,
            agent_id=config.agent_id,
            run_id=run_id,
            trigger_id=trigger_id,
            events=[event.to_dict()],
            patches=[patch],
            pre_snapshots={},
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("control-plane entry notification scheduling failed: %s", exc)

    try:
        from agents.agent_stream import publish as publish_agent_event

        await publish_agent_event(
            config.agent_id,
            {
                "type": "position_committed",
                "position_id": position.position_id,
                "position_version": position.position_version,
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("control-plane entry UI publish failed: %s", exc)


#: How long a refused entry waits for its run to be stored before its outbox row
#: is closed. A wake saves its run within minutes; one that died never will.
_REFUSAL_REPORT_WINDOW_S = 3600.0


#: Order keys already reported because their uncertain state could not be stored.
_quarantine_reported: set[str] = set()


async def _report_uncertain_commit(row: dict[str, Any], key: str, error: str) -> bool:
    from contracts.runtime.orders import OrderIntentV1
    from trading.intent_processor import report_uncertain_order

    entry = row.get("entry") if isinstance(row.get("entry"), dict) else {}
    return await report_uncertain_order(
        OrderIntentV1(
            intent_id=key, user_id=str(row.get("user_id") or ""),
            agent_id=str(row.get("agent_id") or ""), trading_mode="live",
            context={"run_id": str(entry.get("run_id") or ""),
                     "trigger_id": str(entry.get("trigger_id") or "")},
            operations=[{"operation_id": key, "kind": "enter"}],
        ),
        error,
    )


async def _process_pending_order_commits(*, limit: int = 100) -> None:
    """Drain persisted entry intents; only this process retries venue submission."""
    from trading.intent_processor import _age_seconds
    from agents.store import AgentRegistry
    from fleet.route_store import get_route_store
    from trading.domain.models import OrderRequest
    from trading.executor import LocalExecutor

    store = get_route_store(require=False)
    if store is None:
        return
    rows = await asyncio.to_thread(store.list_pending_order_commits, limit=limit)
    for candidate in rows:
        key = str(candidate.get("idempotency_key") or "").strip()
        row = await asyncio.to_thread(store.claim_order_commit, key)
        if row is None:
            continue
        lease_token = row["lease_token"]
        record = None
        try:
            user_id = str(row.get("user_id") or "").strip()
            agent_id = str(row.get("agent_id") or "").strip()
            order_raw = row.get("order_request")
            entry = row.get("entry")
            if not key or not user_id or not agent_id or not isinstance(order_raw, dict):
                raise ValueError("invalid persisted order commit")
            if not isinstance(entry, dict) or not isinstance(entry.get("position"), dict):
                raise ValueError("invalid persisted entry draft")
            registry = AgentRegistry(user_id, zep=zep)
            config = registry.get(agent_id)
            if config is None:
                raise ValueError("agent no longer exists")
            order = OrderRequest.model_validate(order_raw)
            if order.idempotency_key != key:
                raise ValueError("persisted order idempotency key mismatch")
            stake = row.get("stake_usd")
            # The control plane admitted this intent while it was fresh, before
            # writing the outbox row. Its retry must retain that admission
            # rather than later treating a restart delay as permission for a
            # sandbox retry (or as a new, stale decision).
            submitted_order = order.model_copy(update={"expires_at": None})
            record = await LocalExecutor(registry).execute_order(
                config, submitted_order, stake_usd=float(stake) if stake is not None else None
            )
            await _commit_live_entry(
                registry=registry,
                config=config,
                record=record,
                requested=order.size,
                position_raw={**entry["position"], "idempotency_key": key},
                trigger_id=str(entry.get("trigger_id") or ""),
                run_id=str(entry.get("run_id") or ""),
                conviction=entry.get("conviction"),
            )
            await asyncio.to_thread(store.mark_order_commit_complete, key, lease_token=lease_token)
        except Exception as exc:  # noqa: BLE001
            # Retry bookkeeping from the durable submission result. An unknown
            # venue outcome is never permission to submit a fresh order.
            logger.exception("control-plane order commit failed key=%s", key)
            if key:
                from trading.submissions import SubmissionUncertain

                if isinstance(exc, SubmissionUncertain):
                    import time

                    from trading.intent_processor import (
                        UNCERTAIN_ORDER_ATTEMPTS,
                        uncertain_error,
                        uncertain_order_settled,
                        uncertain_since,
                    )

                    attempts = int(row.get("uncertain_attempt_count") or 0) + 1
                    since = uncertain_since(row.get("last_error"))
                    if since is None:
                        since = time.time()  # the first uncertain attempt of this run
                    set_aside = reported = False
                    if attempts >= UNCERTAIN_ORDER_ATTEMPTS:
                        logger.critical("order commit requires venue reconciliation key=%s: %s", key, exc)
                        reported = await _report_uncertain_commit(row, key, str(exc))
                        # Unreported, it stays pending so the report is tried
                        # again; a retry replays the journal, never re-sends.
                        set_aside = uncertain_order_settled(attempts, reported, time.time() - since)
                    try:
                        await asyncio.to_thread(store.mark_order_commit_uncertain, key,
                                                lease_token=lease_token, attempt_count=attempts,
                                                error=uncertain_error(since, exc), set_aside=set_aside)
                    except Exception as mark_exc:  # noqa: BLE001
                        logger.exception("could not quarantine uncertain order key=%s", key)
                        # The count cannot be stored because its column is not
                        # there (the migration is not applied), so the report
                        # above would never come. Say so now, once, rather than
                        # loop in silence. Any other failure is transient: the
                        # normal threshold still applies.
                        if (
                            "uncertain_attempt_count" in str(mark_exc)
                            and not reported
                            and key not in _quarantine_reported
                        ):
                            if len(_quarantine_reported) > 4096:
                                _quarantine_reported.clear()
                            if await _report_uncertain_commit(row, key, str(exc)):
                                _quarantine_reported.add(key)
                    continue
                # A dead order has nothing to book, only a refusal to report. Past
                # the window the row is closed so it cannot crowd out later ones.
                # Any other failure retries: the venue may hold an order.
                give_up = (
                    record is not None
                    and record.ended_unfilled
                    and (_age_seconds(row.get("created_at")) or 0.0) > _REFUSAL_REPORT_WINDOW_S
                )
                mark = store.mark_order_commit_rejected if give_up else store.mark_order_commit_attempt
                try:
                    await asyncio.to_thread(mark, key,
                                            lease_token=lease_token, error=str(exc)[:500])
                except Exception as mark_exc:  # noqa: BLE001
                    logger.warning("order commit attempt mark failed key=%s: %s", key, mark_exc)


def _order_response(record: Any) -> dict[str, Any]:
    """The order route's reply. A refused order is a journalled FAILED record, not
    an error, so a caller that reads only ``ok`` would take it for placed: the
    refusal is stated outright."""
    payload: dict[str, Any] = {"ok": True, "record": record.model_dump(mode="json")}
    if record.ended_unfilled:
        payload["refused"] = True
        payload["reason"] = record.refusal_message
    return payload


@router.post("/api/internal/trading/orders")
async def internal_trading_submit_order(request: Request):
    """Submit one CLOB order on behalf of a live agent.

    Sandboxes that include an ``entry`` payload receive only an acceptance.  In
    that path this control plane owns the venue record, position mutation, and
    dispatcher publication; legacy callers without ``entry`` retain the raw
    order-record response for administrative operations.
    """
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    body = await _execution_body(request)
    if body is None:
        return JSONResponse({"error": "invalid body"}, status_code=400)
    registry, config, denied = await _authorize_execution(request, body)
    if denied is not None:
        return denied
    from pydantic import ValidationError
    from trading.domain.models import OrderRequest
    from trading.executor import LocalExecutor

    raw = body.get("request")
    if not isinstance(raw, dict):
        return JSONResponse({"error": "request is required"}, status_code=400)
    try:
        order = OrderRequest.model_validate(raw)
    except ValidationError as exc:
        return JSONResponse({"error": f"invalid order request: {exc}"}, status_code=400)
    stake = body.get("stake_usd")
    entry = body.get("entry")
    if isinstance(entry, dict):
        raw_position = entry.get("position")
        idempotency_key = str(order.idempotency_key or "").strip()
        if not isinstance(raw_position, dict):
            return JSONResponse({"error": "entry.position is required"}, status_code=400)
        if not idempotency_key:
            return JSONResponse(
                {"error": "entry orders require an idempotency_key"}, status_code=400
            )
        if order.expires_at is not None and float(order.expires_at) < time.time():
            from trading.domain.models import OrderExpiredError

            return _execution_error(OrderExpiredError("order intent expired before control-plane admission"))
        from fleet.route_store import get_route_store

        store = get_route_store(require=False)
        if store is not None:
            try:
                await asyncio.to_thread(
                    store.enqueue_order_commit,
                    idempotency_key=idempotency_key,
                    user_id=config.user_id,
                    agent_id=config.agent_id,
                    order_request=order.model_dump(mode="json"),
                    stake_usd=float(stake) if stake is not None else None,
                    entry=entry,
                )
                # Best effort for low latency. Whether it completes now or on
                # the retry loop, only the control plane owns the retry.
                await _process_pending_order_commits(limit=100)
            except Exception as exc:  # noqa: BLE001
                return _execution_error(exc)
            return JSONResponse({"ok": True, "accepted": True})

        # Standalone development has no durable route store. Keep its direct
        # execution seam, while production always takes the durable path above.
        try:
            record = await LocalExecutor(registry).execute_order(
                config,
                order,
                stake_usd=float(stake) if stake is not None else None,
            )
            await _commit_live_entry(
                registry=registry,
                config=config,
                record=record,
                requested=order.size,
                position_raw={**raw_position, "idempotency_key": idempotency_key},
                trigger_id=str(entry.get("trigger_id") or ""),
                run_id=str(entry.get("run_id") or ""),
                conviction=entry.get("conviction"),
            )
        except Exception as exc:  # noqa: BLE001
            return _execution_error(exc)
        return JSONResponse({"ok": True, "accepted": True})

    try:
        record = await LocalExecutor(registry).execute_order(
            config,
            order,
            stake_usd=float(stake) if stake is not None else None,
        )
    except Exception as exc:  # noqa: BLE001
        return _execution_error(exc)
    logger.info(
        "live order agent_id=%s token_id=%s side=%s status=%s filled=%s",
        config.agent_id,
        order.token_id,
        order.side,
        record.status.value,
        record.filled_size,
    )
    return JSONResponse(_order_response(record))


@router.post("/api/internal/trading/orders/cancel")
async def internal_trading_cancel_order(request: Request):
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    body = await _execution_body(request)
    if body is None:
        return JSONResponse({"error": "invalid body"}, status_code=400)
    registry, config, denied = await _authorize_execution(request, body)
    if denied is not None:
        return denied
    from trading.executor import LocalExecutor

    order_id = str(body.get("order_id") or "").strip()
    if not order_id:
        return JSONResponse({"error": "order_id is required"}, status_code=400)
    try:
        result = await LocalExecutor(registry).cancel_order(config, order_id)
    except Exception as exc:  # noqa: BLE001
        return _execution_error(exc)
    return JSONResponse({"ok": True, "result": result.model_dump(mode="json")})


@router.post("/api/internal/trading/orders/get")
async def internal_trading_get_order(request: Request):
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    body = await _execution_body(request)
    if body is None:
        return JSONResponse({"error": "invalid body"}, status_code=400)
    registry, config, denied = await _authorize_execution(request, body)
    if denied is not None:
        return denied
    from trading.executor import LocalExecutor

    order_id = str(body.get("order_id") or "").strip()
    if not order_id:
        return JSONResponse({"error": "order_id is required"}, status_code=400)
    try:
        record = await LocalExecutor(registry).get_order(config, order_id)
    except Exception as exc:  # noqa: BLE001
        return _execution_error(exc)
    return JSONResponse(
        {"ok": True, "record": record.model_dump(mode="json") if record else None}
    )


@router.post("/api/internal/trading/redeem")
async def internal_trading_redeem(request: Request):
    """Claim proceeds on a resolved market. False means still unsettled."""
    denied = _authorize_wake_callback(request)
    if denied is not None:
        return denied
    body = await _execution_body(request)
    if body is None:
        return JSONResponse({"error": "invalid body"}, status_code=400)
    registry, config, denied = await _authorize_execution(request, body)
    if denied is not None:
        return denied
    from trading.executor import LocalExecutor

    condition_id = str(body.get("condition_id") or "").strip()
    if not condition_id:
        return JSONResponse({"error": "condition_id is required"}, status_code=400)
    try:
        redeemed = await LocalExecutor(registry).redeem(config, condition_id=condition_id)
    except Exception as exc:  # noqa: BLE001
        return _execution_error(exc)
    return JSONResponse({"ok": True, "redeemed": redeemed})

