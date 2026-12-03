"""Authenticated FastAPI worker that runs inside one Blaxel orchestrator sandbox.

The VM is shared: a wake floats to whichever pool node is free, so nothing is
baked in per tenant. Config and the open book arrive in the wake envelope and
are held per agent in ``AgentRuntime``; there is no VM-wide book or snapshot.

Endpoints:
- GET  /health
- POST /wake   — accept a versioned event envelope, acknowledge quickly, run LangGraph
- POST /wake/interrupt — interrupt an already-admitted wake
- POST /runtime-env — refresh URLs the worker could not know at creation
- GET  /internal/running-wakes — occupancy, polled by the dispatcher
- POST /drain-queued — drop queued (not running) envelopes; leave in-flight wakes
"""
from __future__ import annotations

# Enable Blaxel traceability before other imports that may emit spans.
from core.telemetry import (
    agent_trace_attrs,
    enable_traceability,
    get_trace_stats,
    incr,
    ls_trace_root,
    record_exception,
    record_newsliquid_latency_ms,
    set_ls_outputs,
    set_span_attrs,
    traced_span_async,
    truncate,
    Timer,
)
from orchestrator.runtime.resource_usage import ProcessUsageSampler, proportional_stage_usage

enable_traceability(service_name="conduence-orchestrator-sandbox")

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

AGENT_ID = (os.getenv("AGENT_ID") or "").strip()
USER_ID = (os.getenv("USER_ID") or "").strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


