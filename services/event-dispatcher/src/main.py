"""FastAPI entrypoint for the event dispatcher.

One service where there were two. It holds the NewsLiquid sockets, all five
agent maps, the free-slot table, the per-agent queues and the executor pool --
so a trigger frame becomes a wake POST without leaving the process.

This deploy is a single process. Every map is memory, so there is no
place to put a spare: the process hydrates from the control plane at
boot, adopts real occupancy from the sandboxes, and then dispatches
forever. A platform restart is recovered by the same boot ordering.

Ordering at boot is load-bearing and is why ``_on_boot`` exists rather than a
flag: load the maps, install the fleet, then adopt real occupancy from the
sandboxes, and only then start dispatching. Skipping the adopt step places
new wakes on threads that are already busy.
"""
from __future__ import annotations

from core.telemetry import enable_traceability

enable_traceability(service_name="conduence-event-dispatcher")

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any

from typing import TYPE_CHECKING

import hydrate
import standby

if TYPE_CHECKING:
    from repair import ConfigRepair
from dispatch import EventDispatcher
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from slots import DEFAULT_LEASE_TTL_S, DEFAULT_SLOTS_PER_NODE, SlotTable
from state import DispatcherState
from triggers.newsliquid_wss import NewsLiquidWSSPool

logger = logging.getLogger(__name__)

# App-level HTTP auth only. Callers of a private Blaxel agent send
# X-Blaxel-Authorization for the gateway; this is the app's own token.
AUTH_TOKEN = (os.getenv("EVENT_DISPATCHER_AUTH_TOKEN") or os.getenv("INGESTION_AUTH_TOKEN") or "").strip()

_started_at = time.time()
_dispatcher: EventDispatcher | None = None
_repair: "ConfigRepair | None" = None
_wss: NewsLiquidWSSPool | None = None
_tasks: list[asyncio.Task[None]] = []
_boot_task: asyncio.Task[None] | None = None
_boot_ready = False
_boot_error = ""
_heartbeat_sent = 0
_heartbeat_failed = 0
_heartbeat_last_status = 0


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _request_repair(agent_id: str) -> None:
    """Lazy hop so the dispatcher can be built before the repairer exists."""
    get_repair().request(agent_id)


async def _report_lost_wake(record: dict[str, Any]) -> bool:
    """A wake whose worker process died: give it a failed run row."""
    from control_plane import report_interrupted_run

    return await report_interrupted_run(record)


def get_repair() -> "ConfigRepair":
    """The one gate every fleet hydrate goes through.

    Boot, the reconcile tick, ``action=reload`` and an on-demand repair all
    end in ``load_into``, which finishes with two wholesale map swaps. Two of
    those interleaving is last-writer-wins across every tenant, so they share
    a single flight rather than each holding their own.
    """
    global _repair
    if _repair is None:
        from control_plane import report_unservable
        from repair import ConfigRepair

        dispatcher = get_dispatcher()

        async def _hydrate() -> dict[str, Any]:
            from hydrate_store import get_hydrate_store

            store = get_hydrate_store(require=False)
            if store is None:
                return {"read_ok": False}
            return await asyncio.to_thread(
                hydrate.load_into, dispatcher.state, store=store, cold=False
            )

        async def _report(agent_id: str, reason: str) -> bool:
            return await report_unservable(agent_id, reason)

        _repair = ConfigRepair(
            state=dispatcher.state,
            hydrate=_hydrate,
            drain=dispatcher._drain_agent,
            reporter=_report,
        )
    return _repair


def get_dispatcher() -> EventDispatcher:
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = EventDispatcher(
            state=DispatcherState(
                max_per_agent=_env_int("DISPATCH_QUEUE_MAX_PER_AGENT", 50),
                max_age_ms=_env_int("DISPATCH_QUEUE_MAX_AGE_S", 120) * 1000,
                default_max_slots=_env_int("AGENT_DEFAULT_MAX_SLOTS", 5),
            ),
            slot_table=SlotTable(
                lease_ttl_s=_env_float("SLOT_LEASE_TTL_S", DEFAULT_LEASE_TTL_S)
            ),
            auditor=_audit,
            repair=_request_repair,
            lost_wake=_report_lost_wake,
            pool_size=_env_int("DISPATCH_EXECUTORS", 16),
        )
    return _dispatcher


