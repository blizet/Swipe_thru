"""Push agent state into the event dispatcher's memory.

The dispatcher holds every map in process and reads no database on the wake
path, so this is not a cache invalidation any more -- it is how the dispatcher
learns anything at all. A push that does not land means the change takes effect
on the next reconcile tick instead of immediately, which is why the tick still
exists; but for a pause, "immediately" is the whole point, so callers that
matter check the return value.

One funnel, deliberately. Every call site that changes an agent goes through
here rather than growing its own POST, because the one it forgets to add is the
one that leaves the dispatcher serving a stale config.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)


def ingestion_base_url() -> str:
    """Where the event dispatcher lives.

    ``TRIGGER_INGESTION_URL`` is still honoured so a deploy mid-rename does not
    go dark; ``EVENT_DISPATCHER_URL`` is the name to set.
    """
    return (
        os.getenv("EVENT_DISPATCHER_URL")
        or os.getenv("TRIGGER_INGESTION_URL")
        or ""
    ).rstrip("/")


def _auth_headers() -> dict[str, str]:
    """Build auth headers for Blaxel-hosted or local ingestion.

    Private Blaxel agents authenticate the *gateway* via
    ``X-Blaxel-Authorization: Bearer <BL_API_KEY>`` (and optional workspace).
    The ingestion app itself may also require
    ``Authorization: Bearer <INGESTION_AUTH_TOKEN>`` when that env is set.

    Putting the Blaxel key in ``Authorization`` alone fails when the deploy
    has ``INGESTION_AUTH_TOKEN`` — gateway and app both read that header.
    """
    bl_key = (os.getenv("BL_API_KEY") or "").strip()
    app_token = (
        os.getenv("EVENT_DISPATCHER_AUTH_TOKEN")
        or os.getenv("INGESTION_AUTH_TOKEN")
        or ""
    ).strip()
    workspace = (os.getenv("BL_WORKSPACE") or "").strip()

    headers = {"Content-Type": "application/json"}
    if bl_key:
        headers["X-Blaxel-Authorization"] = f"Bearer {bl_key}"
        if workspace:
            headers["X-Blaxel-Workspace"] = workspace

    # App-level token when set; otherwise reuse BL key so empty-AUTH_TOKEN
    # Blaxel deploys (trust gateway) still receive a Bearer for local proxies.
    bearer = app_token or bl_key
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
        # The Blaxel gateway strips Authorization before the dispatcher app
        # sees it (2026-11-15); the dispatcher also reads X-Conduence-Auth.
        headers["X-Conduence-Auth"] = f"Bearer {bearer}"
    return headers


def refresh_ingestion(payload: dict[str, Any]) -> bool:
    """Push one agent change into the dispatcher's memory. True when it landed.

    There is one place to tell now, which is the point of the consolidation.
    """
    base = ingestion_base_url()
    if not base:
        logger.debug("EVENT_DISPATCHER_URL unset; skip state push")
        return False
    try:
        with httpx.Client(timeout=10.0) as client:
            res = client.post(
                f"{base}/state/refresh",
                headers=_auth_headers(),
                json=payload,
            )
        if res.status_code >= 400:
            logger.warning("dispatcher state push failed: %s %s", res.status_code, res.text[:200])
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("dispatcher state push error: %s", exc)
        return False


def push_open_positions(payload: dict[str, Any]) -> bool:
    """POST one agent's open-position book to the dispatcher ``/internal/positions``.

    The dispatcher puts open positions into every wake envelope and reads them
    from nowhere else, so this is how its agent -> open-markets mapping ever
    moves after a trade. Called by the run-persist handler once a wake's
    patches are applied, so the mapping is written by the control plane — the
    owner of the persisted book — rather than by the sandbox that traded it.

    Best-effort only when no dispatcher is configured (local development).
    Production treats a missed 2xx as delivery failure so the caller can
    refuse the persist/order response; the outbox retries after a crash.
    """
    base = ingestion_base_url()
    if not base:
        logger.debug("EVENT_DISPATCHER_URL unset; skip positions push")
        return False
    try:
        with httpx.Client(timeout=10.0) as client:
            res = client.post(
                f"{base}/internal/positions",
                headers=_auth_headers(),
                json=payload,
            )
        if res.status_code >= 400:
            logger.warning(
                "dispatcher positions push failed: %s %s",
                res.status_code,
                res.text[:200],
            )
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("dispatcher positions push error: %s", exc)
        return False
