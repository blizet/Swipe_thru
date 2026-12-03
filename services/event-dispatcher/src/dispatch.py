"""Placement and wake, with nothing between memory and the sandbox.

This is the whole hot path. A NewsLiquid frame arrives, and every lookup it
needs -- which agents subscribe, their configs, their open positions, which
sandbox has a free thread -- is a dict read in this process. The only network
call before the wake is the wake.

What used to happen here, and no longer does:

* a route-cache resolve that could fall through to Supabase
* ``claim_pool_slot``, a Postgres RPC, for placement and quota
* ``_durable_agent_lifecycle_state``, a second Supabase read, for the pause fence
* the worker's own ``sandbox-bootstrap`` fetch for config and book

Four round trips became zero. What pays for it is that this process is now the
only thing that knows any of it, which is why ``hydrate.py`` exists. The
maps are held in exactly one place, and every release path is idempotent.

Every I/O boundary is injected -- ``waker``, ``auditor``, ``clock``.
Not for purity's sake: it is what lets a control-flow test drive all three work
types end to end with no sandbox, no clock and no network.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

import slots as slots_mod
from wake_envelope import build_envelope
from executors import (
    WORK_DISPATCH,
    WORK_DRAIN,
    WORK_PARK,
    ExecutorPool,
    WorkItem,
)
from slots import BOOK_FLEET, RESEARCH_FLEET, SlotTable
from state import DispatcherState, QueuedEvent
from triggers.event_identity import (
    agent_delivery_event_id,
    normalize_trigger_params,
    provider_strategy_id_from_params,
    stable_event_id,
)

logger = logging.getLogger(__name__)

#: Attempts before a queued event is abandoned. Low, because an attempt no
#: longer implies a sleep: a parked event waits for a real capacity signal
#: rather than a timer, so this bounds genuine failures (dead node, bad config)
#: and not congestion.
MAX_ATTEMPTS = 3

Waker = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
Interrupter = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]
#: ``sandbox_name -> [running wake rows]``; raises when the node cannot answer.
Prober = Callable[[str], Awaitable[list[dict[str, Any]]]]
Auditor = Callable[[dict[str, Any]], None]
#: Ask for one agent's config to be re-read. Synchronous and non-blocking:
#: it records the request and returns, so the wake path never waits on a
#: database. Injected rather than imported so this module keeps its promise
#: of no store, no httpx and no control-plane symbol on the dispatch path.
RepairRequester = Callable[[str], None]
#: Write a failed run for a wake whose worker process died under it. Given the
#: record ``_remember_accepted`` kept; spawned off the poll, never awaited
#: inline. Injected for the same reason as ``RepairRequester``.
LostWakeReporter = Callable[[dict[str, Any]], Awaitable[Any]]

#: Accepted wakes remembered for the lost-wake report. Entries leave on
#: completion or when the poll frees their slot; the cap only bounds the ones
#: that leave by another path (a quarantined node), oldest first.
ACCEPTED_WAKE_MEMORY = 4096


async def _default_waker(sandbox_name: str, envelope: dict[str, Any]) -> dict[str, Any]:
    """POST the envelope to a sandbox. Imported late on purpose."""
    from sandbox_client import deliver_wake

    return await deliver_wake(sandbox_name=sandbox_name, envelope=envelope)


def _new_attempt_id() -> str:
    """One per delivery attempt; ``event_id`` stays the logical wake."""
    return f"att-{uuid.uuid4().hex[:12]}"


async def _default_prober(sandbox_name: str) -> list[dict[str, Any]]:
    """GET a sandbox's /internal/running-wakes. Imported late on purpose."""
    from sandbox_client import running_wakes

    return await running_wakes(sandbox_name)


async def _default_interrupter(
    sandbox_name: str, agent_id: str, envelope: dict[str, Any]
) -> dict[str, Any]:
    """POST the envelope to a sandbox's /wake/interrupt."""
    from sandbox_client import interrupt

    return await interrupt(
        sandbox_name=sandbox_name, agent_id=agent_id, envelope=envelope
    )