def _authorize(authorization: str | None, x_conduence_auth: str | None = None) -> None:
    """Accept the app token in ``Authorization`` or ``X-Conduence-Auth``.

    The Blaxel gateway strips ``Authorization`` before it reaches this app
    (2026-11-15), so callers also send the Bearer in ``X-Conduence-Auth``.
    """
    from contracts.security.service_auth import AuthResult, check_bearer

    result = check_bearer(AUTH_TOKEN, authorization, x_conduence_auth)
    if result is AuthResult.OK:
        return
    if result is AuthResult.UNCONFIGURED:
        raise HTTPException(status_code=503, detail="auth not configured")
    raise HTTPException(status_code=401, detail="unauthorized")


def _utc_received_stamp() -> str:
    """UTC ISO-8601 with millisecond precision.

    Second-grain stamps hid up to +/-1s of measurement error on the
    WSS-to-wake SLO, which is more than the whole latency budget.
    """
    now = time.time()
    millis = int((now - int(now)) * 1000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + ".%03dZ" % millis


# --- side effects, injected into the dispatcher -----------------------------


def _audit(row: dict[str, Any]) -> None:
    """In-process record of one dispatch decision.

    The dispatcher must not write the control-plane route store. Audit stays
    a log line so a lost wake is diagnosed without a PostgREST round trip
    on the placement path.
    """
    logger.info(
        "dispatch_audit agent=%s state=%s error=%s",
        row.get("agent_id") or "",
        row.get("state") or "",
        row.get("error") or "",
    )


def _load_config_snapshot(user_id: str, agent_id: str) -> dict[str, Any] | None:
    """Unused: production hydrate reads snapshots in batch via hydrate_store.

    Kept as the snapshot_loader injection so a test can still drive load_into.
    """
    del user_id, agent_id
    return None


async def _probe_sandbox(sandbox_name: str) -> list[dict[str, Any]]:
    """What one node reports it is currently running. Failover only."""
    from sandbox_client import running_wakes

    return await running_wakes(sandbox_name)


async def _refresh_fleet() -> int:
    """Re-install the node table from Blaxel's own sandbox listing.

    The roster and the occupancy probe are one question asked twice -- which
    sandboxes exist, and what is each one running -- so they share a tick.
    Reading the roster from the control plane's ``sandbox_pool`` table (which
    is what this replaced) meant the dispatcher could only see nodes an
    operator had provisioned a row for, and kept believing in rows whose VMs
    were gone.
    """
    from sandbox_client import list_pool_nodes

    rows = await list_pool_nodes()
    return hydrate.install_nodes(
        get_dispatcher().slots,
        rows,
        slots_per_node=_env_int("SANDBOX_POOL_SLOTS_PER_SANDBOX", DEFAULT_SLOTS_PER_NODE),
    )


# --- background loops -------------------------------------------------------


async def _on_boot() -> None:
    """Become dispatchable, in the only order that is safe.

    Maps first (nothing can be placed without a config), then install the
    persisted fleet, then adopt its real occupancy. Standby warming is not in
    this gate: a failed or slow sandbox must not prevent route updates for
    already-persisted workers. Accepting a frame before the adopt step would
    place wakes on threads other wakes are already using.
    """
    dispatcher = get_dispatcher()
    try:
        from hydrate_store import get_hydrate_store

        store = get_hydrate_store(require=False)
        if store is not None:
            summary = await asyncio.to_thread(
                hydrate.load_into,
                dispatcher.state,
                store=store,
                cold=True,
            )
            logger.info("hydrated at boot: routes=%s", summary)
    except Exception as exc:  # noqa: BLE001
        logger.error("hydrate at boot failed: %s", exc)

    try:
        logger.info("fleet installed at boot: nodes=%s", await _refresh_fleet())
    except Exception as exc:  # noqa: BLE001
        logger.error("fleet listing at boot failed; no capacity yet: %s", exc)

    try:
        await hydrate.adopt_occupancy(
            dispatcher.slots,
            probe=_probe_sandbox,
            now_s=time.time(),
            lease_ttl_s=dispatcher.slots.lease_ttl_s,
        )
        # The fresh map IS the truth now, so admission syncs wholesale to it.
        # Running wakes are whatever the adopt just installed in the slot
        # table; only the admitted-but-unplaced count starts from zero.
        dispatcher.state.reset_pending()
    except Exception as exc:  # noqa: BLE001
        logger.error("occupancy adopt failed; running with an empty slot table: %s", exc)


async def _reconcile_loop() -> None:
    """Re-read the AGENT maps on a tick, so a lost control-plane push self-heals.

    Routes, configs and books only. The fleet is not read here: it is not the
    control plane's to describe, and it moved to ``_occupancy_loop`` beside
    the probe that acts on it.
    """
    interval_s = max(1, _env_int("ROUTE_RECONCILE_SECONDS", 60))
    while True:
        await asyncio.sleep(interval_s)
        try:
            await get_repair().run()
        except Exception as exc:  # noqa: BLE001
            logger.warning("reconcile failed: %s", exc)


async def _occupancy_loop() -> None:
    """Poll the fleet and release slots from what the workers report.

    The completion POST is the fast release path; this poll is the backstop
    that turns crashes, lost POSTs and process restarts into freed slots. A
    node checklist here replaces anything the workers missed — wakes that no
    longer appear in a node's own ``/internal/running-wakes`` answer are
    finished or dead, and either way their slot is given back on this tick.
    Node-plug checks happen inside ``refresh_occupancy`` after consecutive
    probe failures.

    The roster is refreshed from Blaxel first, in its own try: a listing that
    fails must still leave the probe running against the fleet already
    installed, because the probe is the release path and skipping it strands
    finished wakes' slots for another full interval.
    """
    interval_s = max(5.0, _env_float("OCCUPANCY_POLL_SECONDS", 300.0))
    while True:
        await asyncio.sleep(interval_s)
        try:
            await _refresh_fleet()
        except Exception as exc:  # noqa: BLE001
            logger.warning("fleet listing failed; keeping live fleet: %s", exc)
        try:
            freed = await get_dispatcher().refresh_occupancy(_probe_sandbox)
            if freed["freed"]:
                logger.info("occupancy freed %d slot(s)", freed["freed"])
            if freed["failed"]:
                logger.warning("occupancy probes failed nodes=%s", freed["failed"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("occupancy poll failed: %s", exc)


async def _occupied_probe_loop() -> None:
    """Probe only the nodes holding slots, every ``OCCUPIED_PROBE_SECONDS``.

    Two jobs at once. The inbound request is a heartbeat a busy sandbox's own
    process cannot be relied on for (it may be the thing that froze), backing
    up the worker's keep-alive against Blaxel's inactivity standby. And the
    answer reconciles slots by event id, so a dead wake frees its slot in about
    30 s instead of waiting for the 300 s fleet poll. Idle nodes stay on that
    slower poll.
    """
    interval_s = max(5.0, _env_float("OCCUPIED_PROBE_SECONDS", 30.0))
    while True:
        await asyncio.sleep(interval_s)
        try:
            dispatcher = get_dispatcher()
            occupied = dispatcher.slots.occupied_nodes()
            if occupied:
                await dispatcher.refresh_occupancy(
                    _probe_sandbox, only=occupied, count_failures=False
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("occupied-node probe failed: %s", exc)


async def _drain_loop() -> None:
    """Hand free capacity to parked work on a short tick.

    Completions and polls drain the agent whose slot they freed. This catches
    what they cannot: an event requeued for ``pool_full``/``no_nodes`` whose
    agent has nothing running, so no completion of its own would ever come.
    """
    interval_s = max(1.0, _env_float("DRAIN_TICK_SECONDS", 5.0))
    while True:
        await asyncio.sleep(interval_s)
        try:
            get_dispatcher().drain_waiting()
        except Exception as exc:  # noqa: BLE001
            logger.warning("drain tick failed: %s", exc)


# --- standby mitigation ------------------------------------------------------


async def _self_heartbeat_loop() -> None:
    """Hold this replica resident so the NewsLiquid socket keeps being read.

    Why this exists at all is in ``standby.py``; the short version is that the
    platform counts only INBOUND requests as activity, so an outbound socket
    alone does not keep the process scheduled. Free-running for the process
    lifetime and deliberately ungated: unlike the worker's copy, there is no
    "am I busy" check, because idle is the state that must survive.

    A fresh client per tick, on purpose: a new connection is the closest
    available proxy for genuinely new inbound traffic.
    """
    global _heartbeat_sent, _heartbeat_failed, _heartbeat_last_status
    import httpx

    warned_no_url = False
    while True:
        await asyncio.sleep(standby.heartbeat_interval_s())
        if not standby.heartbeat_enabled():
            continue
        url = standby.self_url()
        if not url:
            if not warned_no_url:
                logger.warning(
                    "self-heartbeat: EVENT_DISPATCHER_URL unset — this replica "
                    "will be suspended between inbound requests and the "
                    "NewsLiquid feed will stall"
                )
                warned_no_url = True
            continue
        warned_no_url = False
        try:
            async with httpx.AsyncClient(timeout=standby.heartbeat_timeout_s()) as client:
                resp = await client.get(
                    f"{url}/health", headers=standby.gateway_headers()
                )
            _heartbeat_sent += 1
            # Only on a transition: at a 2s tick, warning per rejection would
            # bury the log it is meant to draw attention to. Worth a warning at
            # all because a ping the gateway turns away never reaches this
            # process, so the mitigation is off while still looking configured.
            if resp.status_code != _heartbeat_last_status:
                if resp.status_code != 200:
                    logger.warning(
                        "self-heartbeat rejected at the gateway: %s (auth=%s) — "
                        "replica will suspend and the NewsLiquid feed will stall",
                        resp.status_code,
                        standby.auth_fingerprint(),
                    )
                else:
                    logger.info("self-heartbeat accepted; replica held resident")
            _heartbeat_last_status = resp.status_code
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _heartbeat_failed += 1
            _heartbeat_last_status = -1
            logger.debug("self-heartbeat failed (retries next tick): %s", exc)


class _HealthAccessFilter(logging.Filter):
    """Keep the heartbeat's own polls out of the access log — see standby.py."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not standby.is_own_health_poll(record.args)


# --- WSS ---------------------------------------------------------------------


async def _on_wss_message(payload: dict[str, Any]) -> None:
    if str(payload.get("method") or "").strip() != "strategy.triggered":
        return
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    await get_dispatcher().handle_trigger(params, wss_received_at=_utc_received_stamp())


async def _on_connection_lost(info: dict[str, Any]) -> None:
    logger.warning(
        "wss_connection_lost reason=%s connected=%s error=%s",
        info.get("reason"),
        info.get("connected_count"),
        info.get("error") or "",
    )


async def _finish_boot() -> None:
    """Do the dispatch-gating boot work after the HTTP server is live.

    Blaxel's rollout probe needs Uvicorn to finish its lifespan promptly. The
    WSS remains closed until route hydration, persisted-node install, and
    occupancy adoption complete. Standby warming is the control plane's job
    after this process reports ready.
    """
    global _boot_error, _boot_ready, _wss
    try:
        await _on_boot()
        _wss = NewsLiquidWSSPool(
            on_message=_on_wss_message,
            on_connection_lost=_on_connection_lost,
        )
        _boot_ready = True
        _wss.start()
        _tasks.append(asyncio.create_task(_reconcile_loop()))
        _tasks.append(asyncio.create_task(_occupancy_loop()))
        _tasks.append(asyncio.create_task(_drain_loop()))
        _tasks.append(asyncio.create_task(_occupied_probe_loop()))
        logger.info("event_dispatcher ready")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        _boot_error = str(exc)[:300]
        logger.exception("event_dispatcher boot failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _boot_error, _boot_ready, _boot_task, _wss, _repair
    from contracts.security.service_auth import startup_problem

    problem = startup_problem(
        "event dispatcher (EVENT_DISPATCHER_AUTH_TOKEN or INGESTION_AUTH_TOKEN)", AUTH_TOKEN
    )
    if problem:
        logger.error(problem)
    _repair = None
    dispatcher = get_dispatcher()
    dispatcher.start()
    _boot_ready = False
    _boot_error = ""
    logging.getLogger("uvicorn.access").addFilter(_HealthAccessFilter())
    # Started before the boot task, not with the other loops after it: boot
    # hydrates over the network and is the longest stretch of the process's
    # life with no inbound request, so it is the stretch most likely to be
    # suspended half-done.
    _tasks.append(asyncio.create_task(_self_heartbeat_loop(), name="self-heartbeat"))
    _boot_task = asyncio.create_task(_finish_boot())
    logger.info("event_dispatcher started")
    yield
    if _boot_task is not None:
        _boot_task.cancel()
        try:
            await _boot_task
        except asyncio.CancelledError:
            pass
        _boot_task = None
    if _wss is not None:
        await _wss.stop()
        _wss = None
    for task in _tasks:
        task.cancel()
    for task in _tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
    _tasks.clear()
    await dispatcher.stop()


app = FastAPI(title="Conduence Event Dispatcher", lifespan=lifespan)


def _not_ready() -> JSONResponse | None:
    """503 for mutating routes until the boot work (hydrate, fleet, adopt)
    has finished. The HTTP listener is live early so Blaxel's rollout probe
    passes, which means these routes are reachable before the maps are —
    the old always-on-replica code never had that window because Uvicorn
    bound only after ``_on_boot``. Reads and the idempotent release paths
    stay open."""
    if _boot_ready:
        return None
    return JSONResponse(
        status_code=503,
        content={"ok": False, "detail": "dispatcher boot in progress"},
    )


# --- routes -------------------------------------------------------------------


@app.get("/health")
async def health() -> dict[str, Any]:
    dispatcher = get_dispatcher()
    snap = _wss.status_snapshot() if _wss else {}
    return {
        "ok": True,
        "ready": _boot_ready,
        "boot_error": _boot_error,
        "wss_connected_count": snap.get("connected_count", 0),
        "wss_last_frame_age_s": snap.get("last_frame_age_s"),
        # A frame age that tracks uptime while these counters climb means the
        # socket is a zombie. A frame age that tracks uptime while they do NOT
        # climb means this replica is being suspended again.
        "self_heartbeat": {
            "enabled": standby.heartbeat_enabled(),
            "interval_s": standby.heartbeat_interval_s(),
            "sent": _heartbeat_sent,
            "failed": _heartbeat_failed,
            "last_status": _heartbeat_last_status,
            "auth": standby.auth_fingerprint(),
        },
        "dispatcher": dispatcher.stats,
        "executors": dispatcher.pool.stats,
        "repair": get_repair().stats,
        "state": dispatcher.state.snapshot(),
        "slots": dispatcher.slots.snapshot(),
        "uptime_s": int(time.time() - _started_at),
    }


@app.post("/events/trigger")
async def events_trigger(
    request: Request, authorization: str | None = Header(default=None), x_conduence_auth: str | None = Header(default=None)
) -> JSONResponse:
    """Ops/demo injection point. Same path a WSS frame takes."""
    _authorize(authorization, x_conduence_auth)
    gate = _not_ready()
    if gate is not None:
        return gate
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid body")
    params = body.get("params") if isinstance(body.get("params"), dict) else body
    result = await get_dispatcher().handle_trigger(
        params, wss_received_at=_utc_received_stamp()
    )
    return JSONResponse({"ok": True, "result": result})


@app.post("/state/refresh")
async def state_refresh(
    request: Request, authorization: str | None = Header(default=None), x_conduence_auth: str | None = Header(default=None)
) -> JSONResponse:
    """The control plane's push. This is how memory stays current.

    Actions: ``upsert`` one agent, ``remove_agent``, ``agent_status`` (the pause
    fence), or ``reload`` for a full rebuild. A push is synchronous so the API
    that triggered it can tell the user the change has taken effect -- the
    reconcile tick is the backstop for a push that never landed, not the
    mechanism.
    """
    _authorize(authorization, x_conduence_auth)
    gate = _not_ready()
    if gate is not None:
        return gate
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid body")
    dispatcher = get_dispatcher()
    state = dispatcher.state
    action = str(body.get("action") or "upsert").strip().lower()

    if action == "reload":
        from hydrate_store import get_hydrate_store

        store = get_hydrate_store(require=False)
        if store is None:
            raise HTTPException(status_code=503, detail="no hydrate store")
        summary = await get_repair().run()
        # The fleet rides along so one operator call resyncs everything, but
        # a failed listing must not fail the route reload that succeeded.
        try:
            nodes = await _refresh_fleet()
        except Exception as exc:  # noqa: BLE001
            logger.warning("reload: fleet listing failed: %s", exc)
            nodes = -1
        return JSONResponse({"ok": True, "nodes": nodes, **summary})

    if action == "remove_provider":
        dropped = state.drop_provider(int(body.get("provider_strategy_id") or 0))
        return JSONResponse({"ok": True, "agents_unbound": dropped})

    agent_id = str(body.get("agent_id") or "").strip()
    if not agent_id:
        raise HTTPException(status_code=400, detail="agent_id required")

    if action == "remove_agent":
        return JSONResponse({"ok": True, "routes_dropped": state.drop_agent(agent_id)})

    if action == "agent_status":
        # The pause fence, and the whole of pause on this side. ``active`` is
        # a flag flip; anything else wipes the agent from memory -- config,
        # open positions, the parked queue and its route bindings -- so resume
        # re-fills everything from the control plane's upserts (including the
        # provider strategy's NEW id, since resume re-creates the NewsLiquid
        # strategy the pause tore down). Synchronous so the API that paused
        # the agent can tell the user it took effect rather than "within five
        # seconds".
        known = state.set_agent_status(agent_id, str(body.get("agent_status") or "active"))
        return JSONResponse({"ok": True, "known": known})

    # upsert. One agent bound to one provider strategy, in the shape the
    # control plane already sends (``to_cache_entry()`` plus the extras
    # below). ``provider_strategy_ids`` is accepted too, for a caller that
    # pushes a whole binding set at once; ``trigger_ids`` is the legacy spelling
    # of that same list and means provider strategy ids here, NOT the local
    # trigger UUIDs that name the user's trigger records everywhere else.
    provider_ids = [
        int(t or 0)
        for t in (body.get("provider_strategy_ids") or body.get("trigger_ids") or [])
    ]
    provider_id = int(body.get("provider_strategy_id") or 0)
    if provider_id:
        provider_ids.append(provider_id)

    if not bool(body.get("enabled", True)):
        # Unbind from these strategies only. Siblings sharing a strategy keep
        # it, and the agent's config stays for whatever it is still bound to.
        dropped = sum(1 for pid in provider_ids if state.drop_route(pid, agent_id))
        return JSONResponse({"ok": True, "routes_dropped": dropped})

    entry = hydrate.merged_config_entry(state.config_for(agent_id), body)
    state.put_config(agent_id, entry)
    for pid in provider_ids:
        state.put_route(pid, agent_id)
    # A raised max_slots admits parked work now, not one event per completion.
    get_dispatcher().drain_waiting([agent_id])
    # Positions ride along when the caller has them, which saves a second POST
    # on the activation path. Absent is not empty -- see /internal/positions.
    positions = body.get("state")
    if isinstance(positions, dict) and positions.get("open_positions") is not None:
        state.put_positions(agent_id, positions)
    return JSONResponse(
        {"ok": True, "version": state.version, "triggers": len(provider_ids)}
    )


@app.post("/internal/positions")
async def internal_positions(
    request: Request, authorization: str | None = Header(default=None), x_conduence_auth: str | None = Header(default=None)
) -> JSONResponse:
    """The control plane changed an agent's book.

    Pushed by the control plane's run-persist handler after it applies a
    wake's position patches — opens ride the wake-end persist, closes the
    commit-time persist. This is what keeps the envelope's book current
    without the dispatcher ever reading positions itself.
    """
    _authorize(authorization, x_conduence_auth)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid body")
    agent_id = str(body.get("agent_id") or "").strip()
    if not agent_id:
        raise HTTPException(status_code=400, detail="agent_id required")
    if body.get("open_positions") is None:
        # Same rule the producer applies: an absent key leaves the book alone,
        # because an empty list is indistinguishable from "genuinely flat" and
        # a failed read must not tell the next wake the agent holds nothing.
        raise HTTPException(status_code=400, detail="open_positions required")
    applied = get_dispatcher().state.put_positions(agent_id, body)
    return JSONResponse({"ok": True, "agent_id": agent_id, "applied": applied})


@app.post("/internal/wake-complete")
async def internal_wake_complete(
    request: Request, authorization: str | None = Header(default=None), x_conduence_auth: str | None = Header(default=None)
) -> JSONResponse:
    """A sandbox finished one wake: release that wake's capacity now.

    The fast release path. ``event_id`` is the slot key (the dispatcher
    claimed the slot under it), so the sandbox carries no slot identity —
    it only names the wake it just finished. Idempotent: a duplicate report
    after the occupancy poll already freed the slot is a no-op, and the
    agent's queue is drained only by the report that actually released.
    """
    _authorize(authorization, x_conduence_auth)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid body")
    event_id = str(body.get("event_id") or "").strip()
    if not event_id:
        raise HTTPException(status_code=400, detail="event_id required")
    result = get_dispatcher().handle_completion(
        event_id=event_id,
        agent_id=str(body.get("agent_id") or "").strip(),
        wake_id=str(body.get("wake_id") or "").strip(),
    )
    return JSONResponse({"ok": True, **result})


@app.get("/queue")
async def queue_snapshot(authorization: str | None = Header(default=None), x_conduence_auth: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(authorization, x_conduence_auth)
    dispatcher = get_dispatcher()
    return {"state": dispatcher.state.snapshot(), "executors": dispatcher.pool.stats}


def main() -> None:
    import uvicorn

    uvicorn.run(
        "main:app",
        host=os.getenv("HOST") or "0.0.0.0",
        port=int(os.getenv("PORT") or "8081"),
        log_level="info",
    )


if __name__ == "__main__":
    main()
