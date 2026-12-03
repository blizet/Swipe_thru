"""Environment-defined sandbox-pool provisioning helpers.

The dispatcher owns placement and leasing in memory. This module is only for
operators: it derives the desired standby fleet from ``SANDBOX_POOL_*`` and
reconciles that fleet with Blaxel without storing pool rows.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

RESEARCH_FLEET = "research"
BOOK_FLEET = "book"


@dataclass
class PoolNode:
    """One standby sandbox as the environment specifies it."""

    pool_index: int
    fleet: str = RESEARCH_FLEET
    sandbox_name: str = ""
    sandbox_id: str = ""
    sandbox_url: str = ""
    wake_port: int = 3000
    state: str = "provisioning"
    image_version: str = ""
    region: str = ""
    memory_mb: int = 4096
    total_slots: int = 0
    last_error: str = ""
    labels: dict[str, str] = field(default_factory=dict)


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return int(default)
    try:
        return int(raw)
    except ValueError:
        return int(default)


def pool_enabled() -> bool:
    return (os.getenv("SANDBOX_POOL_ENABLED") or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def pool_size() -> int:
    """The fixed research-fleet standby count."""
    return max(0, _env_int("SANDBOX_POOL_SIZE", 8))


def book_pool_size() -> int:
    """The fixed reserved book-fleet standby count."""
    return max(0, _env_int("SANDBOX_BOOK_POOL_SIZE", 2))


def slots_per_sandbox() -> int:
    """Threads per pool VM; the worker's unset ceiling is 30."""
    # 40 = the dispatcher's DEFAULT_SLOTS_PER_NODE and the worker's
    # MAX_CONCURRENT_WAKES_CAP; the three move together.
    return max(1, _env_int("SANDBOX_POOL_SLOTS_PER_SANDBOX", 40))


def pool_memory_mb() -> int:
    return max(512, _env_int("SANDBOX_POOL_MEMORY_MB", 4096))


def pool_region() -> str:
    return (os.getenv("SANDBOX_POOL_REGION") or "").strip()


def pool_image() -> str:
    from fleet.manager import ORCHESTRATOR_IMAGE

    return (os.getenv("SANDBOX_POOL_IMAGE") or "").strip() or ORCHESTRATOR_IMAGE


def lease_ttl_s() -> int:
    """Display the legacy pool lease setting; the dispatcher enforces its own."""
    return max(30, _env_int("SANDBOX_POOL_LEASE_TTL_S", 300))


def pool_sandbox_name_for(pool_index: int, fleet: str = RESEARCH_FLEET) -> str:
    prefix = (os.getenv("SANDBOX_POOL_NAME_PREFIX") or "orch-pool").strip()
    suffix = "b" if str(fleet).lower() == BOOK_FLEET else "r"
    return f"{prefix}-{suffix}-{int(pool_index):03d}"


def desired_nodes(fleet: str = RESEARCH_FLEET) -> list[PoolNode]:
    """Return the configured standby target for one fleet."""
    chosen = BOOK_FLEET if str(fleet).lower() == BOOK_FLEET else RESEARCH_FLEET
    size = book_pool_size() if chosen == BOOK_FLEET else pool_size()
    first = 1 if chosen == RESEARCH_FLEET else pool_size() + 1
    return [
        PoolNode(
            pool_index=index,
            fleet=chosen,
            sandbox_name=pool_sandbox_name_for(index, chosen),
            state="provisioning",
            image_version=pool_image(),
            region=pool_region(),
            memory_mb=pool_memory_mb(),
            total_slots=slots_per_sandbox(),
        )
        for index in range(first, first + size)
    ]


def desired_names() -> dict[str, str]:
    """Return ``sandbox_name -> fleet`` for the whole configured fleet."""
    return {
        node.sandbox_name: node.fleet
        for node in desired_nodes(RESEARCH_FLEET) + desired_nodes(BOOK_FLEET)
        if node.sandbox_name
    }


POOL_PROVISION_CONCURRENCY = 4


