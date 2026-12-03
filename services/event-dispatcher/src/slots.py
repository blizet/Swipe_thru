"""The sixth map: which slot on which sandbox is free, held in memory.

Replaces ``claim_pool_slot`` -- a Postgres function that did slot
allocation, quota enforcement, the pause fence and lease stamping in one atomic
transaction. That atomicity came from ``pg_advisory_xact_lock``; here it comes
from ``threading.RLock`` and one process holding the maps.
Trading one for the other is what removes the last network round trip before
a wake.

Three of that function's four jobs moved elsewhere rather than disappearing:

* **Quota** -> ``DispatcherState.try_admit``, now per-agent instead of per-user.
  The wakes an agent is running are counted from this table (``held_for_agent``),
  research and book together, so a freed slot frees admission with it.
* **Pause fence** -> ``DispatcherState.is_active``, fed by a control-plane push.
* **Idempotent re-claim** -> ``claim`` returns the slot already held for an
  ``event_id`` instead of allocating a second one.

What stays here is placement and the lease. ``release_event`` is keyed by
``event_id`` precisely so two release paths can run at once: the worker's
completion report is the fast path and the occupancy poll is the backstop,
and both may legitimately see the same finished wake.

**Pure apart from the lock.** The caller passes ``now_s``; nothing in this
module reads a clock or the environment. A lease is therefore testable with
literals, which matters because the poll is the only thing standing between
a sandbox dying mid-wake and a slot that is never given back.

The consequence of holding this in memory, stated plainly: a process that
restarts knows nothing about slots that are still occupied by running wakes.
``adopt`` exists for exactly that, and ``hydrate.py`` calls it with what the
sandboxes themselves report. Skipping that step double-books busy nodes.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

RESEARCH_FLEET = "research"
BOOK_FLEET = "book"

#: How long a claim survives without the wake reporting back. This is the real
#: bound on a stranded slot, not a safety net: the worker's completion callback
#: is a single POST with no retry, so a lost release is an ordinary outcome and
#: the occupancy poll is the primary recovery path.
DEFAULT_LEASE_TTL_S = 300.0

#: Wakes one pool sandbox runs at once when the registry does not say. Matches
#: ``SANDBOX_POOL_SLOTS_PER_SANDBOX`` and the worker's ``MAX_CONCURRENT_WAKES``.
DEFAULT_SLOTS_PER_NODE = 40

#: How long a claim whose ``/wake`` has not been confirmed survives a poll that
#: does not report it. The POST can still be in flight (its timeout is 45 s),
#: and the worker only lists a wake once it has accepted it.
UNCONFIRMED_GRACE_S = 60.0


@dataclass(frozen=True)
class Slot:
    """One claimed thread on one sandbox."""

    sandbox_name: str
    slot_index: int
    fleet: str
    user_id: str
    agent_id: str
    event_id: str
    leased_at_s: float
    expires_at_s: float
    wake_id: str = ""

    @property
    def key(self) -> tuple[str, int]:
        return (self.sandbox_name, self.slot_index)

    def to_dict(self) -> dict[str, Any]:
        """Ops/audit shape only. This never rides the wake envelope.

        The envelope deliberately carries no slot identity: the worker used to
        echo ``pool_slot`` back on completion so the dispatcher knew what to
        free, and that made the sandbox a participant in capacity accounting it
        has no business knowing about. ``_by_event`` holds the mapping locally
        instead, keyed by the ``event_id`` the occupancy poll observes.
        """
        return {
            "sandbox_name": self.sandbox_name,
            "slot_index": self.slot_index,
            "fleet": self.fleet,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "event_id": self.event_id,
        }


@dataclass
class Node:
    """One pool sandbox and how many threads it can run."""

    sandbox_name: str
    fleet: str = RESEARCH_FLEET
    total_slots: int = DEFAULT_SLOTS_PER_NODE
    ready: bool = True
    last_error: str = ""


@dataclass(frozen=True)
class Claim:
    """Outcome of a claim. A refusal is data, never an exception."""

    ok: bool
    slot: Slot | None = None
    reason: str = ""
    reused: bool = False

    @property
    def retryable(self) -> bool:
        """Whether waiting could change the answer.

        ``pool_full`` clears when a wake finishes; ``no_nodes`` does not clear
        without an operator provisioning capacity, but it is still not the
        event's fault, so it parks rather than failing.
        """
        return not self.ok and self.reason in {"pool_full", "no_nodes"}


@dataclass(frozen=True)
class Release:
    """What a release freed, and for how long it was held.

    ``seconds`` is the unit a pooled account is billed in, and this is the only
    moment that knows it. ``released=False`` means the slot had already been
    freed or re-let, which is the ordinary outcome of a two-mechanism release
    (worker callback and reaper) and must not be billed twice.
    """

    released: bool
    slot: Slot | None = None
    seconds: float = 0.0


def next_free_slot(
    nodes: list[tuple[str, int]],
    held: set[tuple[str, int]],
    *,
    prefer: str = "",
) -> tuple[str, int] | None:
    """The ``(sandbox_name, slot_index)`` to place the next wake on, or ``None``.

    ``nodes`` is ``(sandbox_name, total_slots)`` for claimable nodes only.
    Least-loaded: the node with the lowest held/total share wins, ties broken by
    name, and the lowest free index on it. Packing one node first put every
    observed research wake on ``r-001`` while seven siblings idled.

    ``prefer`` (a reserved agent's sticky book node) wins only while it has a
    free slot; it never blocks the claim. Stated as a pure function so the
    ordering can be pinned without a slot table.
    """
    used: dict[str, int] = {}
    for name, _index in held:
        used[name] = used.get(name, 0) + 1
    open_nodes = [
        (name, max(0, int(total)))
        for name, total in nodes
        if used.get(name, 0) < max(0, int(total))
    ]
    if not open_nodes:
        return None
    preferred = [item for item in open_nodes if prefer and item[0] == prefer]
    name, total = preferred[0] if preferred else min(
        open_nodes, key=lambda item: (used.get(item[0], 0) / item[1], item[0])
    )
    for slot_index in range(total):
        if (name, slot_index) not in held:
            return (name, slot_index)
    return None  # pragma: no cover - open_nodes guarantees a free index


class SlotTable:
    """Free-slot map for both fleets. Single-writer, lock-guarded."""

    def __init__(self, *, lease_ttl_s: float = DEFAULT_LEASE_TTL_S) -> None:
        self._lock = threading.RLock()
        self._nodes: dict[str, Node] = {}
        self._held: dict[tuple[str, int], Slot] = {}
        # event id -> slot key. What replaced the envelope's ``pool_slot``.
        self._by_event: dict[str, tuple[str, int]] = {}
        # A completion can beat a probe response that was already in flight.
        # Keep a bounded tombstone so that stale response cannot resurrect its
        # event and steal capacity back from the completion fast path.
        self._completed_events: dict[str, float] = {}
        # event id -> claim time, for claims whose /wake is not yet confirmed.
        self._unconfirmed: dict[str, float] = {}
        self.lease_ttl_s = max(1.0, float(lease_ttl_s))
        self._completion_tombstone_ttl_s = max(60.0, self.lease_ttl_s)
        self._claims = 0
        self._releases = 0
        self._reaped = 0

    # --- fleet membership -------------------------------------------------

    def replace_nodes(self, nodes: list[Node]) -> int:
        """Swap the node list. Slots on nodes that vanished are dropped.

        Dropped rather than kept: a node absent from the registry is a VM that
        no longer exists, and a lease against it is a lie that would otherwise
        expire only on the reaper's schedule.
        """
        with self._lock:
            self._nodes = {n.sandbox_name: n for n in nodes if n.sandbox_name}
            live = set(self._nodes)
            stale = [key for key in self._held if key[0] not in live]
            for key in stale:
                slot = self._held.pop(key, None)
                if slot is not None:
                    self._by_event.pop(slot.event_id, None)
                    self._unconfirmed.pop(slot.event_id, None)
            return len(self._nodes)

    def upsert_node(self, node: Node) -> None:
        with self._lock:
            self._nodes[node.sandbox_name] = node

    def mark_dead(self, sandbox_name: str, *, reason: str = "") -> list[Slot]:
        """Quarantine a node and free every slot it held.

        A dead VM's leases are lies, and on a pool node they are several
        tenants' capacity rather than one user's -- waiting out the lease is
        not good enough. Returns the freed slots so the caller can decrement
        the matching in-flight counters; those wakes are never completing.
        """
        name = str(sandbox_name or "").strip()
        with self._lock:
            node = self._nodes.get(name)
            if node is not None:
                node.ready = False
                node.last_error = str(reason or "")[:300]
            freed: list[Slot] = []
            for key in [k for k in self._held if k[0] == name]:
                slot = self._held.pop(key, None)
                if slot is not None:
                    self._by_event.pop(slot.event_id, None)
                    self._unconfirmed.pop(slot.event_id, None)
                    freed.append(slot)
            return freed

    def nodes_for(self, fleet: str) -> list[Node]:
        want = _norm_fleet(fleet)
        with self._lock:
            return [
                Node(
                    sandbox_name=n.sandbox_name,
                    fleet=n.fleet,
                    total_slots=n.total_slots,
                    ready=n.ready,
                    last_error=n.last_error,
                )
                for n in self._nodes.values()
                if n.fleet == want
            ]

    # --- claim / release --------------------------------------------------

    def claim(
        self,
        *,
        fleet: str,
        user_id: str,
        agent_id: str,
        event_id: str,
        now_s: float,
        prefer_sandbox: str = "",
        lease_ttl_s: float | None = None,
    ) -> Claim:
        """Take one slot for this wake, or explain why not.

        The held map is the single source of busy/quiet until the occupancy
        poll replaces it with observation; nothing here expires on its own.
        """
        want = _norm_fleet(fleet)
        ttl = self.lease_ttl_s if lease_ttl_s is None else max(1.0, float(lease_ttl_s))
        eid = str(event_id or "").strip()
        with self._lock:
            self._prune_completed_events(float(now_s))
            # A new admitted wake is authoritative even if a caller deliberately
            # reuses an event id after the bounded stale-observation window.
            if eid:
                self._completed_events.pop(eid, None)
            # Idempotent re-claim: a retry for the same event must assume the
            # slot it already holds, never burn a second one.
            existing_key = self._by_event.get(eid) if eid else None
            if existing_key is not None:
                held = self._held.get(existing_key)
                if held is not None:
                    renewed = Slot(
                        sandbox_name=held.sandbox_name,
                        slot_index=held.slot_index,
                        fleet=held.fleet,
                        user_id=held.user_id,
                        agent_id=held.agent_id,
                        event_id=held.event_id,
                        leased_at_s=held.leased_at_s,
                        expires_at_s=float(now_s) + ttl,
                    )
                    self._held[existing_key] = renewed
                    return Claim(ok=True, slot=renewed, reused=True)

            candidates = [
                (n.sandbox_name, n.total_slots)
                for n in self._nodes.values()
                if n.fleet == want and n.ready and n.total_slots > 0
            ]
            if not candidates:
                return Claim(ok=False, reason="no_nodes")

            # The preference is how a reserved agent's book stays on the sandbox
            # holding its warm state; it never blocks, because least-loaded
            # over the rest of the fleet is the fallback in the same call.
            chosen = next_free_slot(
                candidates,
                set(self._held),
                prefer=str(prefer_sandbox or "").strip(),
            )
            if chosen is None:
                return Claim(ok=False, reason="pool_full")

            sandbox_name, slot_index = chosen
            slot = Slot(
                sandbox_name=sandbox_name,
                slot_index=slot_index,
                fleet=want,
                user_id=str(user_id or ""),
                agent_id=str(agent_id or ""),
                event_id=eid,
                leased_at_s=float(now_s),
                expires_at_s=float(now_s) + ttl,
            )
            self._held[slot.key] = slot
            if eid:
                self._by_event[eid] = slot.key
                self._unconfirmed[eid] = float(now_s)
            self._claims += 1
            return Claim(ok=True, slot=slot)

    def confirm(self, event_id: str) -> None:
        """The worker accepted this event's wake: a poll may now free its slot."""
        with self._lock:
            self._unconfirmed.pop(str(event_id or "").strip(), None)

    def has_free(self, fleet: str) -> bool:
        """Whether a claim on this fleet could succeed right now."""
        return self.occupancy(fleet)["free_slots"] > 0

    def completed_recently(self, event_id: str) -> bool:
        """Whether this event's completion was reported within the tombstone window."""
        with self._lock:
            return str(event_id or "").strip() in self._completed_events

    def is_unconfirmed(self, event_id: str) -> bool:
        with self._lock:
            return str(event_id or "").strip() in self._unconfirmed

    def release_event(self, event_id: str, now_s: float) -> Release:
        """Free the slot this event holds, and report how long it held it.

        Keyed on ``event_id`` because that is all the completion callback
        carries now. A release for an event this table has never seen (or has
        already freed) reports ``released=False`` rather than raising -- that
        is the normal outcome after an occupancy poll already took it, and
        the held seconds must not be counted twice for one lease.
        """
        eid = str(event_id or "").strip()
        if not eid:
            return Release(released=False)
        with self._lock:
            self._prune_completed_events(float(now_s))
            self._unconfirmed.pop(eid, None)
            key = self._by_event.pop(eid, None)
            if key is None:
                return Release(released=False)
            slot = self._held.pop(key, None)
            if slot is None:
                return Release(released=False)
            self._completed_events[eid] = float(now_s)
            self._releases += 1
            return Release(
                released=True,
                slot=slot,
                seconds=max(0.0, float(now_s) - slot.leased_at_s),
            )

    def adopt_node(
        self, sandbox_name: str, slots: list[Slot], *, now_s: float | None = None
    ) -> tuple[list[Slot], list[Slot]]:
        """Replace one answered node's occupancy with what it reports.

        Returns ``(installed, freed)``. Matched by **event id**, never by list
        position: a wake the node still reports keeps the slot it was claimed
        on; a held slot whose event the node no longer reports is freed (that
        wake ended or died); a reported wake this table never claimed (a
        dispatcher restart, or a ``/wake`` that timed out after the worker
        accepted it) is installed on a free index so it counts against its
        agent. Matching by position let one lost completion free a different
        agent's running slot.

        Two holds survive silence: a claim whose ``/wake`` is unconfirmed and
        younger than ``UNCONFIRMED_GRACE_S`` (the POST may still be in flight),
        and a completion tombstone beats a stale report naming its event.
        A node that does not answer is simply not merged.
        """
        name = str(sandbox_name or "").strip()
        if not name:
            return [], []
        with self._lock:
            if now_s is not None:
                self._prune_completed_events(float(now_s))
            node = self._nodes.get(name)
            if node is None:
                return [], []
            capacity = max(1, int(node.total_slots))
            prior = {key: s for key, s in self._held.items() if key[0] == name}
            prior_by_event = {s.event_id: key for key, s in prior.items() if s.event_id}
            installed: dict[tuple[str, int], Slot] = {}
            seen: set[str] = set()
            unknown: list[Slot] = []
            for slot in slots:
                eid = slot.event_id
                if eid and (eid in seen or eid in self._completed_events):
                    continue
                if eid:
                    seen.add(eid)
                key = prior_by_event.get(eid) if eid else None
                if key is not None:
                    held = prior[key]
                    installed[key] = Slot(
                        sandbox_name=held.sandbox_name,
                        slot_index=held.slot_index,
                        fleet=held.fleet,
                        user_id=held.user_id or slot.user_id,
                        agent_id=held.agent_id or slot.agent_id,
                        event_id=held.event_id,
                        wake_id=slot.wake_id or held.wake_id,
                        leased_at_s=held.leased_at_s,
                        expires_at_s=slot.expires_at_s,
                    )
                else:
                    unknown.append(slot)
            freed: list[Slot] = []
            for key, slot in prior.items():
                if key in installed:
                    continue
                claimed_at = self._unconfirmed.get(slot.event_id)
                if (
                    claimed_at is not None
                    and now_s is not None
                    and float(now_s) - claimed_at < UNCONFIRMED_GRACE_S
                ):
                    installed[key] = slot
                    continue
                freed.append(slot)
            taken = set(installed)
            for slot in unknown:
                index = next(
                    (i for i in range(capacity) if (name, i) not in taken), None
                )
                if index is None:
                    break
                adopted = Slot(
                    sandbox_name=name,
                    slot_index=index,
                    fleet=slot.fleet,
                    user_id=slot.user_id,
                    agent_id=slot.agent_id,
                    event_id=slot.event_id,
                    wake_id=slot.wake_id,
                    leased_at_s=slot.leased_at_s,
                    expires_at_s=slot.expires_at_s,
                )
                installed[adopted.key] = adopted
                taken.add(adopted.key)
            for slot in freed:
                self._held.pop(slot.key, None)
                if slot.event_id and self._by_event.get(slot.event_id) == slot.key:
                    self._by_event.pop(slot.event_id, None)
                self._unconfirmed.pop(slot.event_id, None)
            for key, slot in installed.items():
                self._held[key] = slot
                if slot.event_id:
                    self._by_event[slot.event_id] = key
            return list(installed.values()), freed

    def _prune_completed_events(self, now_s: float) -> None:
        cutoff = float(now_s) - self._completion_tombstone_ttl_s
        for event_id, completed_at_s in list(self._completed_events.items()):
            if completed_at_s < cutoff:
                self._completed_events.pop(event_id, None)

    # --- adopt / refresh ---------------------------------------------------

    # No wholesale ``adopt``: boot-time adopt and a periodic refresh run the
    # same per-node merge in ``hydrate.adopt_occupancy``, so the two paths
    # cannot disagree about what "occupied" means. An empty table (fresh
    # process) is just the merge with nothing prior.

    # --- introspection ----------------------------------------------------

    def held_for_agent(self, agent_id: str) -> int:
        aid = str(agent_id or "").strip()
        with self._lock:
            return sum(1 for slot in self._held.values() if slot.agent_id == aid)

    def occupied_nodes(self) -> set[str]:
        """Nodes holding at least one slot -- the ones worth probing often."""
        with self._lock:
            return {key[0] for key in self._held}

    def in_flight_by_agent(self) -> dict[str, int]:
        """Held slots per agent -- what ``reset_in_flight`` is fed after a poll."""
        with self._lock:
            counts: dict[str, int] = {}
            for slot in self._held.values():
                if slot.agent_id:
                    counts[slot.agent_id] = counts.get(slot.agent_id, 0) + 1
            return counts

    def occupancy(self, fleet: str) -> dict[str, int]:
        want = _norm_fleet(fleet)
        with self._lock:
            nodes = [n for n in self._nodes.values() if n.fleet == want and n.ready]
            names = {n.sandbox_name for n in nodes}
            held = sum(1 for key in self._held if key[0] in names)
            total = sum(max(0, n.total_slots) for n in nodes)
            return {
                "ready_nodes": len(nodes),
                "total_slots": total,
                "held_slots": held,
                "free_slots": max(0, total - held),
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "nodes": len(self._nodes),
                "held": len(self._held),
                "claims": self._claims,
                "releases": self._releases,
                "reaped": self._reaped,
                "lease_ttl_s": self.lease_ttl_s,
                "research": self.occupancy(RESEARCH_FLEET),
                "book": self.occupancy(BOOK_FLEET),
            }


def _norm_fleet(fleet: str) -> str:
    return BOOK_FLEET if str(fleet or "").strip().lower() == BOOK_FLEET else RESEARCH_FLEET


__all__ = [
    "BOOK_FLEET",
    "DEFAULT_LEASE_TTL_S",
    "RESEARCH_FLEET",
    "Claim",
    "Node",
    "Release",
    "Slot",
    "SlotTable",
    "next_free_slot",
]