class _TimedAsyncClient:
    """Forwards to a shared ``httpx.AsyncClient`` under one call site's timeout.

    Every control-plane call here used to build its own client, so each paid a
    fresh TCP+TLS handshake to the control plane — twice per queued job on the lifecycle
    gate alone. Timeouts differ per call site by design (10s/20s/30s), and
    httpx accepts a timeout per request, so this forwarder keeps each budget
    while they share one pool.
    """

    __slots__ = ("_client", "_timeout")

    def __init__(self, client: Any, timeout: float) -> None:
        self._client = client
        self._timeout = timeout

    async def get(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", self._timeout)
        return await self._client.get(*args, **kwargs)

    async def post(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", self._timeout)
        return await self._client.post(*args, **kwargs)

    async def request(self, method: str, url: Any, **kwargs: Any) -> Any:
        """Any verb. ``_sandbox_api`` sends POST and DELETE through this; without
        it every keep-alive tick raised and standby was never held off."""
        kwargs.setdefault("timeout", self._timeout)
        return await self._client.request(method, url, **kwargs)


# One client per event loop; an AsyncClient must not cross loops. The worker
# runs a single uvicorn loop in production, but tests drive coroutines with
# asyncio.run, which creates and tears down loops.
_http_clients: dict[int, tuple[asyncio.AbstractEventLoop, Any]] = {}


def _pooled_async_client() -> Any:
    import httpx

    loop = asyncio.get_running_loop()
    key = id(loop)
    entry = _http_clients.get(key)
    if entry is not None:
        cached_loop, cached = entry
        if cached_loop is loop and not getattr(cached, "is_closed", False):
            return cached
        _http_clients.pop(key, None)
    client = httpx.AsyncClient(
        limits=httpx.Limits(
            max_connections=_env_int("WORKER_HTTP_MAX_CONNECTIONS", 32),
            max_keepalive_connections=_env_int(
                "WORKER_HTTP_MAX_KEEPALIVE_CONNECTIONS", 16
            ),
            # httpx defaults to 5s. Wakes arrive far more sparsely than that,
            # so the default would re-handshake on essentially every call.
            keepalive_expiry=_env_float("WORKER_HTTP_KEEPALIVE_EXPIRY_S", 300.0),
        ),
    )
    _http_clients[key] = (loop, client)
    return client


@asynccontextmanager
async def _http(timeout: float):
    """Yield the shared pool under one call site's timeout.

    Deliberately does not close on exit — the pool outlives the call. The
    ``async with`` shape is kept so call sites read unchanged.
    """
    yield _TimedAsyncClient(_pooled_async_client(), timeout)


async def _aclose_http_clients() -> None:
    """Close this loop's pooled client. Called from FastAPI shutdown."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    entry = _http_clients.pop(id(loop), None)
    if entry is None:
        return
    _, client = entry
    try:
        await client.aclose()
    except Exception as exc:  # noqa: BLE001
        logger.warning("closing pooled worker HTTP client failed: %s", exc)

def _pool_runtime() -> bool:
    """True on a sandbox shared by MANY USERS, not just many agents.

    Read at call time, not captured at import: tests patch it, and a
    module-scope constant would answer for the wrong deployment.
    """
    return bool((os.getenv("POOL_SANDBOX_RUNTIME") or "").strip())

WAKE_AUTH_TOKEN = (
    os.getenv("WAKE_AUTH_TOKEN")
    or os.getenv("CONDUENCE_WAKE_AUTH_TOKEN")
    or ""
).strip()

#: Upper bound on in-flight wakes tracked per process. The env is the single
#: source of truth: the dispatcher stamps ``MAX_CONCURRENT_WAKES`` at sandbox
#: create time from the node's slot count, and nothing resizes it while the VM
#: lives (a capacity change is a make-before-break sandbox replace). Unset or
#: malformed falls back to the cap.
#:
#: 40 matches ``SANDBOX_POOL_SLOTS_PER_SANDBOX`` so the ceiling and the stamped
#: value are one number rather than two that can disagree. It was 32 against a
#: stamped 6, which meant the cap never bound and the real limit was invisible
#: at this end. ``/wake`` refuses past it (``node_full``), so it binds here too.
MAX_CONCURRENT_WAKES_CAP = 40


def _max_concurrent_wakes() -> int:
    raw = (os.getenv("MAX_CONCURRENT_WAKES") or "").strip()
    try:
        n = int(raw) if raw else MAX_CONCURRENT_WAKES_CAP
    except ValueError:
        n = MAX_CONCURRENT_WAKES_CAP
    return max(1, min(n, MAX_CONCURRENT_WAKES_CAP))


def _executor_max_workers() -> int:
    """Threads for the sync LLM path, sized from slots rather than ``cpu_count``.

    ``core.llm.generate_reply`` is synchronous, so ``asyncio.to_thread``
    (loop/llm.py) holds a pool thread for the WHOLE model call — the ~10s
    network wait included, not just the parsing. Python's default pool is
    ``min(32, cpu_count + 4)`` and a 2 GB Blaxel sandbox reports exactly one
    core, so the default is **5 threads**.

    Measured on that hardware, a 5-thread pool sustains ~6 concurrent wakes —
    which is why the reference fleet runs 6 slots per node. Past that it does
    not merely plateau, it collapses: at 15 slots wake latency went to 2.5x
    uncontended, and at 30 slots to 5.3x while throughput *fell* 25% below the
    15-slot figure. Raising slots without raising this is strictly negative.

    One thread per slot is the ceiling a wake can need (its three stages are
    sequential, so a wake has at most one model call in flight), plus headroom
    for the other ``to_thread`` users — run persistence, memory tools, the
    event formatter. These threads block on sockets rather than burning CPU,
    so they cost ~50-100 KB each and are cheap even on one core.
    """
    slots = _max_concurrent_wakes()
    raw = (os.getenv("WAKE_EXECUTOR_THREADS") or "").strip()
    if raw:
        try:
            return max(1, min(int(raw), 512))
        except ValueError:
            pass
    return max(16, slots + 8)


def _install_default_executor() -> None:
    """Swap asyncio's cpu_count-derived pool for one sized to our slot count.

    Idempotent, and deliberately never resized: like the worker task top-up in
    ``_ensure_worker``, the target cannot fall while this process lives — a
    capacity change is a make-before-break sandbox replace, so a new target
    only ever arrives in a fresh process.
    """
    global _default_executor
    if _default_executor is not None:
        return
    workers = _executor_max_workers()
    _default_executor = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="wake-exec"
    )
    asyncio.get_running_loop().set_default_executor(_default_executor)
    logger.info(
        "default executor installed: %d threads for %d slots (was min(32, cpu_count+4))",
        workers,
        _max_concurrent_wakes(),
    )


def _wake_timeout_s() -> float:
    """Optional whole-wake soft ceiling.

    ``0`` (default) means do **not** cancel the wake coroutine — open-market
    research can run past any fixed budget as long as per-tool / per-LLM
    deadlines still fire. Set ``WAKE_TIMEOUT_S`` > 0 only when you want a hard
    ``asyncio.wait_for`` abort.
    """
    try:
        return float(os.getenv("WAKE_TIMEOUT_S") or 0.0)
    except ValueError:
        return 0.0


def _stall_grace_s() -> float:
    """Minimum wall-clock gap between watchdog ticks that counts as a VM
    suspend/resume (true stall), not merely a slow wake."""
    try:
        return float(os.getenv("STALL_GRACE_S") or 300.0)
    except ValueError:
        return 300.0


def _stall_max_wake_age_s() -> float:
    """Hard backstop: exit only if a wake is absurdly old (likely wedged after
    suspend). Slow LLM/open-market wakes alone must not trip this."""
    try:
        return float(os.getenv("STALL_MAX_WAKE_AGE_S") or 1800.0)
    except ValueError:
        return 1800.0


def _stall_watchdog_enabled() -> bool:
    return (os.getenv("STALL_WATCHDOG_ENABLED") or "true").strip().lower() not in (
        "0",
        "false",
        "no",
    )


def _self_heartbeat_enabled() -> bool:
    return (os.getenv("SELF_HEARTBEAT_ENABLED") or "true").strip().lower() not in (
        "0",
        "false",
        "no",
    )


def _self_heartbeat_interval_s() -> float:
    """Blaxel's documented idle window is ~5s. 2.0s with a timeout strictly
    below it (see ``_self_heartbeat_timeout_s``) keeps a real external request
    in flight at least once every ~4s worst case (two skipped ticks), with
    margin under the 5s budget even accounting for event-loop scheduling
    jitter while the loop is busy with LLM/tool awaits."""
    try:
        n = float(os.getenv("SELF_HEARTBEAT_INTERVAL_S") or 2.0)
    except ValueError:
        n = 2.0
    return max(1.0, min(n, 4.0))


def _self_heartbeat_timeout_s() -> float:
    try:
        n = float(os.getenv("SELF_HEARTBEAT_TIMEOUT_S") or 1.5)
    except ValueError:
        n = 1.5
    # Hard invariant: strictly below the interval, or a slow ping could push
    # the next tick's dispatch out far enough to matter.
    return max(0.5, min(n, _self_heartbeat_interval_s() * 0.8))


# Replaces asyncio's default pool, which sizes itself from cpu_count and so
# caps at 5 threads on the 1-core 2 GB tier. See _executor_max_workers.
_default_executor: ThreadPoolExecutor | None = None
_watchdog_task: asyncio.Task[None] | None = None
_heartbeat_task: asyncio.Task[None] | None = None
# Both arrive on every wake envelope (``runtime_env``, stamped by the
# dispatcher's sandbox client) and via POST /runtime-env from provisioning. The
# sandbox's own URL and the dispatcher's public URL can both be unknown at
# creation time; completion uses the latter as its fast path.
_runtime_public_url: str = ""
_runtime_dispatcher_url: str = ""
_heartbeat_inflight = False
_heartbeat_warned_no_url = False
_seen_events: deque[str] = deque(maxlen=500)
_config_lock = asyncio.Lock()
_positions_lock = threading.Lock()
# Serialize decide/execute/position updates per agent; research stays concurrent.
_commit_locks: dict[str, asyncio.Lock] = {}
_active_wakes = 0
_precommit_inflight = 0
_commit_inflight = 0
# Wall-clock (time.time(), not monotonic) start of every wake currently
# in-flight, keyed by its asyncio.Task. Wall-clock on purpose: see
# _stalled_wake_age_s for why a monotonic clock would hide exactly the failure
# this exists to catch.
_active_wake_started_at: dict[asyncio.Task[None], float] = {}
_stats_lock = asyncio.Lock()
_last_watchdog_wall: float = 0.0
_seen_pairs: deque[tuple[str, str]] = deque(maxlen=500)
#: Runs in flight, keyed by ``event_id`` — the dispatcher's occupancy poll
#: reads these to see which wakes this sandbox is really running (a wake
#: identity, not a capacity claim: they never leave the process).
_in_flight_wakes: dict[str, dict[str, str]] = {}
_running_by_agent: dict[str, int] = {}
# Book jobs only, keyed by agent. `_running_by_agent` above deliberately counts
# research and book together because `may_grant_wake` fair-shares on that
# total, so the book coalescing guard cannot filter it — it needs its own.
_book_running_by_agent: dict[str, int] = {}
# Keyed by (loop id, agent) so tests that drive fresh loops with asyncio.run
# never await a lock bound to a dead loop — same pattern as _http_clients.
_gate_locks: dict[tuple[int, str], asyncio.Lock] = {}
_PROCESS_USAGE = ProcessUsageSampler("orchestrator_sandbox")


@dataclass
class AgentRuntime:
    agent_id: str
    #: Owner. Empty on a per-user VM, where the process env already answers it.
    #: On a pool VM it scopes config and state mutations to one tenant.
    user_id: str = ""
    config_snapshot: dict[str, Any] = field(default_factory=dict)
    # ``version`` is the durable AgentConfig.updated_at epoch.  The control
    # plane guarantees it increases on every edit; accepting only newer
    # snapshots prevents a delayed retry from regressing live config/state.
    config_epoch: int = 0
    open_positions: list[dict[str, Any]] = field(default_factory=list)
    position_version: int = 0
    realized_pnl_usd: float = 0.0
    # HTTP /config and /state while this agent has an in-flight wake. Installed
    # under the gate lock once ``_running_by_agent`` hits 0 — not mid-run.
    # The reserved (book) wake currently running for this agent, if any. One
    # agent never has more than one, so a scalar is enough — no registry
    # keyed by wake_id needed. Minted at ``/wake`` ACCEPT time, not when the
    # job starts, so an interrupt can splice into a direct active book wake.
    # Cleared by ``_clear_book_wake`` on every terminal path.
    book_wake_id: str = ""
    book_wake_splice: Any = None


_runtimes: dict[str, AgentRuntime] = {}


def _sandbox_memory_mb() -> int:
    try:
        value = int(os.getenv("MEMORY_MB") or "2048")
        return value if value > 0 else 2048
    except ValueError:
        return 2048


def _runtime_generation() -> int:
    try:
        return int(os.getenv("RUNTIME_GENERATION") or "0")
    except ValueError:
        return 0


def _runtime_for(agent_id: str, user_id: str = "") -> AgentRuntime:
    key = (agent_id or AGENT_ID or "").strip() or "default"
    rt = _runtimes.get(key)
    if rt is None:
        rt = AgentRuntime(agent_id=key, user_id=str(user_id or "").strip())
        _runtimes[key] = rt
    elif user_id and not rt.user_id:
        rt.user_id = str(user_id).strip()
    return rt


def _config_for(agent_id: str) -> dict[str, Any]:
    """This agent's config snapshot, or ``{}``.

    Returning ``{}`` is a real answer and the caller must treat it as one. The
    alternative — falling through to the process-global — hands the caller a
    DIFFERENT agent's prompt, model and trading_mode, and does
    it silently. A missing config fails one wake; the wrong config trades real
    money out of the wrong wallet.
    """
    key = (agent_id or AGENT_ID or "").strip()
    rt = _runtimes.get(key)
    if rt is not None and rt.config_snapshot:
        return dict(rt.config_snapshot)
    # Deliberately unconditional. A blank agent_id used to fall through to a
    # process-global snapshot and hand back whichever agent bootstrapped last
    # -- exactly the failure the docstring above describes.
    return {}


def _agent_id_of(position: dict[str, Any], fallback: str = "") -> str:
    return str(position.get("agent_id") or fallback or AGENT_ID or "").strip()


def _book_for(agent_id: str) -> tuple[list[dict[str, Any]], AgentRuntime | None]:
    """The in-memory book this mutation hits: one per AgentRuntime.

    A mutation that cannot name its agent lands in a throwaway list. There is
    no VM-wide book to fall back to any more, and inventing one on a node
    several tenants share is how one agent's markets end up on another's
    review pass.
    """
    aid = (agent_id or AGENT_ID or "").strip()
    if not aid:
        logger.warning("book mutation with no agent_id discarded")
        return [], None
    rt = _runtime_for(aid)
    return rt.open_positions, rt


def _stalled_wake_age_s() -> float:
    """Age of the oldest in-flight wake, in seconds; 0.0 when none are active."""
    if not _active_wake_started_at:
        return 0.0
    return max(0.0, time.time() - min(_active_wake_started_at.values()))


def _watchdog_gap(now: float) -> tuple[float, int]:
    """Wall-clock gap since the watchdog's last tick, and how many in-flight
    wakes lived through it; ``(0.0, 0)`` before the first tick.

    Only a wake that already existed at the last tick can have been frozen by
    the gap. Blaxel standby stops the guest's monotonic clock while the VM
    idles, so the watchdog's 30 s sleep can span many minutes of wall time with
    nothing running. The first wake after that arrives to a stale tick, and
    counting it killed it seconds in, blamed for the idle stretch before it.
    """
    if _last_watchdog_wall <= 0:
        return 0.0, 0
    frozen = sum(
        1 for started in _active_wake_started_at.values() if started <= _last_watchdog_wall
    )
    return max(0.0, now - _last_watchdog_wall), frozen


def _check_stall_once() -> bool:
    """Exit only on true suspend / absurdly wedged wakes — not slow LLM work.

    Two independent signals:
    1. Watchdog sleep wall-clock gap ≫ interval with a wake that was already
       running at the previous tick → event loop / VM was frozen under it.
    2. Oldest wake age > ``STALL_MAX_WAKE_AGE_S`` → hard backstop after resume.
    """
    global _last_watchdog_wall
    if not _stall_watchdog_enabled():
        return False
    now = time.time()
    if _last_watchdog_wall > 0:
        gap, frozen = _watchdog_gap(now)
        # True suspend: wall clock jumped far past the expected sleep interval
        # while a wake was running. A wake that registered after the last tick
        # did not live through the gap (see _watchdog_gap).
        if gap > _stall_grace_s() and frozen:
            logger.critical(
                "stall watchdog: event-loop freeze detected "
                "(wall gap %.0fs > grace %.0fs) with %d wake(s) running through it — "
                "exiting so the platform restarts this worker",
                gap,
                _stall_grace_s(),
                frozen,
            )
            os._exit(1)
            return True  # pragma: no cover
    _last_watchdog_wall = now
    age = _stalled_wake_age_s()
    max_age = _stall_max_wake_age_s()
    if age <= max_age:
        return False
    logger.critical(
        "stall watchdog: oldest active wake is %.0fs old (limit %.0fs) — "
        "exiting so the platform restarts this worker",
        age,
        max_age,
    )
    os._exit(1)
    return True  # pragma: no cover — unreachable once os._exit fires


async def _stall_watchdog() -> None:
    """Exit the process only after a detected suspend gap or absurd wake age.

    Slow open-market / LLM wakes alone must not restart the worker (that wiped
    the in-memory queue). ``os._exit`` (not ``sys.exit``) on purpose — a
    graceful shutdown would try to join wedged executor threads.
    """
    interval = max(5.0, min(30.0, _stall_grace_s() / 4))
    while True:
        await asyncio.sleep(interval)
        _check_stall_once()


app = FastAPI(title="Conduence Orchestrator Sandbox Worker")


@app.on_event("startup")
async def _install_executor_on_startup() -> None:
    """Size the thread pool before anything can use it.

    ``_ensure_worker`` also installs it, but that only runs on the first
    ``/wake``. Doing it here means ``/health`` answers truthfully on a cold
    sandbox, and nothing can create the stock 5-thread pool first and leave
    it orphaned when we replace the loop's default.

    Inside a Blaxel sandbox the stall watchdog and the keep-alive start here
    too, not on the first ``/wake``: a worker restarted mid-delivery must
    hold standby off before any new wake arrives.
    """
    from contracts.security.service_auth import startup_problem

    problem = startup_problem("orchestrator worker (WAKE_AUTH_TOKEN)", WAKE_AUTH_TOKEN)
    if problem:
        logger.error(problem)
    _install_default_executor()
    if (os.getenv("BL_NAME") or "").strip():
        _ensure_background_loops()


def _ensure_background_loops() -> None:
    global _watchdog_task, _keepalive_task, _journal_task
    if _watchdog_task is None or _watchdog_task.done():
        _watchdog_task = asyncio.create_task(_stall_watchdog())
    if _keepalive_task is None or _keepalive_task.done():
        _keepalive_task = asyncio.create_task(_keepalive_loop())
    if _journal_task is None or _journal_task.done():
        # First pass at boot: every accept left in the journal belongs to a
        # process that died, so all of them become interrupted runs.
        resent = _replay_journal(interrupted_only_other_generations=False)
        if resent:
            logger.info("journal replay re-sent %d result(s) at boot", resent)
        _journal_task = asyncio.create_task(_journal_sweep_loop())


_journal_task: asyncio.Task[Any] | None = None


@app.on_event("shutdown")
async def _close_pooled_clients() -> None:
    """Drain the keep-alive pools this process now holds.

    Both the control-plane client here and the MCP tool client live for the
    process lifetime rather than per call, so a redeploy should close their
    sockets instead of dropping them mid-flight.
    """
    await _aclose_http_clients()
    try:
        from unified_mcp.client import aclose_mcp_client

        await aclose_mcp_client()
    except Exception as exc:  # noqa: BLE001
        logger.warning("MCP client shutdown failed: %s", exc)
    # Same reasoning for the wake pool: its threads are ours, so a redeploy
    # should release them rather than drop them mid-call. wait=False because
    # a thread blocked on a 60s model call must not hold up the shutdown.
    global _default_executor
    if _default_executor is not None:
        _default_executor.shutdown(wait=False)
        _default_executor = None


def _commit_lock_for(agent_id: str) -> asyncio.Lock:
    key = (agent_id or AGENT_ID or "default").strip() or "default"
    lock = _commit_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _commit_locks[key] = lock
    return lock


def _snapshot_open_positions(agent_id: str = "") -> list[dict[str, Any]]:
    """Wake-local copy so concurrent wakes do not share mid-flight mutations."""
    aid = (agent_id or AGENT_ID or "").strip()
    rt = _runtimes.get(aid) if aid else None
    if rt is None:
        return []
    with _positions_lock:
        return [dict(p) for p in rt.open_positions if isinstance(p, dict)]


def _authorize(authorization: str | None, x_conduence_auth: str | None = None) -> None:
    """Accept the wake token in ``Authorization`` or ``X-Conduence-Auth``.

    Blaxel's sandbox ``/port`` proxy strips ``Authorization`` before the
    request reaches this process (verified 2026-11-15 with an echo server:
    Authorization arrives empty, a custom header arrives intact), so callers
    send the same Bearer in ``X-Conduence-Auth`` as well.
    """
    from contracts.security.service_auth import AuthResult, check_bearer

    result = check_bearer(WAKE_AUTH_TOKEN, authorization, x_conduence_auth)
    if result is AuthResult.OK:
        return
    if result is AuthResult.UNCONFIGURED:
        raise HTTPException(status_code=503, detail="auth not configured")
    raise HTTPException(status_code=401, detail="unauthorized")


def _config_to_agent(snap: dict[str, Any], *, user_id: str, agent_id: str):
    from contracts.agent.config import normalize_graph_bindings
    from orchestrator.agent.config import WakeConfig
    from contracts.agent.scoring_policy import ScoringPolicy

    # The agent's own model only. Its provider comes from the model binding
    # (WakeConfig.__post_init__), so neither snapshot llm_provider nor
    # LLM_PROVIDER is read here. A snapshot with no model reaches WakeConfig
    # empty and runs on DEFAULT_AGENT_MODEL with ``model_fallback`` recorded as
    # missing. No process-wide AI_MODEL here: it would be recorded as if the
    # snapshot had asked for it.
    model = str(snap.get("model") or "")
    threshold = snap.get("threshold")
    try:
        threshold_f = float(threshold) if threshold is not None else None
    except (TypeError, ValueError):
        threshold_f = None
    graphs = normalize_graph_bindings(snap.get("graphs"))
    ugp = snap.get("user_graph_priority")
    try:
        user_graph_priority = int(ugp) if ugp is not None and ugp != "" else None
    except (TypeError, ValueError):
        user_graph_priority = None
    return WakeConfig(
        user_id=user_id,
        agent_id=agent_id,
        name=str(snap.get("name") or agent_id),
        user_prompt=str(snap.get("user_prompt") or ""),
        tool_catalog=[
            str(t).strip()
            for t in (snap.get("tool_catalog") or [])
            if str(t).strip()
        ],
        status=str(snap.get("status") or "Active"),
        trading_mode=str(snap.get("trading_mode") or "paper"),
        trading_paused=bool(snap.get("trading_paused")),
        threshold=threshold_f,
        scoring_policy=ScoringPolicy.from_dict(snap.get("scoring_policy")),
        graphs=graphs,
        user_graph_priority=user_graph_priority,
        memory_scope_hops=snap.get("memory_scope_hops"),
        # Both reached the snapshot but once never the wake: every sandbox wake
        # ran at the default whatever the operator chose.
        memory_temperature=snap.get("memory_temperature"),
        reasoning_guard=snap.get("reasoning_guard"),
        reasoning_effort=str(snap.get("reasoning_effort") or ""),
        llm_complexity=str(snap.get("llm_complexity") or ""),
        model=model,
    )


def _config_from_snap(snap: dict[str, Any], *, user_id: str, agent_id: str):
    """Install-path alias for ``_config_to_agent``."""
    return _config_to_agent(snap, user_id=user_id, agent_id=agent_id)


def _ensure_capability_token(envelope: dict[str, Any], config) -> str:
    """Install MCP allowlist token from in-memory /config (DB-free).

    Trigger wakes may carry a narrow envelope token (route-cache miss → only
    ``find_markets``). Always remint from the sandbox config snapshot so
    create-time ``tool_catalog`` cannot be shrunk by a stale envelope.

    Returns the wake-local token string. Does not write process env — concurrent
    wakes keep tokens wake-local; pass the returned token explicitly.
    """
    from contracts.security.capability_tokens import (
        remint_capability_token,
        verify_capability_token,
    )

    config_tools = [
        str(t).strip() for t in (config.tool_catalog or []) if str(t).strip()
    ]
    tools: set[str] = set(config_tools)

    envelope_token = str(envelope.get("capability_token") or "").strip()
    if envelope_token:
        verified = verify_capability_token(envelope_token)
        if verified is not None:
            token_agent, envelope_tools = verified
            # Only a token minted for THIS agent may add tools. A validly signed
            # token for another agent is not this agent's grant.
            if str(token_agent or "") == str(config.agent_id or ""):
                tools |= set(envelope_tools)
            else:
                logger.warning(
                    "envelope capability token is for agent %s, not %s; ignored",
                    token_agent,
                    config.agent_id,
                )

    tools.add("find_markets")
    # get_market_snapshots is server_only — never in config.tool_catalog or
    # this agent's own prompt catalog — but the book check's bulk fetch (see
    # runtime.book_signals.market_fetcher) needs it in every wake's token.
    tools.add("get_market_snapshots")
    token = remint_capability_token(agent_id=config.agent_id, tool_catalog=sorted(tools))
    envelope["capability_token"] = token
    return token


def _append_local_position(position: dict[str, Any], *, agent_id: str = "") -> None:
    from contracts.runtime.position import decision_view

    book, rt = _book_for(_agent_id_of(position, agent_id))
    if rt is None:
        return
    cid = str(position.get("condition_id") or position.get("conditionId") or "").lower()
    with _positions_lock:
        if cid:
            book[:] = [
                p
                for p in book
                if str(p.get("condition_id") or p.get("conditionId") or "").lower() != cid
                or str(p.get("status") or "open").lower() != "open"
            ]
        # An "open" patch is a full ~30-field DTO (see loop.record) — the book
        # itself only ever needs to hold what the agent decides on.
        book.append(decision_view(position))
        rt.position_version += 1


def _position_match(patch: dict[str, Any], row: dict[str, Any]) -> bool:
    """Whether ``row`` is the position ``patch`` refers to.

    Shared by every writer that has to find one specific row in the local
    book: prefer ``position_id`` (the identity every patch builder stamps —
    see ``loop.record``), falling back to ``condition_id`` only when the
    patch carries none.
    """
    pid = str(patch.get("position_id") or "").strip()
    if pid:
        return str(row.get("position_id") or "").strip() == pid
    cid = str(patch.get("condition_id") or patch.get("conditionId") or "").lower()
    if cid:
        return str(row.get("condition_id") or row.get("conditionId") or "").lower() == cid
    return False


def _settle_local_position(position: dict[str, Any], *, agent_id: str = "") -> None:
    """Drop a closed position from the local book and bank the P&L the CP booked.

    Without this the sandbox keeps believing it holds a market the control
    plane has already closed: every later wake vetoes a legitimate re-entry as
    ``open_position_exists``, and the stake stays counted against free cash
    forever. The agent quietly starves and never says why.

    The book is the waking agent's — a reserved book worker must not close
    another agent's markets just because they share this VM.
    """
    book, rt = _book_for(_agent_id_of(position, agent_id))
    if rt is None:
        return
    with _positions_lock:
        before = len(book)
        book[:] = [p for p in book if not _position_match(position, p)]
        if len(book) != before:
            try:
                pnl = float(position.get("realized_pnl_usd") or 0.0)
            except (TypeError, ValueError):
                pnl = 0.0
            rt.realized_pnl_usd += pnl
            rt.position_version += 1


def _merge_local_position(patch: dict[str, Any], *, agent_id: str = "") -> None:
    """Merge an adjustment patch's columns into the matching row, in place.

    Unlike ``_append_local_position`` (an open — replaces the row outright), an
    adjustment patch is deliberately sparse (see ``loop.record``), so replacing
    the row with it would blank every column the patch did not carry. A patch
    matching nothing in the local book is dropped rather than inserted — an
    adjustment can only ever update a position that is already open.

    Only DECISION_FIELDS columns are merged — the patch's header also carries
    ``_kind``/``user_id``/``agent_id`` for the control plane's benefit, none of
    which belong in the slim local book.
    """
    from contracts.runtime.position import DECISION_FIELDS

    book, rt = _book_for(_agent_id_of(patch, agent_id))
    if rt is None:
        return
    with _positions_lock:
        for row in book:
            if _position_match(patch, row):
                row.update({k: v for k, v in patch.items() if k in DECISION_FIELDS})
                rt.position_version += 1
                return


def _starting_capital_usd(agent_id: str = "") -> float:
    """The configured pot, straight off that agent's pushed /config snapshot."""
    from contracts.agent.scoring_policy import PAPER_BANKROLL_USD

    snap = _config_for(agent_id)
    policy = snap.get("scoring_policy") if isinstance(snap, dict) else None
    if isinstance(policy, dict):
        try:
            value = float(policy.get("starting_capital_usd") or 0.0)
        except (TypeError, ValueError):
            return PAPER_BANKROLL_USD
        if value > 0:
            return value
    return PAPER_BANKROLL_USD


def _snapshot_bankroll(agent_id: str = "") -> Any:
    """That agent's view of its own capital, from the book it is holding."""
    from orchestrator.agent import bankroll as agent_bankroll

    aid = (agent_id or AGENT_ID or "").strip()
    book, rt = _book_for(aid)
    with _positions_lock:
        rows = [dict(p) for p in book if isinstance(p, dict)]
        realized = rt.realized_pnl_usd if rt is not None else 0.0
    return agent_bankroll.from_snapshot(
        _starting_capital_usd(aid),
        rows,
        realized_pnl_usd=realized,
    )


async def _ensure_worker() -> None:
    global _watchdog_task, _heartbeat_task
    # Before any consumer starts: every wake's model call runs on this pool,
    # and the stock one is too small to feed even today's slot count.
    _install_default_executor()
    _ensure_background_loops()
    if _heartbeat_task is None or _heartbeat_task.done():
        _heartbeat_task = asyncio.create_task(_self_heartbeat_loop())

def _gate_lock(agent_id: str) -> asyncio.Lock:
    """Per-agent lock that serializes start bookkeeping for one agent's jobs.

    The worker performs no lifecycle gating — pausing an agent is the control
    plane's to enforce at the dispatcher, which simply stops placing events.
    Jobs already dequeued here run to completion.
    """
    key = (id(asyncio.get_running_loop()), str(agent_id or ""))
    lock = _gate_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _gate_locks[key] = lock
    return lock


def _clear_book_wake(agent_id: str, wake_id: str) -> None:
    """Drop this job's interrupt target, unless a newer wake already replaced it.

    Called from the direct accepted-wake ``finally`` block, including on
    cancellation, so a completed book review cannot remain interruptible.
    """
    if not wake_id:
        return
    rt = _runtimes.get(agent_id)
    if rt is not None and rt.book_wake_id == wake_id:
        rt.book_wake_id = ""
        rt.book_wake_splice = None


async def _run_accepted_wake(job: dict[str, Any], *, role: str) -> None:
    """Run one dispatcher-accepted wake without a sandbox-local queue."""
    event_id = str(job.get("event_id") or "").strip()
    agent_id = str(job.get("agent_id") or AGENT_ID or "").strip()
    user_id = str(job.get("user_id") or USER_ID or "").strip()
    wake_id = str(job.get("wake_id") or "") if role == "book" else ""
    async with _gate_lock(agent_id):
        _running_by_agent[agent_id] = _running_by_agent.get(agent_id, 0) + 1
        if role == "book":
            _book_running_by_agent[agent_id] = _book_running_by_agent.get(agent_id, 0) + 1
    if event_id:
        _in_flight_wakes.setdefault(
            event_id,
            {
                "event_id": event_id,
                "agent_id": agent_id,
                "user_id": user_id,
                "queue_role": role,
                "wake_id": wake_id,
            },
        )
    try:
        await _run_wake(job, wake_role=role)
    except Exception as exc:  # noqa: BLE001
        logger.exception("accepted wake failed: %s", exc)
        incr("wake_failed")
    finally:
        if event_id:
            _in_flight_wakes.pop(event_id, None)
        async with _gate_lock(agent_id):
            _running_by_agent[agent_id] = max(0, _running_by_agent.get(agent_id, 1) - 1)
            if role == "book":
                _book_running_by_agent[agent_id] = max(
                    0, _book_running_by_agent.get(agent_id, 1) - 1
                )
                _clear_book_wake(agent_id, wake_id)


#: Background deliveries still in flight (run persist, completion POST).
#: Strong references, so a task cannot be garbage-collected mid-send, and the
#: busy check counts them: a wake whose result is still being delivered keeps
#: the sandbox out of standby.
_outstanding_deliveries: set[asyncio.Task[Any]] = set()


def _track_delivery(coro: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    _outstanding_deliveries.add(task)
    task.add_done_callback(_outstanding_deliveries.discard)
    return task


def _persist_run_background(
    run_payload: dict[str, Any] | None, *, journal_key: str = ""
) -> None:
    """Journal the result, then deliver it until the control plane acks it.

    The send is tracked, so the sandbox stays busy (and out of standby) while
    it retries; the journal entry outlives the process, so ``os._exit``, a
    crash or a restart does not lose it -- the next process re-sends it.
    ``journal_key`` is the envelope's event id (the accept record's key).
    """
    if not isinstance(run_payload, dict) or not run_payload:
        return
    payload = dict(run_payload)
    event_id = str(
        (_erun_event_id(payload)) or ""
    ).strip()
    if not event_id:
        return
    key = journal_key or event_id
    _journal_write(key, {"state": "result", "event_id": event_id, "payload": payload})
    _track_delivery(_deliver_run(key, event_id, payload))


# --- run journal: an accepted wake's outcome survives the process -------------
#
# One small file per accepted wake, written with tmp + fsync + rename so a
# crash never leaves half a record:
#
#   accepted  written at /wake accept, before the wake starts;
#   result    replaces it with the run payload before the first send;
#   (gone)    deleted once the control plane acknowledges the persist.
#
# On boot, a ``result`` is re-sent, and an ``accepted`` left by an earlier
# process becomes an ``interrupted`` run -- that process died mid-wake (the
# stall watchdog's ``os._exit`` skips every cleanup handler). The journal
# survives restarts and standby, not VM replacement.

#: Minted once per process. Two attempts at one event from different
#: generations mean the worker restarted in between.
_WORKER_GENERATION = f"gen-{uuid.uuid4().hex[:12]}"
#: Pauses between persist attempts while this process keeps retrying.
RUN_DELIVERY_BACKOFF_S = (2.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0)
#: Past this, stop counting as busy and leave the entry to the journal sweep.
RUN_DELIVERY_BUSY_S = 900.0
#: How often leftover journal results are re-sent.
JOURNAL_SWEEP_S = 600.0
_delivery_sleep = asyncio.sleep
_delivering: set[str] = set()


def _journal_dir() -> Path | None:
    raw = (os.getenv("CONDUENCE_JOURNAL_DIR") or "").strip()
    if raw:
        return None if raw.lower() in {"0", "off", "false"} else Path(raw)
    if (os.getenv("BL_NAME") or "").strip():
        return Path("/var/lib/conduence/journal")
    return None


def _journal_path(key: str) -> Path | None:
    folder = _journal_dir()
    if folder is None or not key:
        return None
    return folder / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:32]}.json"


def _journal_write(key: str, record: dict[str, Any]) -> None:
    path = _journal_path(key)
    if path is None:
        return
    entry = {"key": key, "worker_generation": _WORKER_GENERATION, **record}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(entry, handle, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        incr("journal_write_failed")
        logger.warning("journal write failed key=%s: %s", key, exc)


def _journal_drop(key: str) -> None:
    path = _journal_path(key)
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("journal drop failed key=%s: %s", key, exc)


def _journal_entries() -> list[dict[str, Any]]:
    folder = _journal_dir()
    if folder is None or not folder.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for path in sorted(folder.glob("*.json")):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("journal entry unreadable %s: %s", path.name, exc)
            continue
        if isinstance(entry, dict) and entry.get("key"):
            entries.append(entry)
    return entries


def _journal_meta(envelope: dict[str, Any], *, wake_role: str) -> dict[str, Any]:
    """Who this wake is for and which attempt it is, from its envelope."""
    payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else {}
    return {
        "event_id": str(envelope.get("event_id") or "").strip(),
        "agent_id": str(envelope.get("agent_id") or AGENT_ID or ""),
        "user_id": str(envelope.get("user_id") or USER_ID or ""),
        "trigger_id": str(_trigger_from_envelope(envelope, payload).get("trigger_id") or ""),
        "wake_role": wake_role,
        "kind": str(envelope.get("kind") or "trigger"),
        "source": str(envelope.get("source") or "sandbox_wake"),
        "attempt_id": str(envelope.get("attempt_id") or ""),
        "worker_generation": _WORKER_GENERATION,
    }


def _journal_accept(envelope: dict[str, Any], *, wake_role: str) -> None:
    """Record an accepted wake, before it starts."""
    meta = _journal_meta(envelope, wake_role=wake_role)
    _journal_write(meta["event_id"], {"state": "accepted", **meta, "accepted_at": time.time()})


def _terminal_run_payload(
    meta: dict[str, Any], *, error_class: str, error: str
) -> dict[str, Any]:
    """A run row for a wake that ended without one: deadline, crash, restart.

    ``status`` stays ``failed`` (a database without the wake-outcomes
    migration still accepts it); ``error_class`` says which kind of failure.
    """
    from contracts.runtime.run import new_id, now_iso

    event_id = str(meta.get("event_id") or "")
    if meta.get("wake_role") == "book":
        event_id = _book_run_event_id(event_id)
    accepted_at = meta.get("accepted_at")
    started = (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(accepted_at)))
        if isinstance(accepted_at, (int, float))
        else now_iso()
    )
    return {
        "run": {
            "run_id": new_id("run"),
            "user_id": str(meta.get("user_id") or ""),
            "agent_id": str(meta.get("agent_id") or ""),
            "trigger_id": str(meta.get("trigger_id") or ""),
            "event_id": event_id,
            "utc_now": started,
            "kind": str(meta.get("kind") or "trigger"),
            "source": str(meta.get("source") or ""),
            "status": "failed",
            "error": error,
            "error_class": error_class,
            "attempt_id": str(meta.get("attempt_id") or ""),
            "worker_generation": str(meta.get("worker_generation") or _WORKER_GENERATION),
            "created_at": started,
            "completed_at": now_iso(),
        }
    }


