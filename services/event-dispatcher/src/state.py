"""Everything the event dispatcher knows, held in one process's memory.

This replaces two stores at once: the ingestion route cache and the config
index. There is no database on the wake path -- a lookup that used to be a
network round trip is now a dict read, which is the whole reason the service
was collapsed into one.

Five of the six maps in the architecture live here:

* ``routes``    -- ``trigger id -> {agent id}``. One trigger fans out to many.
* ``configs``   -- ``agent id -> config``, including ``max_slots`` and the
                   agent_status flag the pause fence reads.
* ``positions`` -- ``agent id -> open positions``, pushed by workers as they
                   commit, close and resize. Rides the wake envelope.
* ``reserved``  -- ``agent id -> sandbox name`` for the sticky book lane.
* ``queues``    -- per-agent events waiting for one of that agent's slots.

The sixth (free slots per sandbox) is ``slots.py``, because allocation has an
ordering invariant worth stating on its own.

**Pure apart from the lock.** No I/O, no environment reads, no wall clock: the
caller passes ``now_ms`` and gets a decision back. That is deliberate. This
module encodes the admission and backpressure rules for a live trading system,
and rules that can only be observed in production are rules nobody can change
safely.

Durability is deliberately absent. A restart loses the queues and the in-flight
counters, and ``hydrate.py`` rebuilds the maps from the control plane while the
occupancy poll rebuilds the slot picture from the sandboxes themselves. Nothing
here is written anywhere, so there is no snapshot to keep consistent and no
second copy to serve stale.
"""
from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

#: Slots one agent may occupy at once when its config does not say. Per-AGENT,
#: not per-user: the user-level quota this replaced was shared across every
#: agent an account had deployed, so one busy agent could starve its siblings.
DEFAULT_MAX_SLOTS = 5

#: Queue depth per agent before the oldest is evicted. Same doctrine as the
#: worker's book queue -- the newest signal is the one worth keeping, so a full
#: queue drops from the front rather than refusing at the back.
DEFAULT_MAX_PER_AGENT = 50

#: A trading signal that has waited this long is worse than no signal: the
#: market has already moved. Checked on the way out, not on the way in, so a
#: queue that drains fast never pays for it.
DEFAULT_MAX_AGE_MS = 120_000


@dataclass
class QueuedEvent:
    """One agent's copy of one trigger, waiting for one of its slots."""

    event_id: str
    base_event_id: str
    agent_id: str
    user_id: str
    provider_strategy_id: int
    params: dict[str, Any]
    wss_received_at: str = ""
    enqueued_at_ms: int = 0
    attempts: int = 0

    def age_ms(self, now_ms: int) -> int:
        return max(0, int(now_ms) - int(self.enqueued_at_ms or 0))


@dataclass
class DrainResult:
    """What one drain attempt produced: at most one event, plus what died."""

    event: QueuedEvent | None = None
    expired: list[QueuedEvent] = field(default_factory=list)


def admits(in_flight: int, max_slots: int) -> bool:
    """Whether an agent holding ``in_flight`` slots may take one more.

    Split out as a pure function so the boundary can be asserted with literals
    rather than inferred from a populated dispatcher. ``max_slots`` of zero or
    less means the agent is configured to run nothing, which is not the same as
    unlimited -- an unset value is filled in by ``max_slots_for`` before it
    reaches here.
    """
    return int(in_flight) < int(max_slots)


