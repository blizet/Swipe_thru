"""The dispatcher's only outbound calls to the control plane.

Everything else this service does is inbound (the control plane pushes state
here), sideways (Blaxel sandboxes), or straight to Postgres (the hydrate
reads). These are the exceptions, and each exists because the dispatcher
learns something nobody else can:

* that an agent is routed, was asked to run, and has no config to run with
  (``report_unservable``);
* that a wake's worker process died under it, so the worker will never
  write its run (``report_interrupted_run``).

Both are REPORTS, not commands. The control plane re-derives the unservable
claim from its own tables, and keeps the first run per (trigger_id,
event_id), so an interrupted run never replaces one the worker wrote. Off the
wake path by construction -- the callers are ``repair.ConfigRepair`` and the
occupancy poll, each in a background task.
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT_S = 10.0


def control_plane_url() -> str:
    return (os.getenv("CONTROL_PLANE_URL") or "").strip().rstrip("/")


def _auth_headers() -> dict[str, str]:
    token = (
        os.getenv("CONDUENCE_WAKE_AUTH_TOKEN") or os.getenv("BL_API_KEY") or ""
    ).strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


async def report_unservable(
    agent_id: str,
    reason: str = "config_snapshot_missing",
    *,
    detail: str = "",
    timeout_s: float | None = None,
) -> bool:
    """Tell the control plane this agent cannot be served. True when it landed.

    ``user_id`` is deliberately absent: the dispatcher's route map is
    ``provider_strategy_id -> {agent_id}`` and the config it would have read
    the user from is the thing that is missing. The control plane resolves it
    from its own route rows, which is also where it has to write.

    Never raises. A failed report leaves the agent dropped from memory, which
    is the safe half, and the next tick re-adds it if its config returns.
    """
    aid = str(agent_id or "").strip()
    if not aid:
        return False
    base = control_plane_url()
    if not base:
        logger.warning(
            "CONTROL_PLANE_URL unset — agent=%s is unservable and nobody will "
            "be told",
            aid,
        )
        return False
    try:
        async with httpx.AsyncClient(timeout=timeout_s or _TIMEOUT_S) as client:
            res = await client.post(
                f"{base}/api/internal/agents/{aid}/unservable",
                headers=_auth_headers(),
                json={
                    "reason": reason,
                    "detail": detail,
                    "source": "event-dispatcher",
                },
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("unservable report errored agent=%s: %s", aid, exc)
        return False
    if res.status_code >= 400:
        logger.warning(
            "unservable report refused agent=%s: %s %s",
            aid,
            res.status_code,
            res.text[:200],
        )
        return False
    logger.info("unservable report accepted agent=%s: %s", aid, res.text[:200])
    return True


#: What a lost wake's run row says. ``error_class`` matches the worker's own
#: journal replay of an orphaned accept, so both read as one kind of failure.
INTERRUPTED_ERROR = "wake interrupted: worker exited before completion"
INTERRUPTED_ERROR_CLASS = "interrupted"


def _iso(epoch_s: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(epoch_s)))


def interrupted_run_payload(record: dict[str, Any], *, completed_at_s: float) -> dict[str, Any]:
    """The run-persist body for a wake whose process died: a failed run.

    The same minimal shape the worker sends for a wake that ended without a
    result (``worker._terminal_run_payload``), so the control plane's route
    takes it unchanged. ``record`` is what the dispatcher kept at accept
    (``dispatch.EventDispatcher._remember_accepted``); ``worker_generation``
    names the process that died.
    """
    accepted_at = record.get("accepted_at_s")
    started = (
        _iso(accepted_at) if isinstance(accepted_at, (int, float)) else _iso(completed_at_s)
    )
    return {
        "run": {
            "run_id": f"run-{uuid.uuid4().hex[:12]}",
            "user_id": str(record.get("user_id") or ""),
            "agent_id": str(record.get("agent_id") or ""),
            "trigger_id": str(record.get("trigger_id") or ""),
            "event_id": str(record.get("event_id") or ""),
            "utc_now": started,
            "kind": str(record.get("kind") or "trigger"),
            "source": str(record.get("source") or ""),
            "status": "failed",
            "error": INTERRUPTED_ERROR,
            "error_class": INTERRUPTED_ERROR_CLASS,
            "attempt_id": str(record.get("attempt_id") or ""),
            "worker_generation": str(record.get("worker_generation") or ""),
            "created_at": started,
            "completed_at": _iso(completed_at_s),
        }
    }


async def report_interrupted_run(
    record: dict[str, Any], *, timeout_s: float | None = None
) -> bool:
    """Write a failed run for a lost wake through the worker's own persist
    route. True when the control plane acknowledged it.

    ``/api/internal/orchestrator-runs/{event_id}`` is idempotent on
    (trigger_id, event_id): when the worker's run is already there this is
    acknowledged and changes nothing.

    Never raises. A failed report leaves the wake without a run row, which is
    where it was before.
    """
    try:
        payload = interrupted_run_payload(record, completed_at_s=time.time())
    except Exception as exc:  # noqa: BLE001
        logger.warning("interrupted run not built: %s", exc)
        return False
    run = payload["run"]
    event_id = run["event_id"]
    if not (event_id and run["agent_id"] and run["user_id"] and run["trigger_id"]):
        return False
    base = control_plane_url()
    if not base:
        logger.warning(
            "CONTROL_PLANE_URL unset — lost wake event=%s has no run row", event_id
        )
        return False
    try:
        async with httpx.AsyncClient(timeout=timeout_s or _TIMEOUT_S) as client:
            res = await client.post(
                f"{base}/api/internal/orchestrator-runs/{event_id}",
                headers=_auth_headers(),
                json=payload,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("interrupted run report errored event=%s: %s", event_id, exc)
        return False
    if res.status_code >= 400:
        logger.warning(
            "interrupted run report refused event=%s: %s %s",
            event_id,
            res.status_code,
            res.text[:200],
        )
        return False
    logger.info("interrupted run reported event=%s", event_id)
    return True


__all__ = [
    "INTERRUPTED_ERROR",
    "INTERRUPTED_ERROR_CLASS",
    "control_plane_url",
    "interrupted_run_payload",
    "report_interrupted_run",
    "report_unservable",
]