async def _persist_run_attempt(event_id: str, run_payload: dict[str, Any]) -> str:
    """One persist POST: ``acked``, ``retry`` (5xx, 408, 429, network) or
    ``rejected`` (any other 4xx, or no control plane configured)."""
    base = (os.getenv("CONTROL_PLANE_URL") or "").rstrip("/")
    if not base or not event_id:
        logger.error("run persist skipped CONTROL_PLANE_URL=%s event_id=%s", bool(base), event_id)
        return "rejected"
    headers = {"Authorization": f"Bearer {WAKE_AUTH_TOKEN}"} if WAKE_AUTH_TOKEN else {}
    try:
        async with _http(30.0) as client:
            res = await client.post(
                f"{base}/api/internal/orchestrator-runs/{event_id}",
                headers=headers,
                json=run_payload,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("run persist failed event_id=%s: %s", event_id, exc)
        return "retry"
    if res.status_code < 400:
        logger.info("run persisted via control plane event_id=%s", event_id)
        return "acked"
    logger.warning(
        "run persist HTTP %s event_id=%s: %s",
        res.status_code,
        event_id,
        (res.text or "")[:300],
    )
    return "retry" if res.status_code >= 500 or res.status_code in (408, 429) else "rejected"


async def _deliver_run(key: str, event_id: str, payload: dict[str, Any]) -> str:
    """Persist until acknowledged, then drop the journal entry.

    A ``rejected`` payload is dropped too (it will never be accepted, and is
    logged). One process retries for ``RUN_DELIVERY_BUSY_S`` and then leaves
    the entry to the sweep, so a long control-plane outage does not hold the
    sandbox awake for hours.
    """
    if key in _delivering:
        return "in_flight"
    _delivering.add(key)
    try:
        waited = 0.0
        for pause in (0.0, *RUN_DELIVERY_BACKOFF_S):
            if pause:
                if waited + pause > RUN_DELIVERY_BUSY_S:
                    break
                await _delivery_sleep(pause)
                waited += pause
            outcome = await _persist_run_attempt(event_id, payload)
            if outcome in ("acked", "rejected"):
                if outcome == "rejected":
                    incr("run_delivery_rejected")
                _journal_drop(key)
                return outcome
        incr("run_delivery_deferred")
        return "deferred"
    finally:
        _delivering.discard(key)


def _replay_journal(*, interrupted_only_other_generations: bool = True) -> int:
    """Re-send every journaled result; turn an orphaned accept into a run.

    At boot every ``accepted`` entry belongs to a dead process. On the
    periodic sweep only entries from other generations are orphans -- this
    process's own accepts are wakes still running.
    """
    resent = 0
    for entry in _journal_entries():
        key = str(entry.get("key") or "")
        state = entry.get("state")
        if state == "accepted":
            if (
                interrupted_only_other_generations
                and entry.get("worker_generation") == _WORKER_GENERATION
            ):
                continue
            payload = _terminal_run_payload(
                entry,
                error_class="interrupted",
                error="worker process ended with the wake accepted and no result",
            )
            event_id = _erun_event_id(payload)
            _journal_write(key, {"state": "result", "event_id": event_id, "payload": payload})
            entry = {"key": key, "state": "result", "event_id": event_id, "payload": payload}
        if entry.get("state") == "result" and isinstance(entry.get("payload"), dict):
            _track_delivery(
                _deliver_run(key, str(entry.get("event_id") or ""), entry["payload"])
            )
            resent += 1
    return resent


async def _journal_sweep_loop() -> None:
    while True:
        await asyncio.sleep(JOURNAL_SWEEP_S)
        try:
            _replay_journal()
        except Exception as exc:  # noqa: BLE001
            logger.warning("journal sweep failed: %s", exc)


def _stamp_run_identity(payload_dict: dict[str, Any] | None, *, attempt_id: str) -> None:
    run_row = payload_dict.get("run") if isinstance(payload_dict, dict) else None
    if isinstance(run_row, dict):
        run_row["attempt_id"] = attempt_id
        run_row["worker_generation"] = _WORKER_GENERATION


def _stamp_langsmith_trace_id(
    run_payload: dict[str, Any] | None, ls_run: Any
) -> dict[str, Any] | None:
    """Copy the LangSmith root run id onto the one-way CP persist payload."""
    if not isinstance(run_payload, dict) or not run_payload:
        return run_payload
    rid = str(getattr(ls_run, "id", "") or "").strip()
    if not rid:
        return run_payload
    payload = dict(run_payload)
    payload["langsmith_trace_id"] = rid
    run = payload.get("run")
    if isinstance(run, dict):
        run = dict(run)
        run["langsmith_trace_id"] = rid
        snap = run.get("context_snapshot")
        if isinstance(snap, dict):
            snap = dict(snap)
            snap["langsmith_trace_id"] = rid
            run["context_snapshot"] = snap
        payload["run"] = run
    return payload


def _erun_event_id(run_payload: dict[str, Any]) -> str:
    run = run_payload.get("run") if isinstance(run_payload.get("run"), dict) else {}
    return str(run.get("event_id") or "")


def _paper_operations(payload_dict: dict[str, Any]) -> list[dict[str, Any]]:
    """Operations on this payload's paper intent — what the CP books on arrival."""
    intent = payload_dict.get("execution_intent")
    if not isinstance(intent, dict) or intent.get("trading_mode") != "paper":
        return []
    return [op for op in (intent.get("operations") or []) if isinstance(op, dict)]


def _response_json(res: Any) -> dict[str, Any]:
    try:
        body = res.json()
    except Exception:  # noqa: BLE001 — a 2xx with no JSON body is still a 2xx
        return {}
    return body if isinstance(body, dict) else {}


async def _persist_run_now(event_id: str, run_payload: dict[str, Any]) -> bool:
    """POST one run payload to the control plane. True only on HTTP < 400."""
    base = (os.getenv("CONTROL_PLANE_URL") or "").rstrip("/")
    eid = str(
        ((run_payload.get("run") or {}) if isinstance(run_payload.get("run"), dict) else {}).get(
            "event_id"
        )
        or event_id
        or ""
    ).strip()
    if not base or not eid or not isinstance(run_payload, dict):
        logger.error(
            "close persist skipped CONTROL_PLANE_URL=%s event_id=%s",
            bool(base),
            eid,
        )
        return False
    token = WAKE_AUTH_TOKEN
    try:

        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with _http(30.0) as client:
            res = await client.post(
                f"{base}/api/internal/orchestrator-runs/{eid}",
                headers=headers,
                json=run_payload,
            )
        if res.status_code >= 400:
            logger.warning(
                "run persist HTTP %s event_id=%s: %s",
                res.status_code,
                eid,
                (res.text or "")[:300],
            )
            return False
        logger.info("run persisted via control plane event_id=%s", eid)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("run persist failed event_id=%s: %s", eid, exc)
        return False


async def _post_paper_intent(body: dict[str, Any]) -> dict[str, Any] | None:
    """POST a mid-wake paper intent; the CP books it. Its ``booked`` rows on success."""
    base = (os.getenv("CONTROL_PLANE_URL") or "").rstrip("/")
    if not base or not isinstance(body, dict):
        logger.error("paper intent skipped CONTROL_PLANE_URL=%s", bool(base))
        return None
    token = WAKE_AUTH_TOKEN
    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with _http(30.0) as client:
            res = await client.post(
                f"{base}/api/internal/trading/paper-intents",
                headers=headers,
                json=body,
            )
        if res.status_code >= 400:
            logger.warning(
                "paper intent HTTP %s run_id=%s: %s",
                res.status_code,
                body.get("run_id"),
                (res.text or "")[:300],
            )
            return None
        booked = _response_json(res).get("booked")
        return booked if isinstance(booked, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper intent failed: %s", exc)
        return None


def _payload_agent_id(payload_dict: dict[str, Any], fallback: str = "") -> str:
    run = payload_dict.get("run") if isinstance(payload_dict, dict) else None
    run_agent = str((run or {}).get("agent_id") or "") if isinstance(run, dict) else ""
    return str(run_agent or fallback or AGENT_ID or "").strip()


def _apply_booked(booked: Any, *, agent_id: str = "") -> None:
    """Fold the rows the control plane booked into this sandbox's local book.

    Only what the CP reports: a replayed operation books nothing and reports
    nothing, so a realized P&L can never be banked here twice.
    """
    if not isinstance(booked, dict):
        return
    for row in booked.get("closed") or []:
        if isinstance(row, dict):
            _settle_local_position(row, agent_id=agent_id)
    for row in booked.get("opened") or []:
        if isinstance(row, dict):
            _append_local_position(row, agent_id=agent_id)
    for row in booked.get("adjusted") or []:
        if isinstance(row, dict):
            _merge_local_position(row, agent_id=agent_id)


async def _ack_and_apply_committed(
    payload_dict: dict[str, Any], *, agent_id: str = ""
) -> bool:
    """Book a paper wake's intent through the CP, then apply what it booked.

    Paper operations go out on the trading request/response call and are
    waited on, so the local book moves only with the control plane's. The run
    itself still leaves as a one-way report on the background persist. A live
    intent rides that report: the CP books it after the venue answers.

    Returns True when this call already persisted the run, so the later
    background delivery path must not POST it again — never, now: booking and
    the run report are separate calls.
    """
    if not isinstance(payload_dict, dict) or not _paper_operations(payload_dict):
        return False
    run = payload_dict.get("run") if isinstance(payload_dict.get("run"), dict) else {}
    intent = payload_dict.get("execution_intent") or {}
    booked = await _post_paper_intent(
        {
            "user_id": str(intent.get("user_id") or ""),
            "agent_id": str(intent.get("agent_id") or ""),
            "run_id": str(run.get("run_id") or ""),
            "trigger_id": str(run.get("trigger_id") or ""),
            "execution_intent": intent,
        }
    )
    if booked is None:
        raise RuntimeError("control-plane paper booking failed")
    # No dispatcher push here: the CP pushes the post-booking book before it
    # answers, so the dispatcher's mapping moves with the rows applied below.
    _apply_booked(booked, agent_id=_payload_agent_id(payload_dict, agent_id))
    return False


def _self_url() -> str:
    return _runtime_public_url or (os.getenv("SANDBOX_PUBLIC_URL") or "").strip()


def _dispatcher_url() -> str:
    """The completion target supplied at create time or by reconciliation."""
    return _runtime_dispatcher_url or (os.getenv("EVENT_DISPATCHER_URL") or "").rstrip("/")


def _self_heartbeat_gateway_headers() -> dict[str, str]:
    """Authenticate a self-heartbeat through the Blaxel public gateway.

    The gateway rejects an otherwise healthy ``/health`` request before it
    reaches this VM unless it can resolve the workspace and authenticate the
    caller.  Keep these distinct from the worker's own ``WAKE_AUTH_TOKEN``
    and from MCP capability tokens: neither authorizes gateway dispatch.
    """
    token = (os.getenv("MCP_GATEWAY_TOKEN") or os.getenv("BL_API_KEY") or "").strip()
    workspace = (os.getenv("BL_WORKSPACE") or "").strip()
    if not token:
        return {}
    headers = {"X-Blaxel-Authorization": f"Bearer {token}"}
    if workspace:
        headers["X-Blaxel-Workspace"] = workspace
    return headers


def _dispatcher_completion_headers() -> dict[str, str]:
    """Authenticate a wake-completion POST to the event dispatcher.

    The Blaxel gateway is the hop (``X-Blaxel-Authorization``, same token as
    the self-heartbeat), and the dispatcher's own app-level Bearer rides in
    ``Authorization``. Unset token envs degrade to the occupancy-poll
    backstop, never to a failed wake.
    """
    headers = _self_heartbeat_gateway_headers()
    app_token = (os.getenv("EVENT_DISPATCHER_AUTH_TOKEN") or "").strip()
    if app_token:
        headers["Authorization"] = f"Bearer {app_token}"
        # The Blaxel gateway strips Authorization; this one reaches the app.
        headers["X-Conduence-Auth"] = f"Bearer {app_token}"
    return headers


def _notify_wake_complete(
    *,
    event_id: str = "",
    agent_id: str = "",
    wake_id: str = "",
    sandbox_name: str = "",
) -> None:
    """Tell the dispatcher this wake finished, best-effort and fire-and-forget.

    Fast release path: the dispatcher frees the slot claimed under
    ``event_id``, drops this agent's admission, and drains its parked queue.
    A failed POST (or a dropped packet) is not a failure — the occupancy poll
    frees the capacity on its next tick, and the dispatcher's release is
    idempotent per event_id so a retry can never double-free.
    """
    base = _dispatcher_url()
    eid = str(event_id or "").strip()
    if not base or not eid:
        return

    async def _send() -> None:
        # Three tries close together: the dispatcher's release is idempotent
        # per event id, and the occupancy probe is the backstop after that.
        for pause in (0.0, 1.0, 3.0):
            if pause:
                await _delivery_sleep(pause)
            if await _send_once():
                return

    async def _send_once() -> bool:
        try:
            async with _http(5.0) as client:
                res = await client.post(
                    f"{base}/internal/wake-complete",
                    headers=_dispatcher_completion_headers(),
                    json={
                        "event_id": eid,
                        "agent_id": str(agent_id or "").strip(),
                        "wake_id": str(wake_id or "").strip(),
                        "sandbox_name": str(sandbox_name or "").strip(),
                    },
                )
            if res.status_code >= 400:
                logger.warning(
                    "wake-complete HTTP %s event_id=%s: %s",
                    res.status_code,
                    eid,
                    (res.text or "")[:200],
                )
                return res.status_code < 500
            logger.info("wake-complete sent event_id=%s", eid)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("wake-complete failed event_id=%s: %s", eid, exc)
            return False

    _track_delivery(_send())


def _is_busy() -> bool:
    """Whether this sandbox has work that must not be suspended.

    A running wake, or a finished wake whose run persist or completion POST is
    still in flight -- suspending then loses the result.
    """
    return bool(
        _active_wakes or _precommit_inflight or _commit_inflight or _outstanding_deliveries
    )


# --- keep-alive: hold Blaxel's standby off while busy -------------------------
#
# A Blaxel sandbox goes to standby ~15 s after it loses its active inbound
# connections. A wake waiting on an outbound model call has none, so it could
# be suspended mid-wake (the watchdog then saw a frozen event loop and exited).
# The sandbox-api's documented remedy is a process started with
# ``keepAlive: true``: standby is disabled while it runs. One such process is
# held while ``_is_busy()`` and killed when the sandbox goes idle.

#: Seconds one keep-alive process holds standby off (its ``timeout``).
KEEPALIVE_HOLD_S = 600
#: Re-arm well before the hold runs out.
KEEPALIVE_RENEW_S = 300
#: How often the keep-alive loop checks ``_is_busy()``.
KEEPALIVE_TICK_S = 5.0

_keepalive_name = ""
_keepalive_started_at = 0.0
_keepalive_task: asyncio.Task[Any] | None = None


def _sandbox_api_url() -> str:
    """The in-sandbox sandbox-api, or "" outside a Blaxel sandbox."""
    explicit = (os.getenv("SANDBOX_API_URL") or "").strip().rstrip("/")
    if explicit:
        return "" if explicit.lower() in {"0", "off", "false"} else explicit
    return "http://127.0.0.1:8080" if (os.getenv("BL_NAME") or "").strip() else ""


async def _sandbox_api(method: str, path: str, body: dict[str, Any] | None = None) -> int:
    """One call to the local sandbox-api. Returns the HTTP status."""
    async with _http(5.0) as client:
        if body is None:
            res = await client.request(method, f"{_sandbox_api_url()}{path}")
        else:
            res = await client.request(method, f"{_sandbox_api_url()}{path}", json=body)
    return int(res.status_code)


async def _keepalive_tick(now: float) -> str:
    """Arm, renew or release the keep-alive process. Returns what it did."""
    global _keepalive_name, _keepalive_started_at
    if not _sandbox_api_url():
        return "disabled"
    if _is_busy():
        if _keepalive_name and now - _keepalive_started_at < KEEPALIVE_RENEW_S:
            return "held"
        name = f"conduence-keepalive-{int(now)}"
        status = await _sandbox_api(
            "POST",
            "/process",
            {
                "name": name,
                "command": f"sleep {KEEPALIVE_HOLD_S}",
                "keepAlive": True,
                "timeout": KEEPALIVE_HOLD_S,
                "waitForCompletion": False,
            },
        )
        if status >= 400:
            incr("keepalive_failed")
            return "failed"
        previous, _keepalive_name, _keepalive_started_at = _keepalive_name, name, now
        if previous:
            await _sandbox_api("DELETE", f"/process/{previous}/kill")
        incr("keepalive_armed")
        return "armed"
    if _keepalive_name:
        previous, _keepalive_name = _keepalive_name, ""
        await _sandbox_api("DELETE", f"/process/{previous}/kill")
        return "released"
    return "idle"


async def _keepalive_loop() -> None:
    while True:
        try:
            await _keepalive_tick(time.time())
        except Exception as exc:  # noqa: BLE001
            incr("keepalive_failed")
            logger.warning("keep-alive tick failed: %s", exc)
        await asyncio.sleep(KEEPALIVE_TICK_S)


async def _ping_self() -> None:
    global _heartbeat_inflight, _heartbeat_warned_no_url
    url = _self_url()
    if not url:
        if not _heartbeat_warned_no_url:
            logger.warning(
                "self-heartbeat: no sandbox public URL known — disabled for this "
                "process (see POST /runtime-env)"
            )
            _heartbeat_warned_no_url = True
        _heartbeat_inflight = False
        return
    _heartbeat_warned_no_url = False
    timeout = _self_heartbeat_timeout_s()
    try:

        # A fresh client per tick, on purpose — a new connection is the
        # closest available proxy for "genuinely new inbound traffic", which
        # is the whole (unverified — see docs/ORCHESTRATOR.md) hypothesis
        # this mitigation rests on.
        async with _http(timeout) as client:
            resp = await client.get(
                f"{url.rstrip('/')}/health",
                headers=_self_heartbeat_gateway_headers(),
            )
        incr("self_heartbeat_sent")
        if resp.status_code != 200:
            incr("self_heartbeat_bad_status")
            logger.debug("self-heartbeat non-200: %s", resp.status_code)
    except Exception as exc:  # noqa: BLE001
        incr("self_heartbeat_failed")
        logger.debug("self-heartbeat ping failed (will retry next tick): %s", exc)
    finally:
        _heartbeat_inflight = False


async def _self_heartbeat_loop() -> None:
    """Best-effort mitigation for Blaxel's undocumented sandbox idle timer —
    see docs/ORCHESTRATOR.md, "Standby mitigation: self-heartbeat". Free-
    running for the process lifetime and a no-op whenever idle, same shape
    and same philosophy as ``_stall_watchdog``. Never touches /wake or
    anything that enqueues work — it cannot make itself artificially "busy"
    (see ``_is_busy``, which reads only queue depth and wake counters, none
    of which /health's handler touches).
    """
    global _heartbeat_inflight
    while True:
        await asyncio.sleep(_self_heartbeat_interval_s())
        if not _self_heartbeat_enabled():
            continue
        if not _is_busy():
            continue
        if _heartbeat_inflight:
            # Previous ping still in flight — skip this tick rather than
            # stack a second concurrent request. Self-healing: the next tick
            # tries again.
            continue
        _heartbeat_inflight = True
        asyncio.create_task(_ping_self())


def _apply_config_snapshot(body: dict[str, Any]) -> list[str]:
    """Install a versioned config snapshot into the agent's runtime.

    Keyed by agent, never process-wide. A VM-wide snapshot was last-writer-wins
    across tenants: it is the write that made agent A's config visible to agent
    B and suppressed B's own bootstrap.
    """
    if not isinstance(body, dict) or not body:
        return []
    agents = body.get("agents")
    if isinstance(agents, dict) and agents:
        keys: list[str] = []
        for raw_id, snap in agents.items():
            aid = str(raw_id or "").strip()
            if not aid or not isinstance(snap, dict):
                continue
            runtime = _runtime_for(aid, str(snap.get("user_id") or ""))
            epoch = _config_epoch(snap)
            if epoch < runtime.config_epoch:
                continue
            runtime.config_snapshot = dict(snap)
            runtime.config_epoch = epoch
            keys.append(aid)
        states = body.get("states")
        if isinstance(states, dict):
            for raw_id, state in states.items():
                aid = str(raw_id or "").strip()
                runtime = _runtimes.get(aid) if aid else None
                if (
                    aid
                    and isinstance(state, dict)
                    and runtime is not None
                    and _config_epoch(
                        (agents or {}).get(raw_id)
                        if isinstance(agents, dict)
                        else {}
                    )
                    >= runtime.config_epoch
                ):
                    _apply_state_payload(state, agent_id=aid)
        return sorted(keys or _runtimes.keys())
    snap = {k: v for k, v in body.items() if k not in {"agents", "states", "runtime_generation"}}
    # The flat form is what the /wake envelope sends
    # (``lifecycle.config_snapshot``), and it always stamps agent_id. Without
    # a resolvable id there is nowhere to put it: dropping it is the only safe
    # answer on a node several tenants share.
    agent_id = str(body.get("agent_id") or AGENT_ID or "").strip()
    if not agent_id:
        logger.warning("config snapshot with no agent_id discarded")
        return []
    runtime = _runtime_for(agent_id, str(snap.get("user_id") or ""))
    epoch = _config_epoch(snap)
    if epoch < runtime.config_epoch:
        return []
    runtime.config_snapshot = dict(snap)
    runtime.config_epoch = epoch
    return sorted(snap.keys())


def _config_epoch(snapshot: dict[str, Any]) -> int:
    """Return a safe monotonic version from a control-plane config snapshot."""
    try:
        return max(0, int(snapshot.get("version") or 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def _apply_state_payload(body: dict[str, Any], *, agent_id: str = "") -> dict[str, Any]:
    """Reset local book from a control-plane /state (or bootstrap) payload.

    The producer (``lifecycle.open_positions_state_payload``) still sends full
    rows — projecting there would let an old, un-upgraded sandbox rebuild
    defaulted full patches from a slim row and blank the DB. This is the
    consumer side: the sandbox's own book only ever needs DECISION_FIELDS.
    """
    from contracts.runtime.position import decision_view

    if not isinstance(body, dict):
        body = {}
    aid = str(agent_id or body.get("agent_id") or AGENT_ID or "").strip()
    if not aid:
        logger.warning("state payload with no agent_id discarded")
        return {"open_positions": 0, "position_version": 0, "agent_id": ""}
    rt = _runtime_for(aid)
    target_positions = rt.open_positions
    positions = body.get("open_positions")
    with _positions_lock:
        if isinstance(positions, list):
            target_positions.clear()
            target_positions.extend(
                decision_view(p) for p in positions if isinstance(p, dict)
            )
        try:
            version = int(body.get("position_version") or rt.position_version)
        except (TypeError, ValueError):
            version = rt.position_version
        rt.position_version = version
        if body.get("realized_pnl_usd") is not None:
            try:
                rt.realized_pnl_usd = float(body["realized_pnl_usd"])
            except (TypeError, ValueError):
                pass
        return {
            "open_positions": len(target_positions),
            "position_version": rt.position_version,
            "realized_pnl_usd": rt.realized_pnl_usd,
            "agent_id": aid,
        }


#: Settings the dispatcher may refresh on a running VM through the envelope's
#: ``runtime_env``. Everything else is fixed at sandbox creation. Timeouts are
#: here because ``LLM_*``/``MCP_TIMEOUT_*`` reached a sandbox only when it was
#: created, so a deployed change never reached VMs already running.
_RUNTIME_ENV_PREFIXES = ("LLM_", "MCP_TIMEOUT_")
_RUNTIME_ENV_KEYS = frozenset({"WAKE_TIMEOUT_S"})


def _apply_runtime_env(runtime_env: dict[str, Any]) -> dict[str, Any]:
    """Apply runtime URLs and allowlisted settings; empty values are ignored.

    Called by ``/runtime-env`` and on every wake (the envelope carries it), so
    a restarted worker recovers its heartbeat and completion URLs on its first
    wake instead of waiting for an ops push that may never come.
    """
    global _runtime_dispatcher_url, _runtime_public_url
    if not isinstance(runtime_env, dict):
        return {}
    url = str(runtime_env.get("sandbox_public_url") or "").strip()
    if url:
        _runtime_public_url = url
    dispatcher_url = str(runtime_env.get("event_dispatcher_url") or "").strip().rstrip("/")
    if dispatcher_url:
        _runtime_dispatcher_url = dispatcher_url
    applied: list[str] = []
    settings = runtime_env.get("env")
    if isinstance(settings, dict):
        for key, value in settings.items():
            name = str(key or "").strip()
            if not name or value in (None, ""):
                continue
            # Timeout settings only: never let an envelope set a credential.
            if "TIMEOUT" in name and (
                name in _RUNTIME_ENV_KEYS or name.startswith(_RUNTIME_ENV_PREFIXES)
            ):
                os.environ[name] = str(value)
                applied.append(name)
    return {
        "sandbox_public_url": _runtime_public_url,
        "event_dispatcher_url": _runtime_dispatcher_url,
        "env": sorted(applied),
    }


async def _ensure_runtime_bootstrap(envelope: dict[str, Any]) -> None:
    """Rehydrate in-memory config and book from the wake envelope.

    The envelope is the only source. The event dispatcher fills both on every
    wake from the snapshot the control plane pushed it, so a wake that floats
    to whichever node is free carries everything that node needs -- no
    per-tenant filesystem, no version check that could go stale, and no
    second fetch racing the first.

    There is no control-plane fallback any more. It read the same
    ``lifecycle.config_snapshot`` the envelope already carries, so it could
    only ever repeat what was here or paper over a dispatcher that had not
    learned the agent yet. Papering over that is worse than failing: the
    caller refuses a wake with no config, which is loud, whereas a silent
    second fetch turned a stale push into a wake that ran on old config.
    """
    agent_id = str(envelope.get("agent_id") or AGENT_ID or "").strip()
    runtime_env = envelope.get("runtime_env")
    if isinstance(runtime_env, dict) and runtime_env:
        _apply_runtime_env(runtime_env)
    cfg = envelope.get("config")
    if isinstance(cfg, dict) and cfg:
        keys = _apply_config_snapshot(cfg)
        logger.info("bootstrap applied envelope config keys=%s", keys)
    else:
        incr("envelope_config_miss")
    state = envelope.get("state")
    if isinstance(state, dict) and state:
        applied = _apply_state_payload(state, agent_id=agent_id)
        logger.info("bootstrap applied envelope state %s", applied)


def _envelope_book_version(envelope: dict[str, Any]) -> int:
    try:
        return int(envelope.get("position_version") or 0)
    except (TypeError, ValueError):
        return 0


_NEWSLIQUID_EVENT_TIME_SOURCE = "newsliquid.createdAt"


def _stamp_newsliquid_wake_start(
    payload: dict[str, Any],
    *,
    source: str,
    wake_role: str,
    wake_started_at_ms: int,
) -> dict[str, Any]:
    """Stamp start-latency onto payload; return span/metadata clock attrs.

    Never fabricates a latency sample when ``provider_created_at_ms`` is
    missing or invalid. Book wakes are labeled with ``wake_role=book`` so
    operational p50/p99 can exclude them.
    """
    attrs: dict[str, Any] = {"conduence.wake_role": wake_role}
    source_norm = str(source or "").strip().lower()
    event_time_source = str(payload.get("event_time_source") or "").strip()
    if event_time_source:
        attrs["conduence.event_time_source"] = event_time_source
    elif source_norm == "newsliquid":
        attrs["conduence.event_time_source"] = _NEWSLIQUID_EVENT_TIME_SOURCE

    wss = str(payload.get("wss_received_at") or "").strip()
    if wss:
        attrs["conduence.wss_received_at"] = wss

    created_ms: int | None = None
    raw_ms = payload.get("provider_created_at_ms")
    try:
        if raw_ms is not None and raw_ms != "":
            created_ms = int(raw_ms)
    except (TypeError, ValueError):
        created_ms = None
    if created_ms is not None and created_ms <= 0:
        created_ms = None

    if created_ms is None:
        if source_norm == "newsliquid":
            attrs["conduence.event_time_valid"] = False
        return attrs

    latency = int(wake_started_at_ms) - created_ms
    attrs["conduence.provider_created_at_ms"] = created_ms
    attrs["conduence.event_time_valid"] = True
    attrs["conduence.newsliquid_event_to_wake_start_ms"] = latency
    payload["newsliquid_event_to_wake_start_ms"] = latency
    if source_norm == "newsliquid":
        record_newsliquid_latency_ms(
            "conduence.newsliquid.event_to_wake_start_ms",
            latency,
            source=source_norm,
            wake_role=wake_role,
            service=(
                os.getenv("OTEL_SERVICE_NAME")
                or os.getenv("BL_SERVICE_NAME")
                or "conduence-orchestrator-sandbox"
            ),
            event_time_valid=True,
        )
    return attrs


def _optional_ms(value: Any) -> int | None:
    try:
        if value in (None, ""):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _copy_ingestion_hop_attrs(payload: dict[str, Any], attrs: dict[str, Any]) -> None:
    """Export ingestion-side hop stamps onto LangSmith / OTel attrs.

    ``wake_request_sent_at_ms`` is already on the envelope; the root used to
    drop it, so WSS → enqueue was invisible in LangSmith. Same-host duration
    only — do not publish enqueue → dequeue as a duration here; that delta
    crosses the ingestion/sandbox clocks.
    """
    sent = _optional_ms(payload.get("wake_request_sent_at_ms"))
    if sent is not None:
        attrs["conduence.wake_request_sent_at_ms"] = sent
    for key in ("ingestion_semaphore_wait_ms", "sandbox_lock_wait_ms"):
        wait = _optional_ms(payload.get(key))
        if wait is not None:
            attrs[f"conduence.{key}"] = wait
    wss_ms = _optional_ms(payload.get("wss_received_at_ms"))
    if sent is None or wss_ms is None or wss_ms <= 0 or sent < wss_ms:
        return
    attrs["conduence.wss_to_wake_request_sent_ms"] = sent - wss_ms


def _stamp_hop_clocks(
    payload: dict[str, Any],
    *,
    wake_started_at_ms: int,
    worker_dequeued_at_ms: Any = None,
) -> dict[str, Any]:
    """Persist worker-side hop clocks onto the payload; return span attrs.

    ``wss_received_at_ms`` is stamped on the ingestion host while
    dequeued/started are stamped here, so a negative cross-host delta is an
    NTP-offset artifact, not a latency sample — flag it as
    ``clock_skew_suspected`` instead of publishing a negative duration.
    """
    attrs: dict[str, Any] = {}
    started = int(wake_started_at_ms)
    payload["agent_started_at_ms"] = started
    attrs["conduence.agent_started_at_ms"] = started
    _copy_ingestion_hop_attrs(payload, attrs)

    dequeued = _optional_ms(worker_dequeued_at_ms)
    if dequeued is not None:
        payload["worker_dequeued_at_ms"] = dequeued
        attrs["conduence.worker_dequeued_at_ms"] = dequeued

    wss_ms = _optional_ms(payload.get("wss_received_at_ms"))
    if wss_ms is None or wss_ms <= 0:
        return attrs
    attrs["conduence.wss_received_at_ms"] = wss_ms
    if wss_ms > started or (dequeued is not None and wss_ms > dequeued):
        payload["clock_skew_suspected"] = True
        attrs["conduence.clock_skew_suspected"] = True
        return attrs
    delta = started - wss_ms
    payload["wss_to_agent_started_ms"] = delta
    attrs["conduence.wss_to_agent_started_ms"] = delta
    return attrs


def _book_run_event_id(event_id: str) -> str:
    """The persist key for a book wake: ``<event>:book``, suffixed once.

    persist_run_payload is unique on (trigger_id, event_id), so a book wake
    reviewing the same trigger event as its paired research wake needs a
    distinct key, or one run silently overwrites the other.

    The dispatcher claims a book wake's slot under ``<event>:book`` and sends
    that id on the envelope, so it normally arrives suffixed. Suffixing it
    again produced ``<event>:book:book`` for every stored book run.
    """
    eid = str(event_id or "")
    if not eid or eid.endswith(":book"):
        return eid
    return f"{eid}:book"


def _trigger_from_envelope(envelope: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """The wake's trigger policy. Prefer the full policy; never reduce to id-only."""
    local_trigger_id = str(payload.get("local_trigger_id") or "")
    policy = payload.get("trigger_policy")
    if not isinstance(policy, dict):
        policy = envelope.get("trigger_policy") if isinstance(envelope, dict) else {}
    if not isinstance(policy, dict):
        policy = {}
    trigger = {
        "trigger_id": local_trigger_id or str(policy.get("trigger_id") or ""),
        "agent_status": str(policy.get("agent_status") or "active"),
        "enabled_capabilities": list(policy.get("enabled_capabilities") or [])
        if isinstance(policy.get("enabled_capabilities"), list)
        else [],
        "thesis_text": str(policy.get("thesis_text") or ""),
        "min_edge": policy.get("min_edge"),
        "entry_confidence_threshold": policy.get("entry_confidence_threshold"),
        "entry_conviction_threshold": policy.get("entry_conviction_threshold"),
        "topic_filters": policy.get("topic_filters") or policy.get("market_filters"),
    }
    return trigger if trigger["trigger_id"] else {}


def _wake_event_and_trigger(
    envelope: dict[str, Any], *, wake_role: str, user_id: str, agent_id: str
) -> tuple[Any, dict[str, Any]]:
    """Build the loop's ``(OrchestratorEvent, trigger)`` from a wire envelope.

    One builder for ``/wake`` and ``/wake/interrupt``: the loop's splice reads
    exactly these two objects, and an interrupt that handed it the raw wire
    envelope instead was silently dropped.
    """
    from orchestrator.runtime.events import OrchestratorEvent

    event_id = str(envelope.get("event_id") or "")
    payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else {}
    event = OrchestratorEvent(
        kind=str(envelope.get("kind") or "trigger"),
        user_id=user_id,
        agent_id=agent_id,
        payload=payload,
        source=str(envelope.get("source") or "sandbox_wake"),
        event_id=_book_run_event_id(event_id) if wake_role == "book" else event_id,
    )
    return event, _trigger_from_envelope(envelope, payload)


def _attach_resource_usage(payload_dict: dict[str, Any], usage: dict[str, Any]) -> None:
    """Stamp one wake's process usage onto its run row and stage trace."""
    run_row = payload_dict.get("run") if isinstance(payload_dict, dict) else None
    if not isinstance(run_row, dict):
        return
    run_row["resource_usage"] = usage
    snapshot = run_row.get("context_snapshot")
    stages = snapshot.get("stage_trace") if isinstance(snapshot, dict) else None
    if isinstance(stages, list):
        stage_rows = [row for row in stages if isinstance(row, dict)]
        if len(stage_rows) == len(stages):
            snapshot["stage_trace"] = proportional_stage_usage(stage_rows, usage)


async def _run_wake(envelope: dict[str, Any], *, wake_role: str = "research") -> None:
    from core.config import Settings
    from orchestrator.runtime.pipeline import run_agent_goal_split
    from graph.zep_client import build_client

    global _active_wakes, _precommit_inflight, _commit_inflight, _last_watchdog_wall

    timer = Timer()
    agent_id = str(envelope.get("agent_id") or AGENT_ID)
    user_id = str(envelope.get("user_id") or USER_ID)
    event_id = str(envelope.get("event_id") or "")
    # Minted at /wake accept time (see the /wake handler) and carried on the
    # envelope; travels back out on every completion report below so the
    # dispatcher can release this agent's book-fleet slot and clear its
    # interrupt cache. Never used for research.
    book_wake_id = str(envelope.get("wake_id") or "") if wake_role == "book" else ""
    attempt_id = str(envelope.get("attempt_id") or "")
    pending_splice = envelope.pop("_pending_splice", None)
    # Set once a run payload is on its way, so the failure paths below never
    # write a second, terminal row for a wake that already produced one.
    result_scheduled = False
    kind = str(envelope.get("kind") or "trigger")
    source = str(envelope.get("source") or "sandbox_wake")
    payload = (
        envelope.get("payload")
        if isinstance(envelope.get("payload"), dict)
        else {}
    )
    trace_policy = payload.get("trigger_policy")
    if not isinstance(trace_policy, dict):
        trace_policy = envelope.get("trigger_policy") if isinstance(envelope, dict) else {}
    if not isinstance(trace_policy, dict):
        trace_policy = {}
    trace_trigger_id = str(
        payload.get("local_trigger_id") or trace_policy.get("trigger_id") or ""
    )

    attrs = {
        **agent_trace_attrs(
            agent_id=agent_id,
            user_id=user_id,
            event_id=event_id,
            sandbox_name=os.getenv("BL_NAME") or "",
            kind=kind,
            source=source,
        ),
        "conduence.event.payload": truncate(
            {
                "headline": payload.get("headline"),
                "summary": payload.get("summary"),
                "trigger_id": payload.get("trigger_id"),
                "local_trigger_id": payload.get("local_trigger_id"),
            },
            limit=2000,
        ),
        "conduence.wake_role": wake_role,
        "conduence.queue_depth": 0,
        "conduence.active_wakes": _active_wakes,
        "conduence.precommit_inflight": _precommit_inflight,
        "conduence.commit_inflight": _commit_inflight,
    }
    incr("events_received")
    current_task = asyncio.current_task()
    usage_token = ""
    async with _stats_lock:
        _active_wakes += 1
        _precommit_inflight += 1
        # ``attrs`` is assembled before this lock so it can include the
        # envelope.  Update the live counters before logging the start: a
        # previous implementation reported the number of wakes *before* the
        # newly-started wake, which made a fourth concurrent wake look like
        # ``active_wakes: 3`` in operational logs.
        attrs["conduence.active_wakes_before_start"] = attrs["conduence.active_wakes"]
        attrs["conduence.precommit_inflight_before_start"] = attrs[
            "conduence.precommit_inflight"
        ]
        attrs["conduence.active_wakes"] = _active_wakes
        attrs["conduence.precommit_inflight"] = _precommit_inflight
        if current_task is not None:
            started_at = time.time()
            if not _active_wake_started_at and _last_watchdog_wall > 0:
                # Idle -> busy: the watchdog's last tick may predate a standby
                # that froze its sleep, and this wake did not live through
                # that gap. A fresh baseline keeps the gap check about time
                # spent with a wake in flight. Only once the watchdog has
                # ticked: with it off, a baseline nothing advances would read
                # as a growing gap on /health.
                _last_watchdog_wall = started_at
            _active_wake_started_at[current_task] = started_at
    usage_token = await _PROCESS_USAGE.begin()
    wake_started_at_ms = int(time.time() * 1000)
    clock_attrs = _stamp_newsliquid_wake_start(
        payload,
        source=source,
        wake_role=wake_role,
        wake_started_at_ms=wake_started_at_ms,
    )
    clock_attrs.update(
        _stamp_hop_clocks(
            payload,
            wake_started_at_ms=wake_started_at_ms,
            worker_dequeued_at_ms=envelope.get("worker_dequeued_at_ms"),
        )
    )
    attrs.update(clock_attrs)
    async with ls_trace_root(
        # Keep the operation prefix stable while making the owning agent
        # visible directly in LangSmith's trace table.
        name=f"orchestrator.wake:{agent_id or 'unbound'}",
        metadata={
            # LangSmith's Threads view recognises thread_id (also propagated
            # by its SDK to child LLM/tool spans). One agent therefore has one
            # durable thread containing all of its wake traces.
            "thread_id": agent_id,
            "agent_id": agent_id,
            "user_id": user_id,
            "wake_id": event_id,
            "event_id": event_id,
            "trigger_id": trace_trigger_id,
            "kind": kind,
            "source": source,
            "wake_role": wake_role,
            **clock_attrs,
        },
        inputs={
            "wake": {
                "wake_id": event_id,
                "agent_id": agent_id,
                "user_id": user_id,
                "trigger_id": trace_trigger_id,
                "kind": kind,
                "source": source,
                "wake_role": wake_role,
            },
            "event": {
                "headline": payload.get("headline"),
                "summary": payload.get("summary"),
            },
        },
        tags=[
            "orchestrator-wake",
            f"agent:{agent_id}",
            f"kind:{kind}",
            f"source:{source}",
            f"wake-role:{wake_role}",
        ],
    ) as ls_wake_run, traced_span_async("orchestrator.wake.process", attrs):
        logger.info("wake start %s", attrs)
        try:
            await _ensure_runtime_bootstrap(envelope)
            snap = _config_for(agent_id)
            if not snap:
                raise RuntimeError(
                    "sandbox config snapshot missing; the wake envelope carried none"
                )
            config = _config_from_snap(snap, user_id=user_id, agent_id=agent_id)
            provider = config.llm_provider or "openai"
            model = config.model or "gpt-5-mini"
            settings = Settings(
                zep_api_key=os.getenv("ZEP_API_KEY") or "",
                llm_provider=provider,
                model=model,
                azure_api_key=os.getenv("AZURE_AI_FOUNDRY_API_KEY") or "",
                azure_endpoint=os.getenv("AZURE_AI_FOUNDRY_ENDPOINT") or "",
            )
            zep = build_client(settings) if settings.zep_api_key else None

            event, trigger = _wake_event_and_trigger(
                envelope, wake_role=wake_role, user_id=user_id, agent_id=agent_id
            )
            capability_token = _ensure_capability_token(envelope, config)

            set_span_attrs(
                {
                    "conduence.trigger_id": str(trigger.get("trigger_id") or ""),
                    "trigger_id": str(trigger.get("trigger_id") or ""),
                    "gen_ai.provider.name": provider,
                    "gen_ai.request.model": model,
                    "llm_provider": provider,
                    "model": model,
                }
            )

            # Per-wake snapshot under lock so concurrent wakes don't share
            # mid-flight mutations during research.
            open_positions = _snapshot_open_positions(agent_id)
            commit_lock = _commit_lock_for(agent_id)

            entered_commit = False

            run_acked = False

            def _refresh_positions() -> list[dict[str, Any]]:
                # Invoked at the start of the serialized commit section.
                nonlocal entered_commit
                global _commit_inflight, _precommit_inflight
                if not entered_commit:
                    entered_commit = True
                    # Sync section — no await; schedule lock update via call_soon
                    # is unnecessary: under asyncio this runs on the event loop
                    # thread. Still use the lock helpers for consistency.
                    _commit_inflight += 1
                    _precommit_inflight = max(0, _precommit_inflight - 1)
                return _snapshot_open_positions(agent_id)

            async def _flush_paper_intent(body: dict[str, Any]) -> bool:
                booked = await _post_paper_intent(body)
                if booked is None:
                    return False
                _apply_booked(booked, agent_id=agent_id)
                return True

            committed_usage: dict[str, Any] | None = None

            async def _apply_committed(payload_dict: dict[str, Any]) -> None:
                # Called with the run payload while commit_lock is held. A paper
                # intent waits for the CP to book it before the local book moves
                # — otherwise the sandbox can disagree with agent_markets.
                nonlocal run_acked, committed_usage
                committed_usage = await _PROCESS_USAGE.snapshot(usage_token)
                _attach_resource_usage(payload_dict, committed_usage)
                _stamp_run_identity(payload_dict, attempt_id=attempt_id)
                run_acked = await _ack_and_apply_committed(
                    payload_dict, agent_id=agent_id
                )

            # The loop runs outside the commit lock; the commit tail (position
            # snapshot, vetoes, payload, patches) runs while it is held.
            # WAKE_TIMEOUT_S=0 (default) → let the wake complete; per-tool and
            # per-LLM budgets still apply.
            wake_coro = run_agent_goal_split(
                zep=zep,
                settings=settings,
                config=config,
                goal=event.goal_text(config),
                monitor_results=True,
                event=event,
                trigger=trigger,
                open_positions=open_positions,
                bankroll=_snapshot_bankroll(agent_id),
                commit_lock=commit_lock,
                refresh_open_positions=_refresh_positions,
                refresh_bankroll=lambda: _snapshot_bankroll(agent_id),
                on_committed=_apply_committed,
                snapshot_open_positions=lambda: _snapshot_open_positions(agent_id),
                early_flush=_flush_paper_intent,
                capability_token=capability_token,
                wake_role=wake_role,
                pending_splice=pending_splice,
            )
            # The dispatcher observes this wake's slot via its occupancy poll
            # as the backstop; the wake-complete POST in the teardown `finally`
            # is the fast release path. Run to the deadline; what a deadline
            # cancels still reports completion on the way out.
            try:
                timeout_s = _wake_timeout_s()
                if timeout_s > 0:
                    result = await asyncio.wait_for(wake_coro, timeout=timeout_s)
                else:
                    result = await wake_coro
            except asyncio.TimeoutError:
                incr("wake_failed")
                incr("wake_timeout")
                # The deadline cancelled the loop before it produced a run;
                # record that it ended, rather than nothing at all.
                result_scheduled = True
                _persist_run_background(
                    _terminal_run_payload(
                        {
                            **_journal_meta(envelope, wake_role=wake_role),
                            "accepted_at": wake_started_at_ms / 1000.0,
                        },
                        error_class="timed_out",
                        error="wake exceeded deadline",
                    ),
                    journal_key=event_id,
                )
                set_span_attrs(
                    {
                        "conduence.wake.success": False,
                        "conduence.wake.duration_ms": round(timer.ms(), 3),
                        "conduence.wake.error": "wake exceeded deadline",
                    }
                )
                set_ls_outputs(
                    ls_wake_run,
                    {
                        "wake": {
                            "wake_id": event_id,
                            "agent_id": agent_id,
                            "status": "failed",
                            "error": "wake exceeded deadline",
                        }
                    },
                )
                return
            finally:
                if entered_commit:
                    async with _stats_lock:
                        _commit_inflight = max(0, _commit_inflight - 1)

            state = "completed" if result.success else "failed"
            if result.success:
                incr("wake_completed")
            else:
                incr("wake_failed")
            set_span_attrs(
                {
                    "conduence.wake.success": result.success,
                    "conduence.wake.duration_ms": round(timer.ms(), 3),
                    "conduence.wake.error": result.error or "",
                    "conduence.tool_trail_len": len(result.tool_trail),
                    "conduence.final_action": result.final_action,
                    "conduence.run_id": result.run_id or "",
                    "conduence.reasoning_divergence": result.reasoning_divergence,
                    "run_id": result.run_id or "",
                    "final_action": result.final_action,
                    "status": "completed" if result.success else "failed",
                    "reasoning_divergence": result.reasoning_divergence,
                    "conduence.active_wakes": _active_wakes,
                    "conduence.precommit_inflight": _precommit_inflight,
                    "conduence.commit_inflight": _commit_inflight,
                    "conduence.max_concurrent_wakes": _max_concurrent_wakes(),
                    "conduence.commit_lock_held": commit_lock.locked(),
                }
            )
            if not run_acked and isinstance(result.run_payload, dict):
                # on_committed is handed its own ``payload.to_dict()``, so the
                # usage stamped there never reached this dict -- every stored
                # run had ``resource_usage = {}``. Stamp the dict we persist.
                _attach_resource_usage(
                    result.run_payload,
                    committed_usage or await _PROCESS_USAGE.snapshot(usage_token),
                )
                _stamp_run_identity(result.run_payload, attempt_id=attempt_id)
            result_scheduled = True
            if run_acked:
                _journal_drop(event_id)
            _persist_run_background(
                None
                if run_acked
                else _stamp_langsmith_trace_id(result.run_payload, ls_wake_run),
                journal_key=event_id,
            )
            set_ls_outputs(
                ls_wake_run,
                {
                    "wake": {
                        "wake_id": event_id,
                        "agent_id": agent_id,
                        "trigger_id": str(trigger.get("trigger_id") or ""),
                        "status": state,
                        "success": result.success,
                        "run_id": result.run_id or "",
                        "final_action": result.final_action or "",
                        "delivery_enqueued": True,
                        "error": result.error or "",
                    }
                },
            )
        except Exception as exc:
            incr("wake_failed")
            record_exception(exc)
            if not result_scheduled:
                _persist_run_background(
                    _terminal_run_payload(
                        {
                            **_journal_meta(envelope, wake_role=wake_role),
                            "accepted_at": wake_started_at_ms / 1000.0,
                        },
                        error_class=type(exc).__name__,
                        error=str(exc)[:500],
                    ),
                    journal_key=event_id,
                )
            set_span_attrs(
                {
                    "conduence.wake.success": False,
                    "conduence.wake.duration_ms": round(timer.ms(), 3),
                }
            )
            set_ls_outputs(
                ls_wake_run,
                {
                    "wake": {
                        "wake_id": event_id,
                        "agent_id": agent_id,
                        "status": "failed",
                        "error": str(exc),
                    }
                },
            )
            raise
        finally:
            _notify_wake_complete(
                # Exactly the id the dispatcher claimed the slot under: the
                # envelope's, for both roles. Anything else (the old
                # ``<event>:book:book``) matches no slot, so the completion is
                # dropped as a duplicate and the slot waits for the poll.
                event_id=event_id,
                agent_id=agent_id,
                wake_id=book_wake_id,
                sandbox_name=os.getenv("BL_NAME") or "",
            )
            final_usage = await _PROCESS_USAGE.end(usage_token) if usage_token else {}
            set_span_attrs(
                {
                    "conduence.cpu.measurement_scope": final_usage.get("measurement_scope", ""),
                    "conduence.cpu.user_ms": final_usage.get("cpu_user_ms"),
                    "conduence.cpu.system_ms": final_usage.get("cpu_system_ms"),
                    "conduence.cpu.total_ms": final_usage.get("cpu_total_ms"),
                    "conduence.cpu.allocation_method": final_usage.get("allocation_method", ""),
                }
            )
            async with _stats_lock:
                _active_wakes = max(0, _active_wakes - 1)
                _precommit_inflight = max(0, _precommit_inflight - 1)
                if current_task is not None:
                    _active_wake_started_at.pop(current_task, None)


@app.get("/internal/running-wakes")
async def internal_running_wakes(
    authorization: str | None = Header(default=None),
    x_conduence_auth: str | None = Header(default=None),
) -> JSONResponse:
    """Which wakes this sandbox is running right now — dispatcher occupancy poll.

    Wake identity only, never capacity accounting: the dispatcher already
    claimed the slots; the wake-complete POST is the fast release path and
    this endpoint lets the poll observe what actually survived here, so a
    finished or dead wake frees its slot even when its completion POST never
    arrived.
    """
    _authorize(authorization, x_conduence_auth)
    rows = list(_in_flight_wakes.values())
    return JSONResponse(
        {
            "ok": True,
            "running": rows,
            "running_total": len(rows),
            # Finished wakes whose results are still being delivered.
            "delivering": len(_outstanding_deliveries),
            # Which process is answering. A wake accepted under another
            # generation died with that process; the dispatcher reports it.
            "worker_generation": _WORKER_GENERATION,
        }
    )


@app.get("/health")
async def health() -> dict[str, Any]:
    commit_lock = _commit_lock_for(AGENT_ID)
    with _positions_lock:
        open_count = sum(len(rt.open_positions) for rt in _runtimes.values())
        position_version = max(
            (rt.position_version for rt in _runtimes.values()), default=0
        )
    stall_age = _stalled_wake_age_s()
    watchdog_gap, frozen_wakes = _watchdog_gap(time.time())
    stalled_by_gap = watchdog_gap > _stall_grace_s() and frozen_wakes > 0
    return {
        "ok": True,
        "agent_id": AGENT_ID,
        "user_id": USER_ID,
        "runtime_generation": _runtime_generation(),
        "shared": True,
        "configured_agents": len(_runtimes),
        "running": dict(_running_by_agent),
        "running_total": _active_wakes,
        # Compatibility keys remain zero until dashboards stop reading them.
        # The event dispatcher is the only wake-queue owner.
        "queue_depth": 0,
        "max_queue_depth": 0,
        "research_queue_depth": 0,
        "book_queue_depth": 0,
        "queued_by_agent": {},
        "research_queued_by_agent": {},
        "book_queued_by_agent": {},
        "book_running_by_agent": dict(_book_running_by_agent),
        "research_slots": 0,
        "book_slots": 0,
        "pool_fleet": (os.getenv("POOL_FLEET") or "research").strip().lower()
        if _pool_runtime()
        else "",
        # A pool smaller than the slot count silently queues model calls where
        # no queue-depth metric can see them — see _executor_max_workers.
        "executor_threads": _executor_max_workers(),
        "executor_installed": _default_executor is not None,
        # vCPUs this VM actually has (2 on a 4 GB Blaxel sandbox); capacity
        # analysis divides per-wake CPU by this.
        "cpu_count": os.cpu_count(),
        "book_wake_min_interval_s": 0.0,
        "max_book_queue_depth": 0,
        "open_positions": open_count,
        "position_version": position_version,
        # Which agents this VM can actually serve a wake for.
        "configured_agent_ids": sorted(
            aid for aid, rt in _runtimes.items() if rt.config_snapshot
        ),
        "trace_stats": get_trace_stats(),
        "active_wakes": _active_wakes,
        "precommit_inflight": _precommit_inflight,
        "commit_inflight": _commit_inflight,
        "max_concurrent_wakes": _max_concurrent_wakes(),
        "research_worker_tasks": 0,
        "book_worker_tasks": 0,
        "worker_tasks": 0,
        "commit_lock_held": commit_lock.locked(),
        # oldest_active_wake_age_s materially older than wake_timeout_s means a
        # wake outlived the deadline that should have already cancelled it — the
        # event loop itself wasn't being scheduled for that whole stretch (e.g.
        # the sandbox VM was suspended mid-wake). "stalled" mirrors exactly what
        # the watchdog acts on -- the age backstop or the wall-clock gap -- so
        # external monitoring sees the same signal.
        "oldest_active_wake_age_s": round(stall_age, 1),
        "wake_timeout_s": _wake_timeout_s(),
        "stall_max_wake_age_s": _stall_max_wake_age_s(),
        "stalled": stall_age > _stall_max_wake_age_s() or stalled_by_gap,
        # The gap signal on its own: wall time since the watchdog's last tick,
        # and how many in-flight wakes were already running at that tick (only
        # those can have been frozen by it).
        "watchdog_gap_s": round(watchdog_gap, 1),
        "watchdog_frozen_wakes": frozen_wakes,
        "stall_grace_s": _stall_grace_s(),
        "stalled_by_gap": stalled_by_gap,
        # Standby-mitigation observability — see docs/ORCHESTRATOR.md.
        "self_heartbeat_enabled": _self_heartbeat_enabled(),
        "self_heartbeat_busy": _is_busy(),
        "sandbox_public_url_known": bool(_self_url()),
    }


@app.post("/runtime-env")
async def apply_runtime_env(
    request: Request,
    authorization: str | None = Header(default=None),
    x_conduence_auth: str | None = Header(default=None),
) -> JSONResponse:
    """Apply runtime URLs pushed after provisioning or reconciliation.

    The dispatcher endpoint is a completion-path dependency, unlike the
    worker's own public URL used for standby heartbeats. Accepting it here lets
    an existing pool worker recover from the dispatcher's first-deploy bootstrap
    cycle without waiting for the occupancy poll or a VM replacement.
    """
    _authorize(authorization, x_conduence_auth)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid body")
    _apply_runtime_env(body)
    return JSONResponse(
        {
            "ok": True,
            "sandbox_public_url": _runtime_public_url,
            "event_dispatcher_url": _runtime_dispatcher_url,
        }
    )


@app.post("/drain-queued")
async def drain_queued(
    request: Request,
    authorization: str | None = Header(default=None),
    x_conduence_auth: str | None = Header(default=None),
) -> JSONResponse:
    """Compatibility endpoint after dispatcher-owned queue cutover.

    There is no sandbox-local queue to drain.  Running wakes are deliberately
    untouched; their dispatcher occupancy releases on ``wake-complete``.
    """
    _authorize(authorization, x_conduence_auth)
    return JSONResponse(
        {
            "ok": True,
            "dropped": 0,
            "running": dict(_running_by_agent),
            "running_total": _active_wakes,
        }
    )

@app.post("/wake")
async def wake(
    request: Request,
    authorization: str | None = Header(default=None),
    x_conduence_auth: str | None = Header(default=None),
) -> JSONResponse:
    _authorize(authorization, x_conduence_auth)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid body")

    event_id = str(body.get("event_id") or "").strip()
    agent_id = str(body.get("agent_id") or AGENT_ID).strip()
    kind = str(body.get("kind") or "")
    source = str(body.get("source") or "")
    env_gen = _runtime_generation()
    body_gen = body.get("runtime_generation")
    if env_gen and body_gen is not None and str(body_gen).strip() and str(body_gen) != str(env_gen):
        raise HTTPException(status_code=409, detail="stale generation")
    body_user = str(body.get("user_id") or "").strip()
    if _pool_runtime():
        # A pool VM has no single owner, so "must equal mine" is not a question
        # it can ask. What it must insist on instead is that the envelope names
        # WHOSE wake this is: an unattributed wake on a shared VM resolves its
        # config against a blank agent_id, and blank is another tenant's.
        if not body_user:
            raise HTTPException(status_code=403, detail="user_id required")
        if not agent_id:
            raise HTTPException(status_code=400, detail="agent_id required")
    elif USER_ID and body_user and body_user != USER_ID:
        raise HTTPException(status_code=403, detail="user mismatch")

    wake_count = incr("wake_received")
    async with traced_span_async(
        "orchestrator.wake.receive",
        {
            **agent_trace_attrs(
                agent_id=agent_id or AGENT_ID,
                user_id=str(body.get("user_id") or USER_ID),
                event_id=event_id,
                sandbox_name=os.getenv("BL_NAME") or "",
                kind=kind,
                source=source,
                ),
                "conduence.wake_count": wake_count,
                "conduence.queue_depth": 0,
        },
    ):
        pair = (agent_id, event_id)
        if event_id and (
            pair in _seen_pairs
            or (not agent_id and event_id in _seen_events)
        ):
            incr("wake_duplicate")
            set_span_attrs({"conduence.wake.duplicate": True})
            return JSONResponse(
                {"accepted": True, "duplicate": True, "event_id": event_id},
                status_code=202,
            )

        if len(_in_flight_wakes) >= _max_concurrent_wakes():
            # The node's own cap. The dispatcher's slot table should never
            # send this, but a table rebuilt after a restart can lag the wakes
            # actually running here; refusing is what keeps the cap a cap.
            incr("wake_node_full")
            return JSONResponse(
                {"accepted": False, "node_full": True, "error": "node full"},
                status_code=200,
            )

        await _ensure_worker()
        wake_role = str(body.get("wake_role") or "research").strip().lower()
        if wake_role not in {"research", "book"}:
            raise HTTPException(status_code=400, detail="invalid wake_role")
        book_wake_id = ""
        if wake_role == "book":
            from orchestrator.loop.splice import PendingSplice
            from contracts.runtime.run import new_id

            book_wake_id = new_id("wake")
            rt = _runtime_for(agent_id, body_user)
            rt.book_wake_id = book_wake_id
            rt.book_wake_splice = PendingSplice()
            body["wake_id"] = book_wake_id
            body["_pending_splice"] = rt.book_wake_splice
        if event_id:
            _journal_accept(body, wake_role=wake_role)
            # Registered here, not inside the task, so the node cap above
            # counts a wake from the moment it is accepted.
            _in_flight_wakes[event_id] = {
                "event_id": event_id,
                "agent_id": agent_id,
                "user_id": body_user,
                "queue_role": wake_role,
                "wake_id": book_wake_id,
            }
        asyncio.create_task(_run_accepted_wake(dict(body), role=wake_role))

        if event_id:
            _seen_events.append(event_id)
            if agent_id:
                _seen_pairs.append((agent_id, event_id))
        qdepth = 0
        set_span_attrs(
            {
                "conduence.wake.duplicate": False,
                "conduence.wake.accepted": True,
                "conduence.queue_depth": qdepth,
            }
        )
        response_body: dict[str, Any] = {
            "accepted": True,
            "event_id": event_id,
            "agent_id": agent_id or AGENT_ID,
            "wake_count": wake_count,
            "queue_depth": qdepth,
            # The process that owns this wake now; see /internal/running-wakes.
            "worker_generation": _WORKER_GENERATION,
        }
        if book_wake_id:
            response_body["wake_id"] = book_wake_id
        return JSONResponse(response_body, status_code=202)


@app.post("/wake/interrupt")
async def wake_interrupt(
    request: Request,
    authorization: str | None = Header(default=None),
    x_conduence_auth: str | None = Header(default=None),
) -> JSONResponse:
    """Splice a newer event into this agent's already-running book wake.

    Called only by the event dispatcher, and only when it believes a book
    wake is running here for this agent. Presence of an active
    ``book_wake_id`` on the agent's runtime is the whole check — one agent
    never has more than one book wake in flight, so there is nothing to
    disambiguate by matching an exact id. ``{"interrupted": false}`` is not
    an error: it just means there was nothing to interrupt (already
    finished, or never started here), and the caller falls back to an
    ordinary dispatch.
    """
    _authorize(authorization, x_conduence_auth)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid body")
    agent_id = str(body.get("agent_id") or "").strip()
    envelope = body.get("envelope")
    if not agent_id or not isinstance(envelope, dict):
        raise HTTPException(status_code=400, detail="agent_id and envelope required")

    # Plain dict.get, not _runtime_for: interrupting must never conjure a
    # runtime for an agent this sandbox doesn't actually know about.
    rt = _runtimes.get(agent_id)
    if rt is None or not rt.book_wake_id or rt.book_wake_splice is None:
        incr("book_wake_interrupt_missed")
        return JSONResponse({"interrupted": False}, status_code=200)

    # The loop's splice adopts ``event`` and ``trigger``; the wire envelope
    # carries neither, so translate it here with the same builder /wake uses.
    # The envelope's book ``state`` is deliberately not applied mid-wake: it
    # predates this wake's own settlements, and the next book wake carries it.
    event, trigger = _wake_event_and_trigger(
        envelope,
        wake_role="book",
        user_id=str(envelope.get("user_id") or rt.user_id or USER_ID or ""),
        agent_id=agent_id,
    )
    rt.book_wake_splice.set(
        {"event_id": str(envelope.get("event_id") or ""), "event": event, "trigger": trigger}
    )
    incr("book_wake_interrupted")
    return JSONResponse({"interrupted": True}, status_code=200)


def main() -> None:
    import uvicorn

    host = os.getenv("HOST") or "0.0.0.0"
    # Prefer WAKE_PORT: Blaxel often injects PORT=80 for the sandbox API.
    port = int(os.getenv("WAKE_PORT") or "3000")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
