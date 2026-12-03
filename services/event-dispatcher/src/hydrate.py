"""Filling the maps: once at boot, and on every reconcile and occupancy tick.

The cost of holding everything in memory is that a fresh process knows nothing,
and this module is that cost paid in one place. Three jobs:

**Load.** One batched read of the control plane's AGENT tables -- routes,
config, open books -- into the agent maps. This is the only database traffic
the dispatcher does on purpose, and it is off the wake path by construction:
it happens before the process accepts a frame, and again on the reconcile tick
to pick up anything a push failed to deliver. The fleet is not in it.

**Install the fleet.** ``install_nodes`` takes the roster Blaxel reports --
never a control-plane table -- and swaps the slot table's node list. It runs
at boot and on the occupancy tick, beside the probe it feeds.

**Refresh occupancy.** Every ready node is asked what it is actually running,
per node, and the answer replaces that node's rows in the slot table. This runs
at two moments: at boot (a fresh process's table is empty while sandboxes
still hold wakes it never dispatched) and on the occupancy poll, which is the
backstop release path for finished and dead wakes — the worker's completion
POST is the fast path, and what it misses or what crashed dies here. A node
that does not answer keeps its rows: observation is the truth, absence of
observation is not.

All three are best-effort per item. A single unreadable agent must not stop the
other nine hundred from being dispatchable.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from slots import Node, Slot, SlotTable
from state import DispatcherState

logger = logging.getLogger(__name__)

#: Nodes polled at once at boot. The fleet is small, so this is about not
#: opening sixty sockets in one breath rather than about throughput.
ADOPT_CONCURRENCY = 8
ADOPT_TIMEOUT_S = 5.0


def config_entry(route: Any, *, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """One agent's in-memory config, in the shape ``build_envelope`` reads.

    ``config_snapshot`` is the bundle the sandbox applies verbatim; everything
    beside it is what this process needs to make placement and gating
    decisions without opening the bundle.
    """
    entry = route.to_cache_entry() if hasattr(route, "to_cache_entry") else dict(route)
    return {
        "agent_id": str(entry.get("agent_id") or "").strip(),
        "user_id": str(entry.get("user_id") or "").strip(),
        "trigger_id": str(entry.get("trigger_id") or ""),
        "provider_strategy_id": int(entry.get("provider_strategy_id") or 0),
        "enabled": True,
        "agent_status": str(entry.get("agent_status") or "active"),
        "agent_status_epoch": int(entry.get("agent_status_epoch") or 0),
        "max_slots": int(entry.get("max_slots") or 0),
        "config_version": int(entry.get("config_version") or 0),
        "runtime_generation": int(entry.get("runtime_generation") or 0),
        "tool_catalog": list(entry.get("tool_catalog") or [])
        if isinstance(entry.get("tool_catalog"), list)
        else [],
        "enabled_capabilities": list(entry.get("enabled_capabilities") or [])
        if isinstance(entry.get("enabled_capabilities"), list)
        else [],
        "thesis_text": str(entry.get("thesis_text") or ""),
        "entry_confidence_threshold": entry.get("entry_confidence_threshold"),
        "entry_conviction_threshold": entry.get("entry_conviction_threshold"),
        "min_edge": entry.get("min_edge"),
        "topic_filters": entry.get("topic_filters") or entry.get("market_filters"),
        "raw_config": dict(entry.get("raw_config") or {})
        if isinstance(entry.get("raw_config"), dict)
        else {},
        "config_snapshot": dict(snapshot or entry.get("config_snapshot") or {}),
    }


def _restore_config_snapshots(
    configs: dict[str, dict[str, Any]],
    *,
    state: DispatcherState,
    snapshot_loader: Any = None,
) -> tuple[int, int]:
    """Refill ``config_snapshot`` on entries rebuilt from route rows.

    A route row carries no snapshot, so ``config_entry(route)`` always yields
    an empty one. Because ``load_into`` replaces the config map wholesale and
    runs every ``ROUTE_RECONCILE_SECONDS``, the rebuilt empty entry used to
    overwrite whatever the control plane had pushed -- giving a pushed
    snapshot a life expectancy of one reconcile tick. Downstream that is not a
    degraded wake but a dead one: ``build_envelope`` omits ``config`` when the
    snapshot is empty, the worker falls back to the control plane's
    sandbox-bootstrap route, and the wake dies on "sandbox config snapshot
    missing".

    Carry the live one forward first, and only reach for the loader when this
    process has never held one -- the cold-start case a restart creates.
    """
    carried = 0
    loaded = 0
    for agent_id, entry in configs.items():
        if entry.get("config_snapshot"):
            continue
        previous = state.config_for(agent_id)
        if previous:
            snapshot = previous.get("config_snapshot")
            if isinstance(snapshot, dict) and snapshot:
                entry["config_snapshot"] = dict(snapshot)
                carried += 1
                continue
        if snapshot_loader is None:
            continue
        try:
            fetched = snapshot_loader(entry.get("user_id") or "", agent_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("config snapshot load failed agent=%s: %s", agent_id, exc)
            continue
        if isinstance(fetched, dict) and fetched:
            entry["config_snapshot"] = dict(fetched)
            loaded += 1
    return carried, loaded


def load_into(
    state: DispatcherState,
    *,
    store: Any,
    snapshot_loader: Any = None,
    cold: bool | None = None,
) -> dict[str, int]:
    """Rebuild routes and configs from the hydrate store. Synchronous.

    Called from a worker thread. Replaces both maps wholesale rather than
    merging: an agent whose binding was deleted must disappear, and a merge
    would keep waking it from a stale entry until something noticed.

    ``snapshot_loader(user_id, agent_id) -> dict | None`` remains for unit
    tests. Production passes a store with ``load_agent_records`` so config
    and the open book arrive in one batched read. A config or book that
    cannot be read is omitted on a cold boot and never represented as ``{}``
    or ``open_positions: []``. Reconcile carries a known-good in-memory
    snapshot across a transient partial read.
    """
    routes = store.list_enabled_routes()
    if cold is None:
        cold = not bool(state.snapshot().get("agents_configured"))

    tools_by_agent: dict[str, list[str]] = {}
    agent_ids = sorted(
        {
            str(r.agent_id or "").strip()
            for r in routes
            if r.enabled and str(r.agent_id or "").strip()
        }
    )
    if agent_ids and hasattr(store, "list_tool_catalog_by_agent_ids"):
        try:
            tools_by_agent = store.list_tool_catalog_by_agent_ids(agent_ids)
        except Exception as exc:  # noqa: BLE001
            logger.warning("hydrate tool catalog failed: %s", exc)

    records: dict[str, Any] = {}
    records_read_ok = True
    if agent_ids and hasattr(store, "load_agent_records"):
        try:
            records = store.load_agent_records(agent_ids)
        except Exception as exc:  # noqa: BLE001
            logger.warning("hydrate agent records failed: %s", exc)
            records = {}
            records_read_ok = False

    route_map: dict[int, set[str]] = {}
    configs: dict[str, dict[str, Any]] = {}
    for route in routes:
        if not route.enabled:
            continue
        agent_id = str(route.agent_id or "").strip()
        provider_id = int(route.provider_strategy_id or 0)
        if not agent_id or not provider_id:
            continue
        route_map.setdefault(provider_id, set()).add(agent_id)
        entry = config_entry(route)
        record = records.get(agent_id)
        if record is not None:
            tools = list(getattr(record, "tool_catalog", None) or [])
            if tools:
                entry["tool_catalog"] = tools
            if getattr(record, "max_slots", 0):
                entry["max_slots"] = int(record.max_slots)
            if getattr(record, "agent_status", ""):
                entry["agent_status"] = str(record.agent_status)
            if getattr(record, "config_version", 0):
                entry["config_version"] = int(record.config_version)
                entry["agent_status_epoch"] = int(record.agent_status_epoch or record.config_version)
            snapshot = getattr(record, "config_snapshot", None)
            if isinstance(snapshot, dict) and snapshot:
                entry["config_snapshot"] = dict(snapshot)
        tools = tools_by_agent.get(agent_id)
        if tools and not entry.get("tool_catalog"):
            entry["tool_catalog"] = list(tools)
        existing = configs.get(agent_id)
        if existing is None or int(entry.get("config_version") or 0) >= int(
            existing.get("config_version") or 0
        ):
            configs[agent_id] = entry

    carried, loaded = _restore_config_snapshots(
        configs, state=state, snapshot_loader=snapshot_loader
    )

    keep: dict[str, dict[str, Any]] = {}
    missing_config = 0
    unreadable = 0
    read_ok = records_read_ok
    for agent_id, entry in configs.items():
        snapshot = entry.get("config_snapshot")
        has_snapshot = isinstance(snapshot, dict) and bool(snapshot)
        record = records.get(agent_id)

        # The book decides nothing about servability. An agent that holds no
        # markets is flat, not broken, and an agent whose book we failed to
        # read is served without a ``state`` key -- which the worker already
        # reads as "leave my book alone". This used to be `has_snapshot and
        # book_ok`, and because the book read failed fleet-wide, one bad GET
        # dropped every agent.
        if record is not None and record.open_positions is not None:
            state.put_positions(
                agent_id,
                {
                    "open_positions": list(record.open_positions),
                    "position_version": int(record.config_version or 0),
                },
            )

        if has_snapshot:
            keep[agent_id] = entry
            continue

        # Only overwrite from the previous entry when the fresh read gave us
        # nothing. Carrying forward unconditionally threw away a good new
        # snapshot whenever some unrelated read had failed.
        if not cold:
            previous = state.config_for(agent_id)
            prev_snap = (previous or {}).get("config_snapshot") if previous else None
            if isinstance(prev_snap, dict) and prev_snap:
                entry["config_snapshot"] = dict(prev_snap)
                keep[agent_id] = entry
                carried += 1
                continue

        if not records_read_ok or (
            record is not None and not getattr(record, "config_read_ok", True)
        ):
            # Could not read, so we know nothing. Not evidence of anything.
            unreadable += 1
            read_ok = False
            continue
        missing_config += 1

    # The route map is NOT pruned by ``keep``. An agent the control plane says
    # to serve stays routed even when we hold no config for it, so the miss
    # surfaces at ``handle_trigger`` as a named, repairable condition instead
    # of vanishing into ``unknown_trigger`` -- which is indistinguishable from
    # a strategy nobody subscribes to, and which no repair path can observe.
    configs = keep

    bindings = state.replace_routes(route_map)
    agents = state.replace_configs(configs)
    return {
        "bindings": bindings,
        "agents": agents,
        "triggers": len(route_map),
        "snapshots_carried": carried,
        "snapshots_loaded": loaded,
        "agents_missing_config": missing_config,
        "agents_unreadable": unreadable,
        "read_ok": read_ok,
    }


def install_nodes(table: SlotTable, rows: Any, *, slots_per_node: int) -> int:
    """Install the fleet from a Blaxel roster. Pure -- the caller does the I/O.

    ``rows`` is what ``sandbox_client.list_pool_nodes`` returned: one entry per
    standby sandbox with ``sandbox_name``, ``fleet`` and ``ready``. Per-node
    thread counts do not come back from Blaxel, so every node advertises
    ``slots_per_node``; that was already the effective value, because the
    provisioner wrote the same env-derived number into every registry row.

    An empty roster is ignored rather than applied. ``replace_nodes`` is a
    wholesale swap, so an empty answer would set fleet capacity to zero, and a
    node dropped from the table takes its in-flight leases with it: the wakes
    it is running lose their slot records, their completion POSTs no-op, and
    the agents they belong to leak admission until this process restarts.

    That is not hypothetical in the registry-backed version of this function.
    On 2026-09-20 the ``public`` schema was dropped and recreated two minutes
    after a deploy; the dispatcher had already hydrated 10 nodes, read 0 from
    then on, and sat at zero capacity with ten healthy VMs running. Blaxel
    answering "no sandboxes" while VMs are live is describing the API, not the
    fleet -- so keep what is known and say so, loudly, once per tick.
    """
    nodes: list[Node] = []
    for row in rows or []:
        name = str(getattr(row, "sandbox_name", "") or "").strip()
        if not name:
            continue
        nodes.append(
            Node(
                sandbox_name=name,
                fleet=str(getattr(row, "fleet", "") or "research"),
                total_slots=int(slots_per_node),
                ready=bool(getattr(row, "ready", False)),
            )
        )
    if not nodes:
        live = len(table.nodes_for("research")) + len(table.nodes_for("book"))
        if live:
            logger.error(
                "blaxel returned 0 pool sandboxes while %d are installed; "
                "keeping the live fleet. Check SANDBOX_POOL_NAME_PREFIX and "
                "the workspace credentials before assuming the VMs are gone.",
                live,
            )
            return live
    return table.replace_nodes(nodes)


def merged_config_entry(held: dict[str, Any] | None, push: dict[str, Any]) -> dict[str, Any]:
    """A pushed config merged onto the one already held.

    A push names only the keys it carries. The agent-edit push carries no
    ``user_id``, ``tool_catalog`` or ``trigger_id``; replacing the entry
    wholesale blanked them, so every wake until the next reconcile went out
    with ``user_id=""`` and the pool worker refused it.
    """
    held = dict(held or {})
    return config_entry(
        {**held, **push},
        snapshot=push.get("config_snapshot") or held.get("config_snapshot"),
    )


async def adopt_occupancy(
    table: SlotTable,
    *,
    probe: Any,
    now_s: float,
    lease_ttl_s: float,
    only: set[str] | None = None,
) -> dict[str, Any]:
    """Ask every ready node what it is running, and merge the answer per node.

    ``probe(sandbox_name) -> list[dict]`` returns the wakes a node currently
    has in flight; each needs ``event_id`` and ``agent_id``, and book wakes
    additionally carry ``wake_id``. A node that does not answer keeps its
    current rows — observation replaces, silence does not erase — and its name
    is returned in ``failed`` so the caller can count toward ``mark_dead``.

    Does not touch admission state: a boot-time adopt onto a fresh table wants
    a wholesale ``reset_in_flight`` afterwards, a periodic refresh wants
    per-freed-slot releases. Returns ``freed`` and ``observed`` so the caller
    decides, plus ``workers``: for each node that answered, the worker
    generation and in-flight delivery count it reported (``("", 0)`` when the
    probe's answer carries neither -- see ``sandbox_client.RunningWakes``).
    """
    ready = [
        n
        for n in table.nodes_for("research") + table.nodes_for("book")
        if n.ready and (only is None or n.sandbox_name in only)
    ]
    semaphore = asyncio.Semaphore(ADOPT_CONCURRENCY)
    freed: list[Slot] = []
    observed: list[Slot] = []
    failed: list[str] = []
    workers: dict[str, tuple[str, int]] = {}

    async def ask(node: Node) -> None:
        async with semaphore:
            try:
                running = await asyncio.wait_for(
                    probe(node.sandbox_name), timeout=ADOPT_TIMEOUT_S
                )
            except Exception as exc:  # noqa: BLE001
                failed.append(node.sandbox_name)
                logger.warning(
                    "occupancy probe failed node=%s: %s", node.sandbox_name, exc
                )
                return
            workers[node.sandbox_name] = (
                str(getattr(running, "worker_generation", "") or ""),
                int(getattr(running, "delivering", 0) or 0),
            )
            slots: list[Slot] = []
            for index, wake in enumerate(running or []):
                if not isinstance(wake, dict):
                    continue
                slots.append(
                    Slot(
                        sandbox_name=node.sandbox_name,
                        slot_index=index,
                        fleet=node.fleet,
                        user_id=str(wake.get("user_id") or ""),
                        agent_id=str(wake.get("agent_id") or ""),
                        event_id=str(wake.get("event_id") or ""),
                        wake_id=str(wake.get("wake_id") or ""),
                        leased_at_s=now_s,
                        expires_at_s=now_s + lease_ttl_s,
                    )
                )
            installed, node_freed = table.adopt_node(
                node.sandbox_name, slots, now_s=now_s
            )
            observed.extend(installed)
            freed.extend(node_freed)

    await asyncio.gather(*[ask(node) for node in ready], return_exceptions=True)

    logger.info(
        "occupancy refresh nodes=%d slots=%d freed=%d probes_failed=%d",
        len(ready),
        len(observed),
        len(freed),
        len(failed),
    )
    return {
        "nodes": len(ready),
        "slots": len(observed),
        "freed": freed,
        "observed": observed,
        "failed": failed,
        "workers": workers,
    }


__all__ = [
    "adopt_occupancy",
    "config_entry",
    "install_nodes",
    "merged_config_entry",
    "load_into",
]