async def ensure_pool_node(node: PoolNode, *, dry_run: bool = False) -> PoolNode:
    """Create or repair one pool VM and return it with its observed state."""
    from fleet.manager import (
        ORCHESTRATOR_IMAGE,
        WAKE_PORT,
        _blaxel_configured,
        _pool_sandbox_env,
        _sandbox_create_payload,
        _sandbox_id,
        _sandbox_url,
        _timeout_from_env,
        get_sandbox_manager,
    )

    node.wake_port = WAKE_PORT
    node.image_version = node.image_version or pool_image() or ORCHESTRATOR_IMAGE

    if dry_run:
        return node

    if not _blaxel_configured():
        node.state = "unavailable"
        node.last_error = "blaxel not configured"
        return node

    env = _pool_sandbox_env(
        pool_index=node.pool_index,
        memory_mb=node.memory_mb,
        total_slots=node.total_slots,
    )
    env["POOL_FLEET"] = node.fleet
    try:
        from blaxel.core import SandboxInstance
    except ImportError as exc:
        node.state = "dead"
        node.last_error = f"blaxel sdk missing: {exc}"
        return node

    try:
        sandbox = await asyncio.wait_for(
            SandboxInstance.create_if_not_exists(
                _sandbox_create_payload(
                    name=node.sandbox_name,
                    image=node.image_version,
                    env=env,
                    labels={
                        "role": "orchestrator-pool",
                        "pool_index": str(node.pool_index),
                        "fleet": node.fleet,
                    },
                    memory_mb=node.memory_mb,
                    region=node.region,
                )
            ),
            timeout=_timeout_from_env("BLAXEL_PROVISION_TIMEOUT_S", 90.0),
        )
        node.sandbox_id = _sandbox_id(sandbox, node.sandbox_name)
        manager = get_sandbox_manager()
        healthy = await manager.health_check(
            node.sandbox_name,
            timeout_s=_timeout_from_env("BLAXEL_WORKER_READY_TIMEOUT_S", 60.0),
        )
        if not healthy:
            node.state = "provisioning"
            node.last_error = "worker readiness deadline expired"
            return node
        url = _sandbox_url(sandbox)
        if url:
            node.sandbox_url = url
        await manager.push_runtime_env(node.sandbox_name, url)
        node.state = "ready"
        node.last_error = ""
        return node
    except Exception as exc:  # noqa: BLE001
        logger.exception("pool sandbox provision failed index=%s", node.pool_index)
        node.state = "provisioning"
        node.last_error = str(exc)[:1000]
        return node


async def list_live_pool_sandboxes() -> dict[str, str]:
    """Return ``sandbox_name -> status`` for every Blaxel pool sandbox."""
    from fleet.manager import _blaxel_configured

    if not _blaxel_configured():
        return {}
    from blaxel.core import SandboxInstance

    prefix = pool_sandbox_name_for(0).rsplit("-", 2)[0]
    found: dict[str, str] = {}
    page = await SandboxInstance.list(limit=100)
    while True:
        for sandbox in page.data or []:
            name = str(
                getattr(getattr(sandbox, "metadata", None), "name", "") or ""
            ).strip()
            if name.startswith(f"{prefix}-"):
                found[name] = str(getattr(sandbox, "status", "") or "")
        if not getattr(page, "has_more", False):
            break
        page = await page.next_page()
    return found


async def reconcile_pool(*, dry_run: bool = False, store: Any = None) -> dict[str, Any]:
    """Make the live pool match ``SANDBOX_POOL_*``. Idempotent."""
    del store
    desired = desired_nodes(RESEARCH_FLEET) + desired_nodes(BOOK_FLEET)
    summary: dict[str, Any] = {
        "desired": len(desired),
        "ready": 0,
        "provisioning": 0,
        "retired": 0,
        "dry_run": bool(dry_run),
    }
    if not desired:
        return summary

    semaphore = asyncio.Semaphore(POOL_PROVISION_CONCURRENCY)

    async def provision(want: PoolNode) -> PoolNode:
        async with semaphore:
            return await ensure_pool_node(want, dry_run=dry_run)

    nodes = await asyncio.gather(*(provision(want) for want in desired))
    for node in nodes:
        if node.state == "ready":
            summary["ready"] += 1
        else:
            summary["provisioning"] += 1
    summary["nodes"] = nodes

    try:
        live = await list_live_pool_sandboxes()
    except Exception as exc:  # noqa: BLE001
        logger.warning("pool listing failed; cannot report retirements: %s", exc)
        return summary
    extra = sorted(set(live) - set(desired_names()))
    summary["retired"] = len(extra)
    if extra:
        summary["retiring"] = extra
        logger.warning(
            "%d pool sandbox(es) above SANDBOX_POOL_SIZE take no new wakes and "
            "can be deleted once idle: %s",
            len(extra),
            ", ".join(extra),
        )
    return summary


__all__ = [
    "BOOK_FLEET",
    "RESEARCH_FLEET",
    "PoolNode",
    "book_pool_size",
    "desired_names",
    "desired_nodes",
    "ensure_pool_node",
    "lease_ttl_s",
    "list_live_pool_sandboxes",
    "pool_enabled",
    "pool_image",
    "pool_memory_mb",
    "pool_region",
    "pool_sandbox_name_for",
    "pool_size",
    "reconcile_pool",
    "slots_per_sandbox",
]
