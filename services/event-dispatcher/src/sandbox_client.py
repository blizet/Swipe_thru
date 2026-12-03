"""HTTP-only sandbox client for the fleet roster, wake, interrupt and probes.

No billing, lifecycle, stores, trading, or auth modules. Failures return the
same accepted/interrupted/dead_sandbox shapes the dispatcher already handles:
admission is released in ``finally``, requeue stays bounded, and interrupt
stays ungated.

``list_pool_nodes`` makes Blaxel the single source of truth for which standby
sandboxes exist. It replaced a read of the control plane's ``sandbox_pool``
table, which described the fleet an operator had provisioned rather than the
fleet that is running -- a live sandbox with no row was uncapacity, and a row
whose VM was gone was phantom capacity until a probe killed it.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

WAKE_PORT = 3000
_DEAD_STATUSES = frozenset({
    "terminated",
    "failed",
    "deleted",
    "destroyed",
    "deleting",
    "not_found",
})

RESEARCH_FLEET = "research"
BOOK_FLEET = "book"

#: Page size for the roster listing. The fleet is ten nodes; this is sized so
#: one page is the normal case and paging is the exception, not the path.
_LIST_PAGE = 100
_LIST_TIMEOUT_S = 20.0


@dataclass(frozen=True)
class PoolNode:
    """One standby sandbox as Blaxel reports it."""

    sandbox_name: str
    fleet: str
    ready: bool


def pool_name_prefix() -> str:
    """Must match ``sandbox_pool.pool_sandbox_name_for`` in the ops provisioner.

    Duplicated rather than imported: the dispatcher image deliberately does
    not COPY ``app/fleet``, and the naming rule is one string. If the
    provisioner's prefix changes, this changes with it or the dispatcher sees
    an empty fleet.
    """
    return (os.getenv("SANDBOX_POOL_NAME_PREFIX") or "orch-pool").strip()


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def desired_pool_names() -> dict[str, str]:
    """``sandbox_name -> fleet`` for exactly the fleet env asks for.

    Mirrors ``sandbox_pool.desired_names`` in the ops provisioner, from the
    same three env vars, with the same index math: research takes
    ``1..SANDBOX_POOL_SIZE`` and book continues from there. Duplicated rather
    than imported because this image does not COPY ``app/fleet``; the two
    must move together.

    Bounding the roster by this set is what replaced the ``sandbox_pool``
    table's ``draining`` column. A sandbox above the configured size is not
    in the desired set, so it is never installed, never placed on, and
    finishes the wakes it already holds -- a drain, expressed in env rather
    than persisted in a row.
    """
    prefix = pool_name_prefix()
    research = max(0, _env_int("SANDBOX_POOL_SIZE", 8))
    book = max(0, _env_int("SANDBOX_BOOK_POOL_SIZE", 2))
    names: dict[str, str] = {}
    for index in range(1, research + 1):
        names[f"{prefix}-r-{index:03d}"] = RESEARCH_FLEET
    for index in range(research + 1, research + book + 1):
        names[f"{prefix}-b-{index:03d}"] = BOOK_FLEET
    return names


def _timeout_s(timeout_s: float | None) -> float:
    if timeout_s is not None:
        return float(timeout_s)
    try:
        return float(os.getenv("BLAXEL_WAKE_TIMEOUT_S") or 45.0)
    except ValueError:
        return 45.0


def _blaxel_configured() -> bool:
    """True when the Blaxel SDK can reach the workspace.

    The ``BL_WORKSPACE`` + ``BL_API_KEY`` pair is the LOCAL answer only. The
    platform reserves the ``BL_`` namespace and strips it out of a hosted
    replica's environment, injecting workspace auth into the SDK by other
    means -- so requiring those two names inside a Blaxel-hosted deploy is a
    gate that can only ever answer False.

    It did, silently: every ``deliver_wake`` returned "blaxel not configured",
    every occupancy probe returned an empty list, and the fleet listing
    returned no nodes. ``BLAXEL_WAKE_ENABLED`` and ``CONDUENCE_ENV`` are set
    in blaxel.toml precisely to say "you are hosted, the SDK is authenticated"
    -- this mirrors ``fleet.manager._blaxel_configured``, which never lost
    them. Keep the two in step.
    """
    if (os.getenv("BLAXEL_WAKE_ENABLED") or "").strip().lower() in {"1", "true", "yes"}:
        return True
    if (os.getenv("CONDUENCE_ENV") or "").strip().lower() == "production":
        return True
    return bool(
        (os.getenv("BL_WORKSPACE") or "").strip()
        and (os.getenv("BL_API_KEY") or "").strip()
    )


def _auth_headers() -> dict[str, str]:
    token = (
        os.getenv("CONDUENCE_WAKE_AUTH_TOKEN")
        or os.getenv("BL_API_KEY")
        or ""
    ).strip()
    if not token:
        return {}
    # Blaxel's sandbox /port proxy strips Authorization (verified 2026-11-15);
    # the worker also reads the same Bearer from X-Conduence-Auth.
    return {"Authorization": f"Bearer {token}", "X-Conduence-Auth": f"Bearer {token}"}


def _status_is_dead(status: str) -> bool:
    return str(status or "").strip().lower() in _DEAD_STATUSES


def _error_is_dead(err: str) -> bool:
    text = str(err or "").lower()
    return any(
        token in text
        for token in ("not found", "404", "terminated", "destroyed", "deleted", "not deployed")
    )


async def _parse_json(res: Any) -> dict[str, Any]:
    if isinstance(res, dict):
        return res
    raw_json = getattr(res, "json", None)
    try:
        parsed = raw_json() if callable(raw_json) else raw_json
    except Exception:  # noqa: BLE001
        parsed = None
    return parsed if isinstance(parsed, dict) else {}


def runtime_env_for(sandbox_url: str) -> dict[str, Any]:
    """What a worker needs refreshed on every wake, from this process's env.

    The sandbox's public URL (its self-heartbeat target) and the dispatcher's
    (its completion target) used to live only in worker memory, pushed by an
    ops script, so a restarted worker lost both. Timeout settings ride along
    because sandbox env is otherwise fixed at creation. Only keys naming a
    timeout are forwarded -- never a credential.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if value
        and "TIMEOUT" in key
        and (key == "WAKE_TIMEOUT_S" or key.startswith(("LLM_", "MCP_TIMEOUT_")))
    }
    return {
        "sandbox_public_url": str(sandbox_url or "").strip(),
        "event_dispatcher_url": (
            os.getenv("EVENT_DISPATCHER_PUBLIC_URL") or os.getenv("EVENT_DISPATCHER_URL") or ""
        ).strip().rstrip("/"),
        "env": env,
    }