class EventDispatcher:
    """Owns the maps, the slots and the executor pool."""

    def __init__(
        self,
        *,
        state: DispatcherState | None = None,
        slot_table: SlotTable | None = None,
        waker: Waker | None = None,
        interrupter: Interrupter | None = None,
        auditor: Auditor | None = None,
        repair: RepairRequester | None = None,
        clock: Callable[[], float] | None = None,
        pool_size: int = 16,
        prober: Prober | None = None,
        lost_wake: LostWakeReporter | None = None,
    ) -> None:
        self.state = state if state is not None else DispatcherState()
        self.slots = slot_table if slot_table is not None else SlotTable()
        # One ceiling across both fleets: running wakes are the agent's slots.
        self.state.bind_running(self.slots.held_for_agent, self.slots.in_flight_by_agent)
        self._waker = waker if waker is not None else _default_waker
        self._prober = prober if prober is not None else _default_prober
        self._interrupter = interrupter if interrupter is not None else _default_interrupter
        self._auditor = auditor
        self._repair = repair
        self._lost_wake = lost_wake
        self._clock = clock if clock is not None else time.time
        self.pool = ExecutorPool(self._execute, size=pool_size)

        self._events_received = 0
        self._unknown_triggers = 0
        #: Events for an agent the route map serves but the config map cannot.
        self._config_missing = 0
        self._dispatched = 0
        self._parked = 0
        self._dropped_paused = 0
        self._dropped_stale = 0
        self._failed = 0
        self._completions = 0
        self._completion_duplicates = 0
        #: Book reviews not forked because the agent holds nothing to review.
        self._book_skipped_empty = 0
        #: Consecutive failed occupancy probes per node — feeds mark_dead.
        self._probe_failures: dict[str, int] = {}
        #: Book reviews waiting for this agent's capacity, and ones folded into
        #: an already-running book wake.
        self._book_parked = 0
        self._book_spliced = 0
        #: Work items the executor queue evicted when full.
        self._dropped_overflow = 0
        #: /wake POSTs that timed out and were resolved by asking the node.
        self._unconfirmed = 0
        #: Slots the poll freed because a wake vanished with no completion
        #: report: a lost completion POST, or a wake that died with its node.
        self._released_by_poll = 0
        #: Who ran each accepted wake, keyed by the event id its slot is
        #: claimed under -- what a lost-wake report needs and a slot lacks.
        self._accepted_wakes: OrderedDict[str, dict[str, Any]] = OrderedDict()
        #: Freed wakes whose worker process had restarted: reported as failed
        #: runs, or skipped because the new process was still delivering.
        self._lost_wakes_reported = 0
        self._lost_wakes_skipped_delivering = 0
        #: One book delivery per agent at a time, so two research accepts can
        #: never both start a book wake for the same agent.
        self._book_locks: dict[str, asyncio.Lock] = {}
        #: Strong references: a fire-and-forget task can be garbage-collected.
        self._background: set[asyncio.Task[Any]] = set()

    # --- lifecycle --------------------------------------------------------

    def start(self) -> None:
        self.pool.start()

    async def stop(self) -> None:
        await self.pool.stop()

    def now_ms(self) -> int:
        return int(self._clock() * 1000)

    # --- intake: a frame from NewsLiquid ---------------------------------

    async def handle_trigger(
        self, params: dict[str, Any], *, wss_received_at: str = ""
    ) -> dict[str, Any]:
        """Fan one trigger out to its agents and return without waiting.

        Returns as soon as the work is queued, never when the wakes land: the
        caller is holding a WSS frame open behind this, and placement may
        legitimately wait for a slot when every agent is busy.
        """
        params = normalize_trigger_params(params)
        provider_strategy_id = provider_strategy_id_from_params(params)
        self._events_received += 1

        if not provider_strategy_id:
            return {"ok": False, "error": "missing provider_strategy_id"}

        base_event_id = stable_event_id(params, provider_strategy_id)

        agent_ids = self.state.agents_for(provider_strategy_id)
        if not agent_ids:
            self._unknown_triggers += 1
            return {"ok": False, "error": "unknown_trigger", "event_id": base_event_id}

        now_ms = self.now_ms()
        queued = 0
        for agent_id in agent_ids:
            event_id = agent_delivery_event_id(base_event_id, agent_id)
            config = self.state.config_for(agent_id)
            if config is None or not config.get("config_snapshot"):
                # The route map says serve this agent and the config map
                # cannot. This is the only place both facts are in hand: in
                # ``_deliver`` a missing config is ambiguous, because pause
                # erases the config too, and repairing there would run a
                # fleet hydrate on every ordinary pause.
                self._config_missing += 1
                if self._repair is not None:
                    self._repair(agent_id)
                logger.info(
                    "no config for routed agent=%s; repair requested", agent_id
                )
                continue
            event = QueuedEvent(
                event_id=event_id,
                base_event_id=base_event_id,
                agent_id=agent_id,
                user_id=str(config.get("user_id") or ""),
                provider_strategy_id=provider_strategy_id,
                params=params,
                wss_received_at=wss_received_at,
                enqueued_at_ms=now_ms,
            )
            # Admission is decided here, on the main thread, so the executor
            # that picks the item up already knows which of the three jobs it
            # is doing and never has to renegotiate mid-flight.
            kind = WORK_DISPATCH if self.state.try_admit(agent_id) else WORK_PARK
            self._on_evicted(
                self.pool.submit(WorkItem(kind=kind, event=event, submitted_at_ms=now_ms))
            )
            queued += 1

        return {
            "ok": True,
            "accepted": queued > 0,
            "event_id": base_event_id,
            "agents": queued,
        }

    # --- the executor handler --------------------------------------------

    async def _execute(self, item: WorkItem) -> str:
        """One work item, start to finish. Never returns mid-way.

        ``WORK_DRAIN`` and ``WORK_DISPATCH`` run the same code: a drained event
        is an event that finally got its slot, and giving it a second path
        would be two places to fix one placement bug.
        """
        if item.kind == WORK_PARK:
            return self._park(item.event)
        return await self._deliver(item.event)

    def _park(self, event: QueuedEvent) -> str:
        evicted = self.state.enqueue(event)
        self._parked += 1
        if evicted is not None:
            logger.info(
                "agent queue full — dropped oldest event_id=%s to make room for %s",
                evicted.event_id,
                event.event_id,
            )
        return "parked"

    async def _deliver(self, event: QueuedEvent) -> str:
        """Place and wake one agent's copy of one event.

        The caller already spent one of this agent's admissions via
        ``try_admit``. It is handed to the slot the moment one is claimed (the
        slot table counts it from then on); every path out of here before that
        must give it back, or the agent's concurrency leaks one slot per
        failure until it can never be woken again.
        """
        agent_id = event.agent_id
        admitted = True
        claim = None
        try:
            if not self.state.is_active(agent_id):
                self._dropped_paused += 1
                self._audit(event, state="paused_drop", error="agent not active")
                return "paused"

            config = self.state.config_for(agent_id)
            if config is None or not config.get("config_snapshot"):
                # Before ``slots.claim``, deliberately. Claiming first and
                # releasing on the envelope skip still took a real thread out
                # of the fleet for the round trip, and the wake was never
                # going to be sent.
                self._config_missing += 1
                if self._repair is not None:
                    self._repair(agent_id)
                self._audit(event, state="skipped", error="config snapshot missing")
                return "skipped"

            fleet = RESEARCH_FLEET
            claim = self.slots.claim(
                fleet=fleet,
                user_id=event.user_id,
                agent_id=agent_id,
                event_id=event.event_id,
                now_s=self._clock(),
            )
            if not claim.ok or claim.slot is None:
                # No thread anywhere. Park and let a completion wake it, rather
                # than spinning: capacity pressure is not this event's fault
                # and a retry loop would burn an executor holding nothing.
                return self._requeue(event, reason=claim.reason)
            # From here the slot is what counts against max_slots.
            self.state.handoff(agent_id)
            admitted = False

            envelope, skip = build_envelope(
                event_id=event.event_id,
                provider_strategy_id=event.provider_strategy_id,
                config=config,
                positions=self.state.positions_for(agent_id),
                params=event.params,
                wss_received_at=event.wss_received_at,
            )
            if skip or envelope is None:
                self._free_slot(event.event_id, agent_id)
                self._audit(event, state="skipped", error=skip)
                return "skipped"
            envelope["attempt_id"] = _new_attempt_id()

            sandbox_name = claim.slot.sandbox_name
            result = await self._waker(sandbox_name, envelope)

            if result.get("unconfirmed"):
                return await self._resolve_unconfirmed(
                    event, sandbox_name, error=str(result.get("error") or "")
                )

            if result.get("accepted"):
                return self._accepted(
                    event, sandbox_name, envelope=envelope, result=result
                )

            if result.get("node_full"):
                # The node is at its own cap (the table lagged what runs there).
                # Not this event's fault: back to the front, attempt not spent.
                # Probe that node now so the table adopts what it really runs;
                # otherwise it looks free and the next drain lands there again.
                self.slots.release_event(event.event_id, self._clock())
                self.state.requeue_front(event)
                self._parked += 1
                self._spawn(
                    self.refresh_occupancy(
                        self._prober, only={sandbox_name}, count_failures=False
                    )
                )
                return "node_full"

            error = str(result.get("error") or "wake refused")
            self.slots.release_event(event.event_id, self._clock())

            if result.get("dead_sandbox") or _is_dead(error):
                # The NODE is gone, not the agent. Quarantining frees every
                # slot it held, so the retry lands somewhere alive instead of
                # hammering the same corpse.
                stranded = {s.agent_id for s in self.slots.mark_dead(sandbox_name, reason=error)}
                self.state.forget_reserved_node(sandbox_name)
                outcome = self._requeue(event, reason="dead_sandbox")
                for aid in sorted(stranded | {agent_id}):
                    self._drain_until_full(aid)
                return outcome

            if result.get("paused"):
                self._dropped_paused += 1
                self._audit(event, state="paused_drop", error=error)
                return "paused"

            outcome = self._requeue(event, reason=error)
            self._drain_until_full(agent_id)
            return outcome
        except Exception as exc:  # noqa: BLE001
            self._failed += 1
            if claim is not None and claim.ok:
                self.slots.release_event(event.event_id, self._clock())
            logger.warning("deliver failed event=%s: %s", event.event_id, exc)
            return self._requeue(event, reason=str(exc)[:120])
        finally:
            # One release, on every path that did not reach a slot. Putting
            # this in ``finally`` rather than at each return is what stops a
            # new early-return being a slow capacity leak.
            if admitted:
                self.state.release(agent_id)

    def _accepted(
        self,
        event: QueuedEvent,
        sandbox_name: str,
        *,
        envelope: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
    ) -> str:
        self.slots.confirm(event.event_id)
        if envelope is not None and result is not None:
            self._remember_accepted(event.event_id, sandbox_name, envelope, result)
        self._dispatched += 1
        self._audit(event, state="accepted", sandbox_name=sandbox_name)
        # Book review rides alongside and never gates the research result.
        self._spawn(self._deliver_book(event))
        return "accepted"

    async def _resolve_unconfirmed(
        self, event: QueuedEvent, sandbox_name: str, *, error: str
    ) -> str:
        """A ``/wake`` POST timed out: ask the node instead of guessing.

        Counting a timeout as a refusal requeued events the worker had already
        accepted, which ran them twice (and billed them twice). Running there
        means accepted; absent means the POST never landed, so free and retry;
        a node that cannot answer keeps the slot, because an attempt that may
        still be running must not be replaced -- the occupancy poll frees it
        if the node never reports it.
        """
        self._unconfirmed += 1
        try:
            running = await self._prober(sandbox_name)
        except Exception as exc:  # noqa: BLE001
            self._audit(
                event,
                state="unconfirmed",
                sandbox_name=sandbox_name,
                error=f"{error}; probe failed: {exc}",
            )
            return "unconfirmed"
        ids = {str(w.get("event_id") or "") for w in running or [] if isinstance(w, dict)}
        if event.event_id in ids or self.slots.completed_recently(event.event_id):
            return self._accepted(event, sandbox_name)
        self._free_slot(event.event_id, event.agent_id)
        outcome = self._requeue(event, reason=error or "wake unconfirmed")
        self._drain_until_full(event.agent_id)
        return outcome

    def _free_slot(self, event_id: str, agent_id: str) -> None:
        self.slots.release_event(event_id, self._clock())

    def _requeue(self, event: QueuedEvent, *, reason: str) -> str:
        """Park a failed attempt, or abandon it once attempts run out."""
        event.attempts += 1
        if event.attempts >= MAX_ATTEMPTS:
            self._failed += 1
            self._audit(event, state="exhausted", error=reason)
            return "exhausted"
        self.state.requeue_front(event)
        self._parked += 1
        return "requeued"

    # --- the reserved (book) lane ----------------------------------------

    async def _deliver_book(self, event: QueuedEvent, *, admitted: bool = False) -> str:
        """Book review on the reserved fleet, inside the agent's one ceiling.

        At-most-once on purpose: a book wake may have committed an exit before
        its node died, so nothing replays it. Placement prefers the agent's
        remembered node so its warm position state stays useful, but never
        waits for it.

        Book counts against ``max_slots`` like research. A book wake already
        running for this agent takes the newer event as a splice and spends
        nothing; otherwise the review needs an admission, and without one it
        parks as the agent's single pending review, which the next freed slot
        serves ahead of parked research. One delivery per agent at a time, so
        two research accepts cannot both start a book wake.

        ``admitted`` is True when the drain already spent the admission.
        """
        agent_id = event.agent_id
        lock = self._book_locks.setdefault(agent_id, asyncio.Lock())
        async with lock:
            return await self._deliver_book_locked(event, admitted=admitted)

    async def _deliver_book_locked(self, event: QueuedEvent, *, admitted: bool) -> str:
        agent_id = event.agent_id
        book_event_id = f"{event.event_id}:book"
        claim = None
        try:
            config = self.state.config_for(agent_id)
            if config is None or not config.get("config_snapshot"):
                return "skipped"
            if not self.state.is_active(agent_id):
                return "paused"
            positions = self.state.positions_for(agent_id)
            # Nothing to review is not a review. A book wake on an empty book
            # reaches ``_empty_book_skip`` and returns in about a second having
            # spent a BOOK_FLEET slot, a sandbox slot and a billed wake to
            # decide there was nothing to decide.
            #
            # Only a book this process has actually LEARNED is empty counts. A
            # missing key means "not hydrated yet" (see ``positions_for``), and
            # the worker falls back to its own book in that case -- skipping on
            # it would starve reviews for every agent we have not heard about.
            held = positions.get("open_positions") if isinstance(positions, dict) else None
            if isinstance(held, list) and not held:
                self._book_skipped_empty += 1
                return "skipped_empty"

            envelope, skip = build_envelope(
                event_id=book_event_id,
                provider_strategy_id=event.provider_strategy_id,
                config=config,
                positions=positions,
                params=event.params,
                wss_received_at=event.wss_received_at,
            )
            if skip or envelope is None:
                return "skipped"
            envelope["wake_role"] = "book"
            envelope["attempt_id"] = _new_attempt_id()

            sandbox = self.state.reserved_for(agent_id)
            if sandbox and self.state.active_book_wake_id(agent_id):
                interrupted = await self._interrupter(sandbox, agent_id, envelope)
                if interrupted.get("interrupted"):
                    self._book_spliced += 1
                    self._audit(event, state="book_spliced", sandbox_name=sandbox)
                    return "spliced"
                # Nothing running there after all (finished, or a race) —
                # fall through to an ordinary claim.

            if not admitted:
                # No book slot or no admission: hold the review rather than
                # spend an admission research could have used.
                if not self.slots.has_free(BOOK_FLEET) or not self.state.try_admit(agent_id):
                    self.state.park_book(event)
                    self._book_parked += 1
                    return "parked"
                admitted = True

            claim = self.slots.claim(
                fleet=BOOK_FLEET,
                user_id=event.user_id,
                agent_id=agent_id,
                event_id=book_event_id,
                now_s=self._clock(),
                prefer_sandbox=sandbox,
            )
            if not claim.ok or claim.slot is None:
                # The book fleet is full: hold the review for freed capacity.
                self.state.park_book(event)
                self._book_parked += 1
                return "parked"
            self.state.handoff(agent_id)
            admitted = False

            result = await self._waker(claim.slot.sandbox_name, envelope)
            if result.get("accepted"):
                self.slots.confirm(book_event_id)
                self._remember_accepted(
                    book_event_id, claim.slot.sandbox_name, envelope, result
                )
                # Remember where it landed so the next review prefers the node
                # already holding this agent's book in memory, and cache the
                # wake id so the *next* event can interrupt instead of
                # claiming a second slot.
                self.state.put_reserved(agent_id, claim.slot.sandbox_name)
                wake_id = str(result.get("wake_id") or "")
                if wake_id:
                    self.state.put_active_book_wake_id(agent_id, wake_id)
                return "accepted"
            if result.get("unconfirmed"):
                # Keep the slot: the review may be running. The poll frees it
                # if the node never reports it; a book review is never replayed.
                self._unconfirmed += 1
                return "unconfirmed"
            self.slots.release_event(book_event_id, self._clock())
            if result.get("node_full"):
                self.state.park_book(event)
                self._book_parked += 1
                return "parked"
            self._drain_until_full(agent_id)
            return "refused"
        except Exception as exc:  # noqa: BLE001
            if claim is not None and claim.ok:
                self.slots.release_event(book_event_id, self._clock())
            logger.info("book dispatch skipped event=%s: %s", event.event_id, exc)
            return "failed"
        finally:
            if admitted:
                self.state.release(agent_id)

    # --- occupancy: what the sandboxes are really running ----------------

    async def refresh_occupancy(
        self,
        probe: Callable[[str], Awaitable[list[dict[str, Any]]]],
        *,
        probe_fail_limit: int = 3,
        only: set[str] | None = None,
        count_failures: bool = True,
    ) -> dict[str, Any]:
        """Observe every node and reconcile capacity from the answers.

        The backstop release path: a wake's slot is freed when its node no
        longer reports the wake running — finished normally or died mid-run,
        the observation cannot tell and does not need to. The worker's
        completion POST is the fast path; this poll catches crashes, lost
        POSTs and restarts. Research slots that vanish release their admission
        and drain their agent's queue; nodes that stop answering at all are
        quarantined by ``mark_dead`` after ``probe_fail_limit`` consecutive
        failed polls. Book wakes additionally reconcile the interrupt cache
        from their observed ``wake_id``.

        ``only`` limits the poll to those nodes (the frequent occupied-node
        probe). Its failures do not count toward quarantine
        (``count_failures=False``): only the full fleet poll may declare a node
        dead, so a transient blip on the fast loop cannot free slots whose
        wakes are still running.
        """
        from hydrate import adopt_occupancy

        summary = await adopt_occupancy(
            self.slots,
            probe=probe,
            now_s=self._clock(),
            lease_ttl_s=self.slots.lease_ttl_s,
            only=only,
        )

        quarantined_now: list[str] = []
        for failed in summary["failed"] if count_failures else []:
            count = self._probe_failures.get(failed, 0) + 1
            self._probe_failures[failed] = count
            if count >= max(1, int(probe_fail_limit)):
                self._quarantine_node(failed, reason=f"probe failed {count} times")
                quarantined_now.append(failed)
        answered = {s.sandbox_name for s in summary["observed"]} | (
            set(only) - set(summary["failed"]) if only is not None else set()
        )
        for name in list(self._probe_failures):
            if only is None and name not in summary["failed"]:
                self._probe_failures.pop(name, None)
            elif name in answered:
                self._probe_failures.pop(name, None)

        # A freed slot frees its agent's admission by itself (the slot table is
        # the count); all that is left is to hand the capacity on.
        if summary["freed"]:
            self._released_by_poll += len(summary["freed"])
            logger.info(
                "poll freed slots with no completion report events=%s",
                [slot.event_id for slot in summary["freed"]],
            )
        lost = self._report_lost_wakes(summary["freed"], summary.get("workers") or {})
        freed_research = [slot for slot in summary["freed"] if slot.fleet == RESEARCH_FLEET]
        for aid in sorted({slot.agent_id for slot in summary["freed"] if slot.agent_id}):
            self._drain_until_full(aid)

        observed_book_ids = {
            (slot.agent_id, slot.wake_id)
            for slot in summary["observed"]
            if slot.fleet == BOOK_FLEET and slot.wake_id
        }
        for agent_id, wake_id in self.state.active_book_wake_snapshot().items():
            if (agent_id, wake_id) not in observed_book_ids:
                self.state.clear_active_book_wake_id(agent_id, wake_id)

        return {
            "nodes": summary["nodes"],
            "observed": len(summary["observed"]),
            "freed": len(summary["freed"]),
            "research_released": len(freed_research),
            "failed": summary["failed"],
            "quarantined": len(quarantined_now),
            "lost_reported": lost,
        }

    # --- lost wakes: a run row for a wake whose process died ---------------

    def _remember_accepted(
        self,
        slot_event_id: str,
        sandbox_name: str,
        envelope: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        """Keep what a lost-wake report needs and the slot does not carry.

        Only for an accept that names the worker generation that took it, and
        a wake with a trigger: without the first a restart cannot be told
        from a finished wake, without the second the run key cannot match
        the one the worker itself would write.
        """
        generation = str(result.get("worker_generation") or "").strip()
        payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else {}
        policy = (
            envelope.get("trigger_policy")
            if isinstance(envelope.get("trigger_policy"), dict)
            else {}
        )
        # The worker's own choice of run key (worker._trigger_from_envelope).
        trigger_id = str(
            payload.get("local_trigger_id") or policy.get("trigger_id") or ""
        ).strip()
        if not generation or not trigger_id or not slot_event_id:
            return
        wake_role = str(envelope.get("wake_role") or "research")
        run_event_id = slot_event_id
        if wake_role == "book" and not run_event_id.endswith(":book"):
            # The worker persists a book run under ``<event>:book``, once.
            run_event_id = f"{run_event_id}:book"
        self._accepted_wakes[slot_event_id] = {
            "event_id": run_event_id,
            "user_id": str(envelope.get("user_id") or ""),
            "agent_id": str(envelope.get("agent_id") or ""),
            "trigger_id": trigger_id,
            "attempt_id": str(envelope.get("attempt_id") or ""),
            "kind": str(envelope.get("kind") or "trigger"),
            "source": str(envelope.get("source") or ""),
            "wake_role": wake_role,
            "sandbox_name": sandbox_name,
            "worker_generation": generation,
            "accepted_at_s": self._clock(),
        }
        self._accepted_wakes.move_to_end(slot_event_id)
        while len(self._accepted_wakes) > ACCEPTED_WAKE_MEMORY:
            self._accepted_wakes.popitem(last=False)

    def _report_lost_wakes(
        self, freed: list[Any], workers: dict[str, tuple[str, int]]
    ) -> int:
        """Report each freed wake whose worker process restarted under it.

        A slot the poll frees is a finished wake whose completion POST was
        lost, or a wake that died with its process; the slot alone cannot
        tell. The generation can: the process that accepted the wake named
        itself, and a node answering under another name has restarted. Its
        in-memory deliveries died with it and its journal does not survive a
        VM reboot, so without this report the wake leaves no run row at all.

        Skipped while the new process is delivering anything: one that kept
        its journal is re-sending the dead process's results itself, and the
        control plane keeps the first run per (trigger_id, event_id), so a
        report racing a real result could shadow it. Returns how many were
        handed to the reporter.
        """
        reported = 0
        for slot in freed:
            record = self._accepted_wakes.pop(slot.event_id, None)
            if record is None or self._lost_wake is None:
                continue
            if record.get("sandbox_name") != slot.sandbox_name:
                continue
            generation, delivering = workers.get(slot.sandbox_name, ("", 0))
            if not generation or generation == record.get("worker_generation"):
                # Same process: the wake finished and only its POST was lost.
                continue
            if delivering:
                self._lost_wakes_skipped_delivering += 1
                continue
            logger.warning(
                "wake lost to a worker restart event=%s agent=%s node=%s",
                record.get("event_id"),
                record.get("agent_id"),
                slot.sandbox_name,
            )
            try:
                self._spawn(self._lost_wake(dict(record)))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "lost-wake report not sent event=%s: %s", record.get("event_id"), exc
                )
                continue
            reported += 1
        self._lost_wakes_reported += reported
        return reported

    def handle_completion(
        self,
        *,
        event_id: str,
        agent_id: str = "",
        wake_id: str = "",
    ) -> dict[str, Any]:
        """One worker's completion report: release its claimed capacity now.

        The fast release path; the occupancy poll remains the backstop for
        crashes and lost POSTs. Idempotent on ``event_id`` (``release_event``
        refuses a slot it no longer holds, once freed by the poll or by a
        duplicate report), and the drain fires only when this call did the
        releasing — a second report must not pop a second parked event into a
        slot that was never really returned.

        Both fleets free the agent's capacity (the slot was the count) and
        drain: the pending book review first, then parked research. Book also
        clears the interrupt cache, but only when ``wake_id`` still matches the
        capped value — a splice replaces the running wake, and a stale
        completion must not evict the newer entry.
        """
        self._accepted_wakes.pop(str(event_id or "").strip(), None)
        release = self.slots.release_event(str(event_id or "").strip(), self._clock())
        if not release.released or release.slot is None:
            self._completion_duplicates += 1
            return {"released": False}
        self._completions += 1
        slot = release.slot
        aid = str(slot.agent_id or agent_id or "").strip()
        if slot.fleet == RESEARCH_FLEET:
            if aid:
                self._drain_until_full(aid)
            return {
                "released": True,
                "fleet": RESEARCH_FLEET,
                "agent_id": aid,
                "held_seconds": round(release.seconds, 3),
            }
        if aid:
            self.state.clear_active_book_wake_id(aid, wake_id)
            self._drain_until_full(aid)
        return {
            "released": True,
            "fleet": slot.fleet,
            "agent_id": aid,
        }

    def _quarantine_node(self, sandbox_name: str, *, reason: str) -> None:
        """A node that stopped answering is dead for placement purposes.

        Frees every slot it held — its wakes are not completing — and drops
        the reserved-node memories, exactly like the dead-sandbox path on a
        refused wake.
        """
        self._probe_failures.pop(sandbox_name, None)
        stranded = {s.agent_id for s in self.slots.mark_dead(sandbox_name, reason=reason)}
        self.state.forget_reserved_node(sandbox_name)
        for aid in sorted(a for a in stranded if a):
            self._drain_until_full(aid)

    def _drain_agent(self, agent_id: str) -> bool:
        """Spend one freed admission on this agent's waiting work.

        The pending book review goes first -- book gets the next free slot --
        then one parked research event. Only one per call: one freed slot can
        admit exactly one item, and submitting more would queue work whose
        admission has to fail later.
        """
        # Book goes first only when a book slot is actually free: a full book
        # fleet must never hold the agent's research back.
        if self.state.has_pending_book(agent_id) and self.slots.has_free(BOOK_FLEET):
            if not self.state.try_admit(agent_id):
                return False
            book = self.state.take_book(agent_id)
            if book is not None:
                self._spawn(self._deliver_book(book, admitted=True))
                return True
            self.state.release(agent_id)
        result = self.state.next_ready_for(agent_id, self.now_ms())
        for stale in result.expired:
            self._dropped_stale += 1
            self._audit(stale, state="expired", error="stale before capacity")
        event = result.event
        if event is None:
            return False
        if not self.state.try_admit(agent_id):
            self.state.requeue_front(event)
            return False
        self._on_evicted(
            self.pool.submit(
                WorkItem(kind=WORK_DRAIN, event=event, submitted_at_ms=self.now_ms())
            )
        )
        return True

    def _drain_until_full(self, agent_id: str) -> int:
        """Drain until the agent is at its limit or has nothing waiting."""
        drained = 0
        # Bounded: each pass spends one admission, so max_slots passes is the
        # most that can succeed.
        for _ in range(max(1, self.state.max_slots_for(agent_id)) + 1):
            if not self._drain_agent(agent_id):
                break
            drained += 1
        return drained

    def drain_waiting(self, agent_ids: list[str] | None = None) -> int:
        """Hand free capacity to every agent with waiting work.

        The periodic tick and a raised ``max_slots`` call this. Without it an
        event requeued for ``pool_full`` or ``no_nodes`` waited for its own
        agent's next completion -- which, for an agent with nothing running,
        never came before the event expired.
        """
        return sum(
            self._drain_until_full(aid)
            for aid in (agent_ids if agent_ids is not None else self.state.agents_waiting())
        )

    def _on_evicted(self, evicted: WorkItem | None) -> None:
        """The executor queue was full and dropped its oldest item.

        A dropped dispatch or drain item had spent an admission that would
        otherwise never come back.
        """
        if evicted is None:
            return
        self._dropped_overflow += 1
        if evicted.kind in (WORK_DISPATCH, WORK_DRAIN):
            self.state.release(evicted.event.agent_id)
        self._audit(evicted.event, state="dropped_overflow", error="executor queue full")

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    # --- side effects, all fire-and-forget -------------------------------

    def _audit(
        self,
        event: QueuedEvent,
        *,
        state: str,
        sandbox_name: str = "",
        error: str = "",
    ) -> None:
        """Append-only record of one dispatch decision. Never read back.

        There is no redelivery sweep behind this. It answers "why did my agent
        not trade on that" and nothing else, which is why it is allowed to fail
        silently -- a lost audit row costs an answer, not an event.
        """
        if self._auditor is None:
            return
        try:
            self._auditor(
                {
                    "event_id": event.event_id,
                    "base_event_id": event.base_event_id,
                    "agent_id": event.agent_id,
                    "user_id": event.user_id,
                    "provider_strategy_id": event.provider_strategy_id,
                    "state": state,
                    "sandbox_name": sandbox_name,
                    "error": error[:300],
                    "attempts": event.attempts,
                    "at_ms": self.now_ms(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("audit write skipped: %s", exc)

    # --- introspection ----------------------------------------------------

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "events_received": self._events_received,
            "unknown_triggers": self._unknown_triggers,
            "config_missing": self._config_missing,
            "dispatched": self._dispatched,
            "parked": self._parked,
            "dropped_paused": self._dropped_paused,
            "dropped_stale": self._dropped_stale,
            "failed": self._failed,
            "completions": self._completions,
            "completion_duplicates": self._completion_duplicates,
            "book_skipped_empty": self._book_skipped_empty,
            "book_parked": self._book_parked,
            "book_spliced": self._book_spliced,
            "dropped_overflow": self._dropped_overflow,
            "unconfirmed": self._unconfirmed,
            "released_by_poll": self._released_by_poll,
            "lost_wakes_reported": self._lost_wakes_reported,
            "lost_wakes_skipped_delivering": self._lost_wakes_skipped_delivering,
        }


def _is_dead(error: str) -> bool:
    """Whether a wake failure means the node is gone rather than busy."""
    text = str(error or "").lower()
    return any(
        token in text
        for token in (
            "not found",
            "workload-not-found",
            "workload_not_found",
            "workload unavailable",
            "currently not available",
            "terminated",
            "terminating",
            "http 404",
            "status 404",
            "sandbox not deployed",
            "not deployed",
            "destroyed",
            "deleted",
        )
    )


__all__ = ["MAX_ATTEMPTS", "EventDispatcher", "Waker"]