class DispatcherState:
    """Single-writer, lock-guarded. Pure apart from the lock itself."""

    def __init__(
        self,
        *,
        max_per_agent: int = DEFAULT_MAX_PER_AGENT,
        max_age_ms: int = DEFAULT_MAX_AGE_MS,
        default_max_slots: int = DEFAULT_MAX_SLOTS,
    ) -> None:
        self._lock = threading.RLock()
        # provider_strategy_id -> agent ids. The key is NewsLiquid's own
        # integer strategy id, the only trigger identity a WSS frame carries
        # -- NOT our local ``trigger_id`` UUID, which names the user's trigger
        # record and survives the provider strategy being torn down and
        # re-created across a pause/resume. A set, because one agent bound
        # twice to the same strategy must wake once, not twice.
        self._agent_routes: dict[int, set[str]] = {}
        self._agent_configs: dict[str, dict[str, Any]] = {}
        self._open_positions: dict[str, dict[str, Any]] = {}
        self._book_workers: dict[str, str] = {}
        self._active_book_wake: dict[str, str] = {}
        self._agent_queues: dict[str, deque[QueuedEvent]] = {}
        # Admitted events that do not hold a slot yet. Running wakes are not
        # counted here: they are slots, and ``_running_for`` reads them from
        # the slot table, so a slot freed by completion, poll or quarantine
        # frees admission with it and there is no second counter to leak.
        self._in_flight: dict[str, int] = {}
        # One book review waiting for capacity per agent. A newer review
        # supersedes an older one: the book is reviewed as it is now.
        self._pending_book: dict[str, QueuedEvent] = {}
        self._running_for: Callable[[str], int] = lambda _aid: 0
        self._running_by_agent: Callable[[], dict[str, int]] = dict
        self._version = 0
        self._cursor = 0
        self._evicted = 0
        self._expired = 0
        self.max_per_agent = max(1, int(max_per_agent))
        self.max_age_ms = max(0, int(max_age_ms))
        self.default_max_slots = max(1, int(default_max_slots))

    # --- agent routes: provider_strategy_id -> agent ids -----------------

    def put_route(self, provider_strategy_id: int, agent_id: str) -> None:
        aid = str(agent_id or "").strip()
        pid = int(provider_strategy_id or 0)
        if not aid or not pid:
            return
        with self._lock:
            self._agent_routes.setdefault(pid, set()).add(aid)
            self._version += 1

    def drop_route(self, provider_strategy_id: int, agent_id: str) -> bool:
        aid = str(agent_id or "").strip()
        pid = int(provider_strategy_id or 0)
        with self._lock:
            agents = self._agent_routes.get(pid)
            if not agents or aid not in agents:
                return False
            agents.discard(aid)
            if not agents:
                self._agent_routes.pop(pid, None)
            self._version += 1
            return True

    def drop_provider(self, provider_strategy_id: int) -> int:
        """Drop every agent binding for one provider strategy. Returns the count.

        The provider strategy was deleted or went globally inactive, so no
        agent should wake on it. Configs are left alone -- those agents may
        still be bound to other strategies.
        """
        with self._lock:
            agents = self._agent_routes.pop(int(provider_strategy_id or 0), None)
            if agents:
                self._version += 1
            return len(agents) if agents else 0

    def _erase_agent(self, aid: str) -> int:
        """Remove one agent from every map. Returns routes dropped.

        Shared by ``drop_agent`` (deletion) and ``set_agent_status`` (pause):
        both are "this agent must cost nothing and be woken from nothing", and
        a half-removed agent is the shape that produces a wake for something
        the control plane already stopped. A provider strategy id that loses
        its last agent is dropped entirely; one still bound to sibling agents
        stays.
        """
        dropped = 0
        empty: list[int] = []
        for pid, agents in self._agent_routes.items():
            if aid in agents:
                agents.discard(aid)
                dropped += 1
            if not agents:
                empty.append(pid)
        for pid in empty:
            self._agent_routes.pop(pid, None)
        self._agent_configs.pop(aid, None)
        self._open_positions.pop(aid, None)
        self._book_workers.pop(aid, None)
        self._active_book_wake.pop(aid, None)
        self._agent_queues.pop(aid, None)
        self._pending_book.pop(aid, None)
        # Only the not-yet-placed admissions go: wakes still running keep
        # their slots, so a resumed agent cannot run max_slots on top of them.
        self._in_flight.pop(aid, None)
        return dropped

    def drop_agent(self, agent_id: str) -> int:
        """Remove one agent from every map. Returns routes dropped.

        One call rather than five, because a half-removed agent is the shape
        that produces a wake for something the control plane already deleted.
        """
        aid = str(agent_id or "").strip()
        if not aid:
            return 0
        with self._lock:
            returned = self._erase_agent(aid)
            self._version += 1
            return returned

    def replace_routes(self, routes: dict[int, set[str]] | dict[int, list[str]]) -> int:
        """Swap the whole route map atomically. Returns the binding count.

        A full replace rather than a merge: an agent whose strategy binding
        was removed must disappear, and a merge would keep waking it from a
        stale entry until something explicitly deleted it.
        """
        with self._lock:
            rebuilt: dict[int, set[str]] = {}
            for pid, agents in routes.items():
                key = int(pid or 0)
                if not key:
                    continue
                members = {str(a).strip() for a in agents if str(a or "").strip()}
                if members:
                    rebuilt[key] = members
            self._agent_routes = rebuilt
            self._version += 1
            return sum(len(v) for v in rebuilt.values())

    def agents_for(self, provider_strategy_id: int) -> list[str]:
        """Agent ids subscribed to one provider strategy, in stable order.

        Sorted rather than set-ordered so a fan-out is reproducible across
        restarts -- an arbitrary iteration order makes two runs of the same
        event place their wakes differently for no reason.
        """
        with self._lock:
            return sorted(self._agent_routes.get(int(provider_strategy_id or 0)) or ())

    @property
    def route_count(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._agent_routes.values())

    # --- agent configs: agent id -> config ------------------------------

    def put_config(self, agent_id: str, config: dict[str, Any]) -> None:
        aid = str(agent_id or "").strip()
        if not aid:
            return
        with self._lock:
            self._agent_configs[aid] = dict(config)
            self._version += 1

    def replace_configs(self, configs: dict[str, dict[str, Any]]) -> int:
        with self._lock:
            self._agent_configs = {
                str(k).strip(): dict(v)
                for k, v in configs.items()
                if str(k).strip() and isinstance(v, dict)
            }
            self._version += 1
            return len(self._agent_configs)

    def drop_config(self, agent_id: str) -> bool:
        aid = str(agent_id or "").strip()
        with self._lock:
            existed = self._agent_configs.pop(aid, None) is not None
            if existed:
                self._version += 1
            return existed

    def config_for(self, agent_id: str) -> dict[str, Any] | None:
        with self._lock:
            found = self._agent_configs.get(str(agent_id or "").strip())
            return dict(found) if found is not None else None

    def max_slots_for(self, agent_id: str) -> int:
        """This agent's concurrency, floored at one.

        A missing or unparseable value falls back to the default rather than
        to zero: zero would silently stop an agent from ever running, and a
        config that failed to carry the field is a control-plane bug, not an
        instruction to halt trading.
        """
        with self._lock:
            config = self._agent_configs.get(str(agent_id or "").strip()) or {}
        try:
            configured = int(config.get("max_slots") or 0)
        except (TypeError, ValueError):
            configured = 0
        return configured if configured > 0 else self.default_max_slots

    def set_agent_status(self, agent_id: str, agent_status: str) -> bool:
        """Apply a pause-fence push. Returns True when the agent was known.

        ``active`` is a flag flip on the config already held. Every other
        status is a pause, and a pause is a full wipe of this agent -- config,
        open positions, the parked queue and every route binding (``_erase_agent``)
        -- not a fence. Memory is the only copy of the parked queue, and a
        stale config or book would otherwise sit here until something else
        overwrote it. Resume therefore reconstructs the agent from the control
        plane's fresh upserts, with the re-created trigger's new id, rather
        than from anything this process remembered.

        That is why ``active`` cannot resurrect a wiped agent: nothing says
        the caller's idea of the config is current, and pretending it was
        would serve a book this process was told to forget.
        """
        aid = str(agent_id or "").strip()
        status = str(agent_status or "").strip() or "active"
        if not aid:
            return False
        with self._lock:
            if status == "active":
                config = self._agent_configs.get(aid)
                if config is None:
                    return False
                config["agent_status"] = "active"
                self._version += 1
                return True
            known = aid in self._agent_configs
            dropped = self._erase_agent(aid)
            if known or dropped:
                self._version += 1
            return known

    def is_active(self, agent_id: str) -> bool:
        """Fail closed: an agent with no config is not dispatchable."""
        with self._lock:
            config = self._agent_configs.get(str(agent_id or "").strip())
            if config is None:
                return False
            return str(config.get("agent_status") or "active") == "active"

    @property
    def agent_count(self) -> int:
        with self._lock:
            return len(self._agent_configs)

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    # --- open positions: agent id -> open positions ----------------------

    def put_positions(self, agent_id: str, payload: dict[str, Any]) -> bool:
        """Replace one agent's book.

        Callers must pass what they just read from the authority, never a
        locally-derived view: this map is what the wake envelope carries, so a
        wrong book here is an agent re-entering a market it already holds.
        """
        aid = str(agent_id or "").strip()
        if not aid or not isinstance(payload, dict):
            return False
        try:
            incoming_version = int(payload.get("position_version") or 0)
        except (TypeError, ValueError):
            incoming_version = 0
        with self._lock:
            current = self._open_positions.get(aid) or {}
            try:
                current_version = int(current.get("position_version") or 0)
            except (TypeError, ValueError):
                current_version = 0
            # A durable outbox can retry an older delivery after a newer book
            # already landed. It is an acknowledged no-op, never a regression.
            if current_version and (
                not incoming_version or incoming_version <= current_version
            ):
                return False
            self._open_positions[aid] = dict(payload)
            self._version += 1
            return True

    def positions_for(self, agent_id: str) -> dict[str, Any]:
        """One agent's book, or an empty dict when nothing is known.

        Empty is returned rather than ``None`` because the envelope builder
        treats a missing key and an empty book differently: the worker leaves
        its own book untouched when ``open_positions`` is absent, which is the
        correct behaviour when this process simply has not learned it yet.
        """
        with self._lock:
            found = self._open_positions.get(str(agent_id or "").strip())
            return dict(found) if found is not None else {}

    def position_version_for(self, agent_id: str) -> int:
        with self._lock:
            found = self._open_positions.get(str(agent_id or "").strip()) or {}
        try:
            return int(found.get("position_version") or 0)
        except (TypeError, ValueError):
            return 0

    # --- book workers: agent id -> sandbox name ---------------------------

    def put_reserved(self, agent_id: str, sandbox_name: str) -> None:
        aid = str(agent_id or "").strip()
        name = str(sandbox_name or "").strip()
        if not aid or not name:
            return
        with self._lock:
            self._book_workers[aid] = name
            self._version += 1

    def reserved_for(self, agent_id: str) -> str:
        with self._lock:
            return self._book_workers.get(str(agent_id or "").strip(), "")

    def forget_reserved_node(self, sandbox_name: str) -> int:
        """Drop every book-worker entry pointing at one node. Returns the count.

        Called when a node is quarantined. Without this an agent's book stays
        pinned to a sandbox that no longer exists, and every subsequent book
        wake prefers a dead target.
        """
        name = str(sandbox_name or "").strip()
        if not name:
            return 0
        with self._lock:
            stale = [aid for aid, node in self._book_workers.items() if node == name]
            for aid in stale:
                self._book_workers.pop(aid, None)
                # A wake this cache thinks is running there cannot possibly
                # still be — the node is gone. Not required for correctness
                # (a stale entry just costs one failed interrupt POST before
                # falling back), but there is no reason to pay that cost when
                # this is already known.
                self._active_book_wake.pop(aid, None)
            if stale:
                self._version += 1
            return len(stale)

    # --- active book wake: agent id -> wake id ----------------------------
    #
    # Whether *some* book wake is believed to be running for this agent right
    # now, and its id. Placement (which sandbox) stays in ``_book_workers`` above
    # — this only answers "is there anything to interrupt there." Populated
    # on every accepted book dispatch, cleared when the occupancy poll shows
    # that wake no longer running. An empty/stale entry only ever costs a
    # wasted interrupt POST that falls back to an ordinary claim (see
    # ``_deliver_book``) — it is never load-bearing for correctness, so no
    # lock ordering beyond ``self._lock`` applies.

    def put_active_book_wake_id(self, agent_id: str, wake_id: str) -> None:
        aid = str(agent_id or "").strip()
        wid = str(wake_id or "").strip()
        if not aid or not wid:
            return
        with self._lock:
            self._active_book_wake[aid] = wid

    def active_book_wake_id(self, agent_id: str) -> str:
        with self._lock:
            return self._active_book_wake.get(str(agent_id or "").strip(), "")

    def active_book_wake_snapshot(self) -> dict[str, str]:
        """A copy of the active-book-wake cache, for occupancy reconciliation."""
        with self._lock:
            return dict(self._active_book_wake)

    def clear_active_book_wake_id(self, agent_id: str, wake_id: str) -> None:
        """Clear only if ``wake_id`` still matches what's cached.

        Guards the ABA race: a completion report for a wake that already
        lost an interrupt race to a newer one must not wipe the newer one's
        live entry.
        """
        aid = str(agent_id or "").strip()
        wid = str(wake_id or "").strip()
        if not aid or not wid:
            return
        with self._lock:
            if self._active_book_wake.get(aid) == wid:
                self._active_book_wake.pop(aid, None)

    # --- agent queues: agent id -> deque of events ------------------------

    def enqueue(self, event: QueuedEvent) -> QueuedEvent | None:
        """Park one event. Returns the evicted event when the queue was full."""
        aid = str(event.agent_id or "").strip()
        if not aid:
            return None
        with self._lock:
            queue = self._agent_queues.setdefault(aid, deque())
            evicted: QueuedEvent | None = None
            if len(queue) >= self.max_per_agent:
                evicted = queue.popleft()
                self._evicted += 1
            queue.append(event)
            return evicted

    def next_ready(self, now_ms: int) -> DrainResult:
        """Pop the next dispatchable event, rotating across agents.

        Round-robin, not queue-at-a-time: an agent holding forty queued events
        would otherwise consume every slot that frees before another agent's
        single event was ever retried.

        Expired events are discarded on the way past and reported, never
        returned -- a caller that received one would have to re-implement the
        staleness check to know not to dispatch it.
        """
        with self._lock:
            expired: list[QueuedEvent] = []
            agent_ids = sorted(aid for aid, q in self._agent_queues.items() if q)
            if not agent_ids:
                return DrainResult(expired=expired)
            start = self._cursor % len(agent_ids)
            for offset in range(len(agent_ids)):
                aid = agent_ids[(start + offset) % len(agent_ids)]
                queue = self._agent_queues.get(aid)
                while queue:
                    candidate = queue.popleft()
                    if self.max_age_ms and candidate.age_ms(now_ms) > self.max_age_ms:
                        expired.append(candidate)
                        self._expired += 1
                        continue
                    # Advance past the agent just served so the next call
                    # starts at its neighbour, not at this same queue.
                    self._cursor = (start + offset + 1) % len(agent_ids)
                    return DrainResult(event=candidate, expired=expired)
            return DrainResult(expired=expired)

    def next_ready_for(self, agent_id: str, now_ms: int) -> DrainResult:
        """Pop this agent's next event only.

        The completion callback knows exactly which agent's slot just freed, so
        it drains that agent rather than rotating -- the rotation exists to
        share capacity that freed anonymously, and here it would hand this
        agent's slot to a different one.
        """
        aid = str(agent_id or "").strip()
        with self._lock:
            expired: list[QueuedEvent] = []
            queue = self._agent_queues.get(aid)
            while queue:
                candidate = queue.popleft()
                if self.max_age_ms and candidate.age_ms(now_ms) > self.max_age_ms:
                    expired.append(candidate)
                    self._expired += 1
                    continue
                return DrainResult(event=candidate, expired=expired)
            return DrainResult(expired=expired)

    def requeue_front(self, event: QueuedEvent) -> None:
        """Put an event back at the head after a dispatch attempt failed.

        Front, not back: it already waited its turn, and sending it behind
        newer events inverts the age ordering the staleness check depends on.
        """
        aid = str(event.agent_id or "").strip()
        if not aid:
            return
        with self._lock:
            self._agent_queues.setdefault(aid, deque()).appendleft(event)

    def queue_depth(self, agent_id: str) -> int:
        with self._lock:
            return len(self._agent_queues.get(str(agent_id or "").strip()) or ())

    @property
    def total_queued(self) -> int:
        with self._lock:
            return sum(len(q) for q in self._agent_queues.values())

    # --- in-flight counters: the admission gate --------------------------

    def bind_running(
        self,
        running_for: Callable[[str], int],
        running_by_agent: Callable[[], dict[str, int]],
    ) -> None:
        """Count running wakes from the slot table (``held_for_agent``).

        One ceiling across both fleets: an agent's research and book wakes
        are all slots, so ``max_slots`` bounds them together.
        """
        with self._lock:
            self._running_for = running_for
            self._running_by_agent = running_by_agent

    def try_admit(self, agent_id: str) -> bool:
        """Reserve one of this agent's slots, or refuse. Check and increment
        are one locked operation.

        Splitting them is the bug this method exists to prevent: two executors
        reading ``in_flight == max_slots - 1`` would both pass the check and
        both increment, putting the agent one over its configured concurrency.
        With the pool's atomic claim RPC gone, this counter IS the admission
        control, so the race is no longer caught anywhere downstream.

        ``in_flight`` is admitted-but-unplaced events plus every slot the agent
        holds in either fleet.
        """
        aid = str(agent_id or "").strip()
        if not aid:
            return False
        with self._lock:
            current = self._in_flight.get(aid, 0)
            if not admits(current + self._running_for(aid), self.max_slots_for(aid)):
                return False
            self._in_flight[aid] = current + 1
            return True

    def release(self, agent_id: str) -> int:
        """Give back one admission that never became a slot. Floored at zero.

        Also called by ``handoff``: once the event holds a slot, the slot table
        counts it. The floor keeps a double report from inventing capacity.
        """
        aid = str(agent_id or "").strip()
        if not aid:
            return 0
        with self._lock:
            current = self._in_flight.get(aid, 0)
            nxt = max(0, current - 1)
            if nxt:
                self._in_flight[aid] = nxt
            else:
                self._in_flight.pop(aid, None)
            return nxt

    def handoff(self, agent_id: str) -> int:
        """The admitted event now holds a slot; the slot table counts it."""
        return self.release(agent_id)

    def in_flight(self, agent_id: str) -> int:
        aid = str(agent_id or "").strip()
        with self._lock:
            return self._in_flight.get(aid, 0) + self._running_for(aid)

    def admission(self, agent_id: str) -> dict[str, Any]:
        """``max_slots`` and how much of it is in use.

        ``draining`` is true after the limit was lowered below what is still
        running: nothing new is admitted, nothing running is cancelled, and the
        lower limit is effective once ``in_flight`` falls to it.
        """
        aid = str(agent_id or "").strip()
        with self._lock:
            limit = self.max_slots_for(aid)
            used = self._in_flight.get(aid, 0) + self._running_for(aid)
            return {
                "max_slots": limit,
                "in_flight": used,
                "draining": used > limit,
                "effective_max_slots": limit if used <= limit else used,
            }

    def reset_pending(self) -> None:
        """Forget every admitted-but-unplaced event (a fresh process has none).

        Running wakes need no reset: they are whatever the occupancy poll
        installed in the slot table.
        """
        with self._lock:
            self._in_flight = {}

    # --- pending book reviews: agent id -> newest waiting review ----------

    def park_book(self, event: QueuedEvent) -> QueuedEvent | None:
        """Hold one book review until capacity frees. Returns the one replaced."""
        aid = str(event.agent_id or "").strip()
        if not aid:
            return None
        with self._lock:
            replaced = self._pending_book.get(aid)
            self._pending_book[aid] = event
            return replaced

    def take_book(self, agent_id: str) -> QueuedEvent | None:
        with self._lock:
            return self._pending_book.pop(str(agent_id or "").strip(), None)

    def has_pending_book(self, agent_id: str) -> bool:
        with self._lock:
            return str(agent_id or "").strip() in self._pending_book

    def agents_waiting(self) -> list[str]:
        """Agents holding a parked event or a pending book review, sorted."""
        with self._lock:
            waiting = {aid for aid, q in self._agent_queues.items() if q}
            waiting.update(self._pending_book)
            return sorted(waiting)

    @property
    def fleet_in_flight(self) -> int:
        with self._lock:
            return sum(self._in_flight.values()) + sum(self._running_by_agent().values())

    # --- introspection ---------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "version": self._version,
                "triggers": len(self._agent_routes),
                "route_bindings": sum(len(v) for v in self._agent_routes.values()),
                "agents_configured": len(self._agent_configs),
                "agents_with_positions": len(self._open_positions),
                "reserved_bindings": len(self._book_workers),
                "total_queued": sum(len(q) for q in self._agent_queues.values()),
                "fleet_in_flight": sum(self._in_flight.values())
                + sum(self._running_by_agent().values()),
                "pending_book": sorted(self._pending_book),
                "queued_by_agent": {
                    aid: len(q) for aid, q in self._agent_queues.items() if q
                },
                "in_flight_by_agent": _merge_counts(
                    self._in_flight, self._running_by_agent()
                ),
                # Agents whose max_slots was lowered below what still runs:
                # nothing new is admitted until in_flight falls to the limit.
                "draining": sorted(
                    aid
                    for aid, used in _merge_counts(
                        self._in_flight, self._running_by_agent()
                    ).items()
                    if used > self.max_slots_for(aid)
                ),
                "evicted_total": self._evicted,
                "expired_total": self._expired,
                "max_per_agent": self.max_per_agent,
                "max_age_ms": self.max_age_ms,
                "default_max_slots": self.default_max_slots,
            }


def _merge_counts(*counts: dict[str, int]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for one in counts:
        for key, value in one.items():
            merged[key] = merged.get(key, 0) + int(value or 0)
    return {k: v for k, v in merged.items() if v}


__all__ = [
    "DEFAULT_MAX_AGE_MS",
    "DEFAULT_MAX_PER_AGENT",
    "DEFAULT_MAX_SLOTS",
    "DispatcherState",
    "DrainResult",
    "QueuedEvent",
    "admits",
]