async def _sandbox_call(
    sandbox_name: str,
    path: str,
    *,
    method: str,
    timeout_s: float,
    json_body: dict[str, Any] | None = None,
    stamp_runtime_env: bool = False,
) -> tuple[int, dict[str, Any]]:
    from blaxel.core import SandboxInstance

    sandbox = await asyncio.wait_for(
        SandboxInstance.get(sandbox_name), timeout=timeout_s
    )
    status = str(getattr(sandbox, "status", "") or "")
    if _status_is_dead(status):
        raise RuntimeError(f"sandbox not deployed: {status}")
    if stamp_runtime_env and json_body is not None:
        # The instance lookup above already carries the URL: no extra call.
        url = getattr(getattr(sandbox, "metadata", None), "url", None) or ""
        json_body = {**json_body, "runtime_env": runtime_env_for(str(url))}
    headers = _auth_headers()
    if hasattr(sandbox, "fetch"):
        kwargs: dict[str, Any] = {
            "method": method,
            "headers": headers,
        }
        if json_body is not None:
            kwargs["json"] = json_body
        res = await asyncio.wait_for(
            sandbox.fetch(WAKE_PORT, path, **kwargs),
            timeout=timeout_s,
        )
        body = await _parse_json(res)
        status_raw = getattr(res, "status_code", None)
        if status_raw is None:
            status_raw = getattr(res, "status", 200)
        try:
            code = int(getattr(status_raw, "value", status_raw))
        except (TypeError, ValueError):
            code = 200
        return code, body
    url = getattr(getattr(sandbox, "metadata", None), "url", None) or ""
    if not url:
        raise RuntimeError("sandbox has no fetch/url")
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        request = getattr(client, method.lower())
        if json_body is not None:
            r = await request(f"{url.rstrip('/')}{path}", json=json_body, headers=headers)
        else:
            r = await request(f"{url.rstrip('/')}{path}", headers=headers)
    parsed = r.json() if r.content else {}
    return r.status_code, parsed if isinstance(parsed, dict) else {}


async def deliver_wake(
    *,
    sandbox_name: str,
    envelope: dict[str, Any],
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """POST /wake. HTTP only — no billing or wallet floor."""
    timeout = _timeout_s(timeout_s)
    if not _blaxel_configured():
        return {
            "accepted": False,
            "error": "blaxel not configured (BL_WORKSPACE/BL_API_KEY)",
            "retryable": False,
        }
    try:
        code, body = await _sandbox_call(
            sandbox_name,
            "/wake",
            method="POST",
            timeout_s=timeout,
            json_body=envelope,
            stamp_runtime_env=True,
        )
        if body:
            return body
        if code in {200, 202}:
            return {"accepted": True, "status": code}
        err = f"http {code}"
        dead = code == 404 or _error_is_dead(err)
        return {
            "accepted": False,
            "error": err,
            "retryable": not dead,
            "dead_sandbox": dead,
        }
    except TimeoutError:
        logger.warning("wake timed out sandbox=%s after %.1fs", sandbox_name, timeout)
        # Not a refusal: the worker may have accepted it and only the answer
        # was lost. The dispatcher asks the node before deciding anything.
        return {
            "accepted": False,
            "error": f"wake timed out after {timeout:.1f}s",
            "retryable": True,
            "unconfirmed": True,
        }
    except Exception as exc:  # noqa: BLE001
        err = str(exc).strip() or repr(exc)
        logger.warning("wake failed sandbox=%s: %s", sandbox_name, err)
        dead = _error_is_dead(err)
        return {
            "accepted": False,
            "error": f"{type(exc).__name__}: {err}",
            "retryable": not dead,
            "dead_sandbox": dead,
        }


async def interrupt(
    *,
    sandbox_name: str,
    agent_id: str,
    envelope: dict[str, Any],
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """POST /wake/interrupt. Ungated: already-admitted wakes stay interruptible."""
    timeout = _timeout_s(timeout_s)
    if not _blaxel_configured():
        return {"interrupted": False}
    try:
        code, body = await _sandbox_call(
            sandbox_name,
            "/wake/interrupt",
            method="POST",
            timeout_s=timeout,
            json_body={"agent_id": agent_id, "envelope": envelope},
        )
        if code != 200:
            return {"interrupted": False}
        return {"interrupted": bool(body.get("interrupted"))}
    except Exception as exc:  # noqa: BLE001
        logger.info(
            "wake interrupt failed sandbox=%s agent=%s: %s",
            sandbox_name,
            agent_id,
            exc,
        )
        return {"interrupted": False}


class RunningWakes(list):
    """A node's running wake rows, plus which worker process gave them.

    Still a ``list``, so every caller that only iterates rows is unchanged.
    The two attributes are for the occupancy poll: ``worker_generation`` tells
    a wake that finished from one whose process died under it, and
    ``delivering`` says whether that process is still sending results.
    """

    worker_generation: str = ""
    delivering: int = 0


async def running_wakes(
    sandbox_name: str, *, timeout_s: float | None = None
) -> list[dict[str, Any]]:
    """GET /internal/running-wakes. Failures raise so silence does not free slots.

    Returns a ``RunningWakes``; a worker image that predates the generation
    stamp answers with it empty.
    """
    timeout = _timeout_s(timeout_s)
    if not _blaxel_configured():
        return []
    code, body = await _sandbox_call(
        sandbox_name,
        "/internal/running-wakes",
        method="GET",
        timeout_s=timeout,
    )
    if code != 200:
        raise RuntimeError(f"running-wakes HTTP {code}")
    running = body.get("running")
    if not isinstance(running, list):
        raise RuntimeError(f"running-wakes invalid body: {type(running).__name__}")
    rows = RunningWakes(row for row in running if isinstance(row, dict))
    rows.worker_generation = str(body.get("worker_generation") or "").strip()
    try:
        rows.delivering = max(0, int(body.get("delivering") or 0))
    except (TypeError, ValueError):
        # Unreadable counts as busy: the poll only reports a lost wake when
        # the node is known not to be sending results.
        rows.delivering = 1
    return rows


async def list_pool_nodes(*, timeout_s: float | None = None) -> list[PoolNode]:
    """Every standby sandbox Blaxel has that env still asks for.

    Raises on a failed listing rather than returning ``[]``. An empty list and
    a failed call are the same value but opposite facts, and the caller treats
    an empty roster as "the fleet is gone" -- which, applied to a transient
    API error, would strand every node's leases and park every event. Let it
    raise and keep the live fleet.
    """
    if not _blaxel_configured():
        return []
    from blaxel.core import SandboxInstance

    wanted = desired_pool_names()
    timeout = float(timeout_s) if timeout_s is not None else _LIST_TIMEOUT_S
    nodes: list[PoolNode] = []
    seen: set[str] = set()
    page = await asyncio.wait_for(SandboxInstance.list(limit=_LIST_PAGE), timeout=timeout)
    while True:
        for sandbox in page.data or []:
            name = str(
                getattr(getattr(sandbox, "metadata", None), "name", "") or ""
            ).strip()
            if not name or name in seen:
                continue
            fleet = wanted.get(name)
            if fleet is None:
                continue
            seen.add(name)
            nodes.append(
                PoolNode(
                    sandbox_name=name,
                    fleet=fleet,
                    # Not-dead rather than a positive health signal: Blaxel
                    # reports lifecycle, not worker readiness. A node that is
                    # up but not serving fails its occupancy probe and is
                    # quarantined by ``refresh_occupancy`` after three
                    # consecutive misses, which is the same outcome the old
                    # ``state == "ready"`` column bought, one tick later.
                    ready=not _status_is_dead(str(getattr(sandbox, "status", "") or "")),
                )
            )
        if not getattr(page, "has_more", False):
            break
        page = await asyncio.wait_for(page.next_page(), timeout=timeout)
    return nodes
