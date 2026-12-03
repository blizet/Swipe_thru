"""The dispatcher's three work types, driven end to end against fakes.

Tier 3. Every I/O boundary is scripted: the waker, the auditor, the clock and
the occupancy probe are all injected, so this drives the real placement,
admission, envelope and release code with no sandbox, no network and no wall
clock.

What it is for: the path from a WSS frame to a wake used to cross five network
round trips and two services, each of which failed loudly when it broke. It now
crosses none, so the failure mode is silence -- a slot that leaks, a queue that
never drains, an agent stuck one over its limit. Those are the shapes asserted
here.
"""
from __future__ import annotations

from typing import Any

import pytest

from dispatch import EventDispatcher
from executors import WORK_DISPATCH, WORK_DRAIN, WORK_PARK
from slots import RESEARCH_FLEET, Node, SlotTable
from state import DispatcherState

T0 = 1_000.0


class FakeClock:
    """Monotonic only when a test says so. Never reads the machine clock."""

    def __init__(self, now_s: float = T0) -> None:
        self.now_s = now_s

    def __call__(self) -> float:
        return self.now_s

    def advance(self, seconds: float) -> None:
        self.now_s += seconds


class FakeWaker:
    """Records every wake and replies with a scripted verdict."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reply: dict[str, Any] = {"accepted": True}
        self.replies_by_role: dict[str, dict[str, Any]] = {}
        self.replies_by_sandbox: dict[str, dict[str, Any]] = {}

    async def __call__(self, sandbox_name: str, envelope: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((sandbox_name, envelope))
        role = str(envelope.get("wake_role") or "research")
        if sandbox_name in self.replies_by_sandbox:
            return dict(self.replies_by_sandbox[sandbox_name])
        return dict(self.replies_by_role.get(role, self.reply))

    @property
    def research(self) -> list[tuple[str, dict[str, Any]]]:
        return [c for c in self.calls if c[1].get("wake_role") != "book"]


class FakeInterrupter:
    """Records every /wake/interrupt attempt and replies with a scripted verdict."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.reply: dict[str, Any] = {"interrupted": True}

    async def __call__(
        self, sandbox_name: str, agent_id: str, envelope: dict[str, Any]
    ) -> dict[str, Any]:
        self.calls.append((sandbox_name, agent_id, envelope))
        return dict(self.reply)


class FakeProbe:
    """Scripted `/internal/running-wakes` answers per node; raise for outages."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.failures: set[str] = set()

    async def __call__(self, sandbox_name: str) -> list[dict[str, Any]]:
        if sandbox_name in self.failures:
            raise RuntimeError(f"probe failed: {sandbox_name}")
        return self.rows.get(sandbox_name, [])


def _dispatcher(
    *,
    max_slots: int = 2,
    nodes: int = 2,
    slots_each: int = 4,
    book_nodes: int = 0,
    clock: FakeClock | None = None,
    waker: FakeWaker | None = None,
    interrupter: FakeInterrupter | None = None,
    audit: list | None = None,
    lease_ttl_s: float = 300.0,
    prober: Any = None,
    pool_size: int = 4,
    lost_wake: Any = None,
) -> tuple[EventDispatcher, FakeWaker, FakeClock]:
    clock = clock or FakeClock()
    waker = waker or FakeWaker()

    state = DispatcherState()
    state.put_config(
        "a1",
        {
            "agent_id": "a1",
            "user_id": "u1",
            "max_slots": max_slots,
            "agent_status": "active",
            "config_version": 7,
            "config_snapshot": {"version": 7, "name": "A1"},
            "tool_catalog": ["find_markets"],
        },
    )
    state.put_route(42, "a1")

    table = SlotTable(lease_ttl_s=lease_ttl_s)
    fleet_nodes = [
        Node(sandbox_name=f"r{i}", fleet=RESEARCH_FLEET, total_slots=slots_each)
        for i in range(1, nodes + 1)
    ]
    fleet_nodes += [
        Node(sandbox_name=f"b{i}", fleet="book", total_slots=slots_each)
        for i in range(1, book_nodes + 1)
    ]
    table.replace_nodes(fleet_nodes)

    dispatcher = EventDispatcher(
        state=state,
        slot_table=table,
        waker=waker,
        interrupter=interrupter,
        clock=clock,
        auditor=(lambda row: audit.append(row)) if audit is not None else None,
        pool_size=pool_size,
        prober=prober,
        lost_wake=lost_wake,
    )
    return dispatcher, waker, clock


async def _settle(dispatcher: EventDispatcher) -> None:
    """Run the pool until the backlog is empty and no executor is busy."""
    import asyncio

    for _ in range(200):
        if dispatcher.pool.pending == 0 and dispatcher.pool.busy == 0:
            # One more turn, so tasks spawned by the last item can land.
            await asyncio.sleep(0)
            if dispatcher.pool.pending == 0 and dispatcher.pool.busy == 0:
                return
        await asyncio.sleep(0)


def _params(event_no: int) -> dict[str, Any]:
    """A NewsLiquid frame's params, in the vendor's own shape.

    ``strategy`` is what the provider sends; ``normalize_trigger_params`` maps
    it onto ``trigger``. Building the normalized shape here instead would test
    the dispatcher against an input it never actually receives.
    """
    return {
        "id": f"nl-{event_no}",
        "strategy": {"id": 42, "name": "T42"},
        "text": f"headline {event_no}",
    }


@pytest.mark.asyncio
async def test_leader_boot_maps_the_eight_research_and_two_book_workers() -> None:
    import hydrate
    from sandbox_client import PoolNode

    roster = [
        *[
            PoolNode(sandbox_name=f"orch-pool-r-{index:03d}", fleet="research", ready=True)
            for index in range(1, 9)
        ],
        *[
            PoolNode(sandbox_name=f"orch-pool-b-{index:03d}", fleet="book", ready=True)
            for index in range(9, 11)
        ],
    ]

    dispatcher, _, _ = _dispatcher(nodes=0)
    assert hydrate.install_nodes(dispatcher.slots, roster, slots_per_node=6) == 10
    assert [node.sandbox_name for node in dispatcher.slots.nodes_for("research")] == [
        f"orch-pool-r-{index:03d}" for index in range(1, 9)
    ]
    assert [node.sandbox_name for node in dispatcher.slots.nodes_for("book")] == [
        "orch-pool-b-009",
        "orch-pool-b-010",
    ]


@pytest.mark.asyncio
async def test_lifespan_does_not_wait_for_standby_pool_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow pool bootstrap must not make the platform restart the server."""
    import asyncio
    import importlib
    import sys

    # Several Blaxel services expose a top-level ``main`` module. The test
    # suite's shared pythonpath otherwise resolves this name to unified-mcp.
    monkeypatch.syspath_prepend("services/event-dispatcher/src")
    monkeypatch.delitem(sys.modules, "main", raising=False)
    main = importlib.import_module("main")

    class _Dispatcher:
        def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    class _Wss:
        started = False
        stopped = False

        def __init__(self, **_: object) -> None:
            return None

        def start(self) -> None:
            self.started = True

        async def stop(self) -> None:
            self.stopped = True

    boot_started = asyncio.Event()
    release_boot = asyncio.Event()

    async def _slow_boot() -> None:
        boot_started.set()
        await release_boot.wait()

    wss = _Wss()
    monkeypatch.setattr(main, "get_dispatcher", lambda: _Dispatcher())
    monkeypatch.setattr(main, "_on_boot", _slow_boot)
    monkeypatch.setattr(main, "NewsLiquidWSSPool", lambda **_: wss)
    monkeypatch.setattr(main, "_tasks", [])

    manager = main.lifespan(main.app)
    entered = asyncio.create_task(manager.__aenter__())
    await asyncio.sleep(0)

    assert entered.done() is True
    await boot_started.wait()
    assert wss.started is False

    release_boot.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert wss.started is True

    await manager.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_finish_boot_hydrates_persisted_nodes_without_warming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standby warming is a control-plane job; boot only hydrates the durable fleet."""
    import asyncio
    import importlib
    import sys

    monkeypatch.syspath_prepend("services/event-dispatcher/src")
    monkeypatch.delitem(sys.modules, "main", raising=False)
    main = importlib.import_module("main")
    dispatcher, _, _ = _dispatcher(nodes=0)

    class _Store:
        pass

    class _Wss:
        def __init__(self, **_: object) -> None:
            self.started = False

        def start(self) -> None:
            self.started = True

    def load_routes(*_: object, **__: object) -> dict[str, int]:
        return {"bindings": 1, "agents": 1, "triggers": 1}

    async def refresh_fleet() -> int:
        return dispatcher.slots.replace_nodes(
            [Node(sandbox_name="persisted-worker", fleet=RESEARCH_FLEET, total_slots=6)]
        )

    async def adopt_occupancy(*_: object, **__: object) -> dict[str, int]:
        return {"freed": 0}

    async def idle_loop() -> None:
        await asyncio.Event().wait()

    wss = _Wss()
    tasks: list[asyncio.Task[None]] = []
    monkeypatch.setattr(main, "get_dispatcher", lambda: dispatcher)
    monkeypatch.setattr("hydrate_store.get_hydrate_store", lambda require=False: _Store())
    monkeypatch.setattr(main.hydrate, "load_into", load_routes)
    monkeypatch.setattr(main, "_refresh_fleet", refresh_fleet)
    monkeypatch.setattr(main.hydrate, "adopt_occupancy", adopt_occupancy)
    monkeypatch.setattr(main, "NewsLiquidWSSPool", lambda **_: wss)
    monkeypatch.setattr(main, "_reconcile_loop", idle_loop)
    monkeypatch.setattr(main, "_occupancy_loop", idle_loop)
    monkeypatch.setattr(main, "_tasks", tasks)
    monkeypatch.setattr(main, "_boot_ready", False)

    await main._finish_boot()

    assert not hasattr(main.hydrate, "bootstrap_standby_pool")
    assert main._boot_ready is True
    assert wss.started is True
    assert dispatcher.slots.occupancy(RESEARCH_FLEET)["free_slots"] == 6

    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# --- work type 1: event -> sandbox ------------------------------------------


@pytest.mark.asyncio
async def test_an_event_with_a_free_slot_reaches_a_sandbox_with_config_and_book() -> None:
    audit: list[dict[str, Any]] = []
    dispatcher, waker, _ = _dispatcher(audit=audit)
    dispatcher.state.put_positions(
        "a1", {"open_positions": [{"position_id": "p1"}], "position_version": 3}
    )
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert len(waker.research) == 1
    sandbox_name, envelope = waker.research[0]
    assert sandbox_name == "r1"
    assert envelope["config"] == {"version": 7, "name": "A1"}
    assert envelope["state"]["open_positions"] == [{"position_id": "p1"}]
    assert envelope["payload"]["headline"] == "headline 1"
    # The sandbox is told nothing about where it runs.
    assert "pool_slot" not in envelope
    assert "sandbox_name" not in envelope
    assert [row["state"] for row in audit] == ["accepted"]


@pytest.mark.asyncio
async def test_the_wake_path_makes_no_call_other_than_the_wake() -> None:
    """The point of the consolidation, asserted as a call count."""
    dispatcher, waker, _ = _dispatcher()
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()
    assert len(waker.calls) == 1


@pytest.mark.asyncio
async def test_default_waker_uses_deliver_wake_without_billing_gates() -> None:
    import inspect

    from dispatch import EventDispatcher, _default_interrupter, _default_waker

    waker_src = inspect.getsource(_default_waker)
    assert "deliver_wake" in waker_src
    assert "sandbox_client" in waker_src
    assert "can_run_agent" not in waker_src
    assert "charge_wake" not in waker_src
    assert "_agent_status" not in waker_src

    interrupt_src = inspect.getsource(_default_interrupter)
    assert "sandbox_client" in interrupt_src
    assert "interrupt" in interrupt_src
    assert "can_run_agent" not in interrupt_src

    deliver_src = inspect.getsource(EventDispatcher._deliver)
    assert "hydrate_store" not in deliver_src
    assert "get_route_store" not in deliver_src
    assert "AgentRegistry" not in deliver_src
    assert "httpx" not in deliver_src


# --- work type 2: event -> agent queue --------------------------------------


@pytest.mark.asyncio
async def test_events_past_max_slots_park_instead_of_reaching_a_sandbox() -> None:
    """max_slots=2 means two wakes and the third waits, with no third POST."""
    dispatcher, waker, _ = _dispatcher(max_slots=2)
    dispatcher.start()
    try:
        for i in range(4):
            await dispatcher.handle_trigger(_params(i))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert len(waker.research) == 2
    assert dispatcher.state.in_flight("a1") == 2
    assert dispatcher.state.queue_depth("a1") == 2


@pytest.mark.asyncio
async def test_a_parked_event_costs_no_slot_and_no_network() -> None:
    dispatcher, waker, _ = _dispatcher(max_slots=0 or 1)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await dispatcher.handle_trigger(_params(2))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()
    assert dispatcher.slots.occupancy(RESEARCH_FLEET)["held_slots"] == 1
    assert len(waker.research) == 1


# --- work type 3: agent queue -> sandbox ------------------------------------


@pytest.mark.asyncio
async def test_an_occupancy_poll_frees_a_finished_wake_and_drains_one_parked_event() -> None:
    dispatcher, waker, clock = _dispatcher(max_slots=1)
    probe = FakeProbe()
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await dispatcher.handle_trigger(_params(2))
        await _settle(dispatcher)
        assert len(waker.research) == 1
        assert dispatcher.state.queue_depth("a1") == 1

        clock.advance(12.0)
        # The node reports the first wake is gone; it was running nothing else.
        summary = await dispatcher.refresh_occupancy(probe)
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert summary["freed"] == 1
    assert dispatcher.slots.occupancy(RESEARCH_FLEET)["free_slots"] == 8 - 1
    assert len(waker.research) == 2
    assert dispatcher.state.queue_depth("a1") == 0
    assert dispatcher.state.in_flight("a1") == 1


# --- the invariants that only memory can break ------------------------------


@pytest.mark.asyncio
async def test_a_refused_wake_gives_the_slot_and_the_counter_back() -> None:
    """A leak here is invisible: the agent just quietly stops being woken."""
    waker = FakeWaker()
    waker.reply = {"accepted": False, "error": "worker busy"}
    dispatcher, _, _ = _dispatcher(max_slots=2, waker=waker)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert dispatcher.state.in_flight("a1") == 0
    assert dispatcher.slots.occupancy(RESEARCH_FLEET)["held_slots"] == 0


@pytest.mark.asyncio
async def test_a_dead_node_is_quarantined_and_the_retry_lands_elsewhere() -> None:
    waker = FakeWaker()
    waker.replies_by_sandbox["r1"] = {"accepted": False, "dead_sandbox": True, "error": "gone"}
    dispatcher, _, _ = _dispatcher(max_slots=3, nodes=2, slots_each=1, waker=waker)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert dispatcher.slots.occupancy(RESEARCH_FLEET)["ready_nodes"] == 1
    assert [name for name, _ in waker.research] == ["r1", "r2"]
    assert dispatcher.state.in_flight("a1") == 1  # running on r2


@pytest.mark.asyncio
async def test_a_paused_agent_is_dropped_without_a_wake() -> None:
    """Pause wipes the route, so the frame is an unknown trigger, not a wake."""
    audit: list[dict[str, Any]] = []
    dispatcher, waker, _ = _dispatcher(audit=audit)
    dispatcher.state.set_agent_status("a1", "paused")
    dispatcher.start()
    try:
        result = await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert result["error"] == "unknown_trigger"
    assert waker.calls == []
    assert dispatcher.state.in_flight("a1") == 0
    assert dispatcher.state.queue_depth("a1") == 0
    assert dispatcher.stats["unknown_triggers"] == 1
    assert audit == []


@pytest.mark.asyncio
async def test_a_pause_landing_after_admission_drops_the_envelope_at_the_fence() -> None:
    """Work admitted before the wipe still dies at the fence, slot included."""
    audit: list[dict[str, Any]] = []
    dispatcher, waker, _ = _dispatcher(max_slots=1, audit=audit)
    await dispatcher.handle_trigger(_params(1))  # pool not started: work held
    assert dispatcher.state.in_flight("a1") == 1
    dispatcher.state.set_agent_status("a1", "paused")
    dispatcher.start()
    try:
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert waker.calls == []
    assert [row["state"] for row in audit] == ["paused_drop"]
    assert dispatcher.state.in_flight("a1") == 0


@pytest.mark.asyncio
async def test_a_completion_report_frees_admission_and_drains_one_parked_event() -> None:
    """The fast release path: the worker said it finished, so its slot and its
    admission are back now, and exactly one parked event gets its wake."""
    dispatcher, waker, _ = _dispatcher(max_slots=1, clock=FakeClock())
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
        awaited_event_id = waker.research[0][1]["event_id"]
        # The agent is at max_slots=1, so this second event parks.
        await dispatcher.handle_trigger(_params(2))
        await _settle(dispatcher)
        assert dispatcher.state.in_flight("a1") == 1

        result = dispatcher.handle_completion(event_id=awaited_event_id)
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert result["released"] is True
    assert result["fleet"] == RESEARCH_FLEET
    assert dispatcher.state.in_flight("a1") == 1  # the drained event re-admits
    assert len(waker.research) == 2  # exactly one parked event got a wake


@pytest.mark.asyncio
async def test_a_second_completion_report_for_the_same_wake_is_a_no_op() -> None:
    """Idempotent release: the poll may have freed the slot first, and a
    duplicate report must not drain two parked events into one real slot."""
    dispatcher, waker, _ = _dispatcher(max_slots=1)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
        event_id = waker.research[0][1]["event_id"]
        await dispatcher.handle_trigger(_params(2))
        await _settle(dispatcher)

        first = dispatcher.handle_completion(event_id=event_id)
        second = dispatcher.handle_completion(event_id=event_id)
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert first["released"] is True
    assert second["released"] is False
    assert len(waker.research) == 2


@pytest.mark.asyncio
async def test_a_book_completion_clears_the_interrupt_cache_only_on_wake_match() -> None:
    """A splice replaces the running book wake; a stale completion must not
    evict the newer wake's interrupt cache entry."""
    dispatcher, _, clock = _dispatcher(book_nodes=1)
    dispatcher.slots.claim(
        fleet="book",
        user_id="u1",
        agent_id="a1",
        event_id="e1:book",
        now_s=clock(),
    )
    dispatcher.state.put_active_book_wake_id("a1", "wake-new")

    # A stale completion naming the old wake id must not clear the newer
    # cache entry.
    stale = dispatcher.handle_completion(
        event_id="e1:book", agent_id="a1", wake_id="wake-old"
    )
    assert stale["released"] is True
    assert dispatcher.state.active_book_wake_id("a1") == "wake-new"

    # A matching wake id does clear it. State the match through a fresh
    # claim so release_event has a slot to release again.
    dispatcher.slots.claim(
        fleet="book",
        user_id="u1",
        agent_id="a1",
        event_id="e1:book",
        now_s=clock(),
    )
    match = dispatcher.handle_completion(
        event_id="e1:book", agent_id="a1", wake_id="wake-new"
    )
    assert match["released"] is True
    assert dispatcher.state.active_book_wake_id("a1") == ""


@pytest.mark.asyncio
async def test_the_same_trigger_text_twice_in_a_row_wakes_twice() -> None:
    """Intake-side dedup was removed: a repeated frame is no longer absorbed."""
    dispatcher, waker, _ = _dispatcher()
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()
    assert len(waker.research) == 2


@pytest.mark.asyncio
async def test_a_wake_that_vanishes_from_observation_frees_its_slot_and_drains() -> None:
    """The worker died or finished: either way the poll gives the thread back.

    Kept inside the 120s staleness window so the parked event is still live
    and worth sending.
    """
    dispatcher, waker, clock = _dispatcher(max_slots=1, lease_ttl_s=30.0)
    probe = FakeProbe()
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await dispatcher.handle_trigger(_params(2))
        await _settle(dispatcher)
        assert dispatcher.state.queue_depth("a1") == 1

        clock.advance(31.0)
        summary = await dispatcher.refresh_occupancy(probe)
        assert summary["freed"] == 1
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert len(waker.research) == 2
    assert dispatcher.state.queue_depth("a1") == 0


@pytest.mark.asyncio
async def test_a_slot_freed_after_the_staleness_window_drains_nothing() -> None:
    """The default config's real behaviour: a poll past 120s frees the thread,
    but the event that was waiting is older than ``max_age_ms`` and is dropped
    rather than sent. That is correct for a trading signal -- the market moved
    five minutes ago -- and it is asserted so the interaction is a decision
    rather than a surprise.
    """
    dispatcher, waker, clock = _dispatcher(max_slots=1, lease_ttl_s=300.0)
    probe = FakeProbe()
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await dispatcher.handle_trigger(_params(2))
        await _settle(dispatcher)

        clock.advance(121.0)
        summary = await dispatcher.refresh_occupancy(probe)
        assert summary["freed"] == 1
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert len(waker.research) == 1
    assert dispatcher.state.queue_depth("a1") == 0
    assert dispatcher.stats["dropped_stale"] == 1


@pytest.mark.asyncio
async def test_work_is_classified_before_an_executor_picks_it_up() -> None:
    """An executor never renegotiates admission mid-item."""
    dispatcher, _, _ = _dispatcher(max_slots=1)
    await dispatcher.handle_trigger(_params(1))
    await dispatcher.handle_trigger(_params(2))
    kinds = [item.kind for item in dispatcher.pool._pending]
    assert kinds == [WORK_DISPATCH, WORK_PARK]
    assert WORK_DRAIN in {WORK_DISPATCH, WORK_PARK, WORK_DRAIN}


@pytest.mark.asyncio
async def test_the_book_lane_remembers_the_node_it_landed_on() -> None:
    dispatcher, waker, _ = _dispatcher(book_nodes=1)
    opening_context = {
        "position_id": "p1",
        "entry_event_headline": "Iceland referendum talks collapse",
        "entry_thesis": "Negotiations have broken down.",
        "current_conviction": 0.72,
    }
    dispatcher.state.put_positions(
        "a1", {"open_positions": [opening_context], "position_version": 3}
    )
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    book_calls = [c for c in waker.calls if c[1].get("wake_role") == "book"]
    assert len(book_calls) == 1
    assert dispatcher.state.reserved_for("a1") == "b1"
    assert book_calls[0][1]["state"]["open_positions"] == [opening_context]


@pytest.mark.asyncio
async def test_a_full_book_fleet_never_delays_the_research_wake() -> None:
    dispatcher, waker, _ = _dispatcher(book_nodes=0)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert len(waker.research) == 1
    assert [c for c in waker.calls if c[1].get("wake_role") == "book"] == []


# --- interrupt-in-place instead of a second book wake ------------------------


@pytest.mark.asyncio
async def test_a_second_event_interrupts_the_running_book_wake_instead_of_claiming_again() -> None:
    """Two events close together for the same agent must not produce two
    independent book wakes: the second finds the first's cached wake_id and
    is spliced into it instead of claiming its own slot."""
    waker = FakeWaker()
    waker.replies_by_role["book"] = {"accepted": True, "wake_id": "wake-1"}
    interrupter = FakeInterrupter()
    # Four slots: two research wakes plus the one book wake they share.
    dispatcher, waker, _ = _dispatcher(
        max_slots=4, book_nodes=1, waker=waker, interrupter=interrupter
    )
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
        await dispatcher.handle_trigger(_params(2))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    book_calls = [c for c in waker.calls if c[1].get("wake_role") == "book"]
    assert len(book_calls) == 1  # only the first event ever claimed a slot
    assert len(interrupter.calls) == 1  # the second event interrupted instead
    sandbox_name, agent_id, envelope = interrupter.calls[0]
    assert sandbox_name == "b1"
    assert agent_id == "a1"
    assert envelope["wake_role"] == "book"
    assert dispatcher.state.active_book_wake_id("a1") == "wake-1"


@pytest.mark.asyncio
async def test_a_failed_interrupt_falls_back_to_an_ordinary_claim() -> None:
    """A cache entry can be stale (the wake already finished) -- the
    dispatcher must not just give up, it must dispatch normally."""
    waker = FakeWaker()
    waker.replies_by_role["book"] = {"accepted": True, "wake_id": "wake-1"}
    interrupter = FakeInterrupter()
    interrupter.reply = {"interrupted": False}
    dispatcher, waker, _ = _dispatcher(
        max_slots=4, book_nodes=1, slots_each=4, waker=waker, interrupter=interrupter
    )
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
        await dispatcher.handle_trigger(_params(2))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    book_calls = [c for c in waker.calls if c[1].get("wake_role") == "book"]
    assert len(book_calls) == 2  # the second event claimed its own slot
    assert len(interrupter.calls) == 1  # but only after trying to interrupt first


@pytest.mark.asyncio
async def test_no_cached_wake_id_never_attempts_an_interrupt() -> None:
    """The very first book wake for an agent has nothing to interrupt yet --
    this must cost zero extra round trips, not one that always fails."""
    interrupter = FakeInterrupter()
    dispatcher, waker, _ = _dispatcher(book_nodes=1, interrupter=interrupter)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert interrupter.calls == []
    assert len([c for c in waker.calls if c[1].get("wake_role") == "book"]) == 1


# --- book-wake occupancy -------------------------------------------------


@pytest.mark.asyncio
async def test_occupancy_poll_frees_book_slots_and_clears_the_cache() -> None:
    """A vanished book wake releases its slot AND drops its interrupt cache."""
    dispatcher, _, clock = _dispatcher(book_nodes=1)
    claim = dispatcher.slots.claim(
        fleet="book", user_id="u1", agent_id="a1", event_id="e1:book", now_s=clock()
    )
    assert claim.ok
    dispatcher.slots.confirm("e1:book")  # the worker accepted it
    dispatcher.state.put_active_book_wake_id("a1", "wake-1")
    probe = FakeProbe()
    probe.rows["b1"] = [
        {"event_id": "e1:book", "agent_id": "a1", "user_id": "u1", "wake_id": "wake-1"}
    ]

    held = await dispatcher.refresh_occupancy(probe)
    assert held["freed"] == 0
    assert dispatcher.state.active_book_wake_id("a1") == "wake-1"

    probe.rows["b1"] = []
    freed = await dispatcher.refresh_occupancy(probe)
    assert freed["freed"] == 1
    assert dispatcher.state.active_book_wake_id("a1") == ""

    # The slot is free again.
    reclaim = dispatcher.slots.claim(
        fleet="book", user_id="u1", agent_id="a2", event_id="e2:book", now_s=clock()
    )
    assert reclaim.ok


@pytest.mark.asyncio
async def test_book_slots_count_against_the_same_max_slots_as_research() -> None:
    """One ceiling across both fleets: an agent holding a research slot and a
    book slot at max_slots=2 is full, and the book slot coming back frees
    exactly one admission."""
    dispatcher, _, clock = _dispatcher(book_nodes=1, max_slots=2)
    for fleet, event_id in (("research", "e1"), ("book", "e1:book")):
        assert dispatcher.slots.claim(
            fleet=fleet, user_id="u1", agent_id="a1", event_id=event_id, now_s=clock()
        ).ok
        dispatcher.slots.confirm(event_id)
    assert dispatcher.state.in_flight("a1") == 2
    assert dispatcher.state.try_admit("a1") is False
    probe = FakeProbe()
    probe.rows["r1"] = [{"event_id": "e1", "agent_id": "a1", "user_id": "u1"}]

    summary = await dispatcher.refresh_occupancy(probe)

    assert summary["freed"] == 1  # the book slot came back
    assert dispatcher.state.in_flight("a1") == 1
    assert dispatcher.state.try_admit("a1") is True


@pytest.mark.asyncio
async def test_occupancy_poll_keeps_an_observed_book_wake_in_the_cache() -> None:
    """An interrupt cache entry must not be wiped while its wake is still
    observed running — only observation clears it."""
    dispatcher, _, clock = _dispatcher(book_nodes=1)
    dispatcher.slots.claim(
        fleet="book", user_id="u1", agent_id="a1", event_id="e1:book", now_s=clock()
    )
    dispatcher.state.put_active_book_wake_id("a1", "wake-2")  # a newer wake
    probe = FakeProbe()
    probe.rows["b1"] = [
        {"event_id": "e1:book", "agent_id": "a1", "user_id": "u1", "wake_id": "wake-2"}
    ]

    summary = await dispatcher.refresh_occupancy(probe)

    assert summary["freed"] == 0
    assert dispatcher.state.active_book_wake_id("a1") == "wake-2"  # cache untouched


@pytest.mark.asyncio
async def test_a_node_that_stops_answering_is_quarantined_after_repeated_failures() -> None:
    """Poll failures must not erase live occupancy; enough of them means the
    node is dead and its slots are lies."""
    dispatcher, waker, _ = _dispatcher(max_slots=1, nodes=1, slots_each=1)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
        assert dispatcher.slots.occupancy(RESEARCH_FLEET)["held_slots"] == 1
    finally:
        await dispatcher.stop()

    probe = FakeProbe()
    probe.failures.add("r1")
    for attempt in range(1, 4):
        summary = await dispatcher.refresh_occupancy(probe, probe_fail_limit=3)
        if attempt < 3:
            # Silence kept the booking: the wake may still be running.
            assert summary["quarantined"] == 0
            assert dispatcher.slots.occupancy(RESEARCH_FLEET)["held_slots"] == 1

    assert summary["quarantined"] == 1
    assert dispatcher.slots.occupancy(RESEARCH_FLEET)["ready_nodes"] == 0
    assert dispatcher.state.in_flight("a1") == 0


class _SnapshotRoute:
    """One enabled route row. Route rows carry no config snapshot — that is
    the whole point of the regression below."""

    def __init__(self, agent_id: str, provider_strategy_id: int, user_id: str = "u1") -> None:
        self.agent_id = agent_id
        self.user_id = user_id
        self.provider_strategy_id = provider_strategy_id
        self.enabled = True

    def to_cache_entry(self) -> dict[str, object]:
        return {
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "provider_strategy_id": self.provider_strategy_id,
            "config_version": 7,
        }


class _SnapshotStore:
    def __init__(self, routes: list[_SnapshotRoute]) -> None:
        self._routes = routes

    def list_enabled_routes(self) -> list[_SnapshotRoute]:
        return list(self._routes)


class _HydrateRecord:
    def __init__(
        self,
        *,
        snapshot: dict[str, object] | None,
        book_ok: bool,
        open_positions: list[dict[str, object]] | None = None,
        config_version: int = 3,
        agent_status: str = "active",
        config_read_ok: bool = True,
    ) -> None:
        self.config_snapshot = snapshot
        self.book_ok = book_ok
        self.config_read_ok = config_read_ok
        self.open_positions = open_positions
        self.config_version = config_version
        self.agent_status_epoch = config_version
        self.agent_status = agent_status
        self.max_slots = 2
        self.tool_catalog = ["find_markets"]


class _RecordStore:
    def __init__(
        self,
        routes: list[_SnapshotRoute],
        records: dict[str, _HydrateRecord],
    ) -> None:
        self._routes = routes
        self.records = records

    def list_enabled_routes(self) -> list[_SnapshotRoute]:
        return list(self._routes)

    def load_agent_records(self, agent_ids: list[str]) -> dict[str, _HydrateRecord]:
        return {aid: self.records[aid] for aid in agent_ids if aid in self.records}


def test_reconcile_must_not_blank_a_pushed_config_snapshot() -> None:
    """Regression: a pushed snapshot survived at most one reconcile tick.

    ``load_into`` replaces the config map wholesale from route rows, which
    carry no snapshot, and it runs every ROUTE_RECONCILE_SECONDS. So the
    control plane's pushed bundle was overwritten with {} within seconds.
    Downstream that is a dead wake, not a degraded one: ``build_envelope``
    omits ``config`` when the snapshot is empty and the worker dies on
    "sandbox config snapshot missing".
    """
    import hydrate
    from state import DispatcherState

    state = DispatcherState()
    pushed = {"agent_id": "a1", "name": "Oxion", "version": 42}
    state.put_config("a1", hydrate.config_entry(_SnapshotRoute("a1", 2774), snapshot=pushed))
    assert state.config_for("a1")["config_snapshot"] == pushed

    summary = hydrate.load_into(state, store=_SnapshotStore([_SnapshotRoute("a1", 2774)]))

    assert state.config_for("a1")["config_snapshot"] == pushed
    assert summary["snapshots_carried"] == 1
    assert summary["snapshots_loaded"] == 0


def test_cold_start_loads_the_snapshot_no_push_ever_delivered() -> None:
    """A restart drops the map, and no push replays — so boot must fetch it."""
    import hydrate
    from state import DispatcherState

    state = DispatcherState()
    fetched = {"agent_id": "a1", "name": "Oxion", "version": 9}
    calls: list[tuple[str, str]] = []

    def loader(user_id: str, agent_id: str) -> dict[str, object]:
        calls.append((user_id, agent_id))
        return fetched

    summary = hydrate.load_into(
        state,
        store=_SnapshotStore([_SnapshotRoute("a1", 2774, user_id="u9")]),
        snapshot_loader=loader,
    )

    assert state.config_for("a1")["config_snapshot"] == fetched
    assert summary["snapshots_loaded"] == 1
    assert calls == [("u9", "a1")]
    # A loader that cannot answer must leave the agent unconfigured rather
    # than crash the reconcile tick that every other agent shares.
    state2 = DispatcherState()

    def broken(user_id: str, agent_id: str) -> dict[str, object]:
        raise RuntimeError("registry down")

    summary2 = hydrate.load_into(
        state2, store=_SnapshotStore([_SnapshotRoute("a1", 2774)]), snapshot_loader=broken
    )
    assert state2.config_for("a1") is None
    assert summary2["snapshots_loaded"] == 0
    assert summary2["agents_missing_config"] == 1


@pytest.mark.asyncio
async def test_a_config_less_agent_never_reaches_a_sandbox() -> None:
    """Requirement 1, as a call count: no config, no wake, no slot spent.

    Before this, a missing ``config_snapshot`` was not a skip -- the envelope
    just omitted the ``config`` key. The dispatcher claimed a fleet thread,
    POSTed the wake, counted it as accepted, and the worker refused it. One
    broken agent could hold slots at the cost of one wake per event.
    """
    dispatcher, waker, _ = _dispatcher()
    repaired: list[str] = []
    dispatcher._repair = repaired.append
    # The route stays; only the snapshot goes. That is exactly the shape a
    # failed config read leaves behind, and it is the shape that used to wake.
    dispatcher.state.put_config(
        "a1",
        {"agent_id": "a1", "user_id": "u1", "max_slots": 2, "agent_status": "active"},
    )
    free_before = dispatcher.slots.occupancy(RESEARCH_FLEET)["free_slots"]
    dispatcher.start()

    await dispatcher.handle_trigger(_params(1))
    await _settle(dispatcher)

    assert waker.calls == [], "a config-less agent must not be woken"
    assert dispatcher.slots.occupancy(RESEARCH_FLEET)["free_slots"] == free_before, (
        "refusing must not cost a fleet thread"
    )
    assert repaired == ["a1"], "the miss must ask for exactly one repair"
    assert dispatcher.stats["config_missing"] == 1
    await dispatcher.stop()


@pytest.mark.asyncio
async def test_a_healthy_fan_out_asks_for_no_repair() -> None:
    """The repair path must be invisible to a working agent."""
    dispatcher, waker, _ = _dispatcher()
    repaired: list[str] = []
    dispatcher._repair = repaired.append
    dispatcher.start()

    await dispatcher.handle_trigger(_params(1))
    await _settle(dispatcher)

    assert len(waker.calls) == 1
    assert repaired == []
    assert dispatcher.stats["config_missing"] == 0
    await dispatcher.stop()


def test_build_envelope_refuses_a_missing_snapshot() -> None:
    """The second gate, behind the dispatch-path one."""
    from wake_envelope import build_envelope

    base = {
        "agent_id": "a1",
        "user_id": "u1",
        "agent_status": "active",
        "config_snapshot": {"version": 7, "name": "A1"},
    }
    envelope, skip = build_envelope(
        event_id="e1", provider_strategy_id=42, config=base, positions={},
        params={"text": "x"},
    )
    assert skip == "" and envelope is not None
    assert envelope["config"] == {"version": 7, "name": "A1"}

    for empty in ({}, None):
        envelope, skip = build_envelope(
            event_id="e1",
            provider_strategy_id=42,
            config={**base, "config_snapshot": empty},
            positions={},
            params={"text": "x"},
        )
        assert envelope is None
        assert skip == "config snapshot missing"


def test_an_unreadable_book_never_makes_an_agent_unservable() -> None:
    """Config alone decides servability. The book decides what rides along.

    This asserted the opposite: an agent with a real snapshot and a failed
    book read was dropped. Because the book read failed fleet-wide, that rule
    turned one bad ``agent_markets`` GET into zero routes for everybody --
    the dispatcher reported ready and answered ``unknown_trigger`` to every
    frame while ten healthy sandboxes sat idle.
    """
    import hydrate
    from state import DispatcherState

    state = DispatcherState()
    store = _RecordStore(
        [_SnapshotRoute("a1", 2774), _SnapshotRoute("a2", 2774), _SnapshotRoute("a3", 2774)],
        {
            "a1": _HydrateRecord(
                snapshot={"agent_id": "a1", "name": "A1"},
                book_ok=True,
                open_positions=[{"position_id": "p1"}],
            ),
            # Snapshot is fine, book unknown: servable, but nothing is claimed
            # about its markets.
            "a2": _HydrateRecord(snapshot={"agent_id": "a2", "name": "A2"}, book_ok=False),
            # No snapshot at all: genuinely unservable.
            "a3": _HydrateRecord(snapshot=None, book_ok=True, open_positions=[]),
        },
    )
    summary = hydrate.load_into(state, store=store, cold=True)

    assert state.config_for("a1")["config_snapshot"] == {"agent_id": "a1", "name": "A1"}
    assert state.positions_for("a1")["open_positions"] == [{"position_id": "p1"}]

    assert state.config_for("a2") is not None, "an unread book is not a broken agent"
    assert state.positions_for("a2") == {}, (
        "an unread book must stay unknown, never be claimed flat"
    )

    assert state.config_for("a3") is None
    assert summary["agents_missing_config"] == 1
    assert summary["agents_unreadable"] == 0
    assert summary["read_ok"] is True

    # And the route binding survives for the agent we cannot configure, so
    # the miss is observable at handle_trigger instead of vanishing into
    # unknown_trigger.
    assert state.agents_for(2774) == ["a1", "a2", "a3"]


def test_an_unreadable_config_is_not_reported_as_a_missing_one() -> None:
    """The distinction the pause report depends on."""
    import hydrate
    from state import DispatcherState

    state = DispatcherState()
    store = _RecordStore(
        [_SnapshotRoute("a1", 2774)],
        {"a1": _HydrateRecord(snapshot=None, book_ok=True, config_read_ok=False)},
    )
    summary = hydrate.load_into(state, store=store, cold=True)

    assert state.config_for("a1") is None
    assert summary["agents_missing_config"] == 0
    assert summary["agents_unreadable"] == 1
    assert summary["read_ok"] is False


def test_reconcile_carries_a_known_snapshot_across_a_partial_read() -> None:
    import hydrate
    from state import DispatcherState

    state = DispatcherState()
    good = _RecordStore(
        [_SnapshotRoute("a1", 2774)],
        {
            "a1": _HydrateRecord(
                snapshot={"agent_id": "a1", "name": "A1", "version": 4},
                book_ok=True,
                open_positions=[],
            )
        },
    )
    hydrate.load_into(state, store=good, cold=True)
    assert state.config_for("a1")["config_snapshot"]["name"] == "A1"

    partial = _RecordStore(
        [_SnapshotRoute("a1", 2774)],
        {"a1": _HydrateRecord(snapshot=None, book_ok=False)},
    )
    summary = hydrate.load_into(state, store=partial, cold=False)
    assert state.config_for("a1")["config_snapshot"]["name"] == "A1"
    assert summary["snapshots_carried"] >= 1


def test_sandbox_client_is_http_only() -> None:
    import inspect

    import sandbox_client

    src = inspect.getsource(sandbox_client)
    assert "/wake" in src
    assert "/wake/interrupt" in src
    assert "/internal/running-wakes" in src
    assert "from billing" not in src
    assert "from agents" not in src
    assert "from fleet" not in src
    assert "AgentRegistry" not in src


def test_a_hosted_replica_counts_as_blaxel_configured() -> None:
    """Regression: the hosted gate required env the platform strips.

    Blaxel reserves the ``BL_`` namespace and removes it from a hosted
    replica, so ``BL_WORKSPACE`` + ``BL_API_KEY`` can only ever be absent
    there. Requiring them made every wake return "blaxel not configured",
    every occupancy probe return empty, and the fleet listing return zero
    nodes -- with the dispatcher still reporting ready. blaxel.toml sets both
    names below for exactly this reason.
    """
    import os

    import sandbox_client

    keys = ("BLAXEL_WAKE_ENABLED", "CONDUENCE_ENV", "BL_WORKSPACE", "BL_API_KEY")
    saved = {k: os.environ.get(k) for k in keys}
    try:
        for k in keys:
            os.environ.pop(k, None)
        assert sandbox_client._blaxel_configured() is False

        os.environ["BLAXEL_WAKE_ENABLED"] = "1"
        assert sandbox_client._blaxel_configured() is True, (
            "blaxel.toml sets BLAXEL_WAKE_ENABLED=1 to declare the SDK authenticated"
        )

        del os.environ["BLAXEL_WAKE_ENABLED"]
        os.environ["CONDUENCE_ENV"] = "production"
        assert sandbox_client._blaxel_configured() is True, (
            "blaxel.toml sets CONDUENCE_ENV=production on every hosted deploy"
        )
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_the_roster_admits_exactly_the_fleet_env_asks_for() -> None:
    """Name filter plus size bound. The bound is what replaced ``draining``.

    A sandbox above SANDBOX_POOL_SIZE is absent from the desired set, so it
    is never installed and takes no new wakes -- the drain the dropped
    ``sandbox_pool.state`` column used to express, in env instead of a row.
    The dispatcher's map must agree name-for-name with the provisioner's
    the ops provisioner's desired names.
    """
    import os

    import sandbox_client

    keys = ("SANDBOX_POOL_SIZE", "SANDBOX_BOOK_POOL_SIZE", "SANDBOX_POOL_NAME_PREFIX")
    saved = {k: os.environ.get(k) for k in keys}
    try:
        os.environ["SANDBOX_POOL_SIZE"] = "8"
        os.environ["SANDBOX_BOOK_POOL_SIZE"] = "2"
        os.environ.pop("SANDBOX_POOL_NAME_PREFIX", None)
        names = sandbox_client.desired_pool_names()
        assert names["orch-pool-r-001"] == "research"
        assert names["orch-pool-r-008"] == "research"
        assert names["orch-pool-b-009"] == "book"
        assert names["orch-pool-b-010"] == "book"
        assert len(names) == 10
        assert "orch-pool-r-009" not in names
        assert "some-user-sandbox" not in names

        # Shrink the fleet: the retired node leaves the desired set at once.
        os.environ["SANDBOX_POOL_SIZE"] = "6"
        shrunk = sandbox_client.desired_pool_names()
        assert "orch-pool-r-008" not in shrunk, (
            "a node above SANDBOX_POOL_SIZE must stop being placed on"
        )
        assert "orch-pool-r-006" in shrunk
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_an_empty_roster_must_not_zero_a_live_fleet() -> None:
    """Regression: one empty listing set fleet capacity to zero, permanently.

    ``install_nodes`` replaces the node list wholesale, so an empty answer
    zeroed capacity and nothing put it back: every event parked, nothing
    dispatched, and the only symptom was ``occupancy refresh nodes=0`` while
    ten healthy VMs sat idle. Worse, a dropped node takes its in-flight leases
    with it, so the wakes it was running leak their agents' admission.
    """
    import hydrate
    from sandbox_client import PoolNode
    from slots import SlotTable

    rows = [PoolNode(sandbox_name="orch-pool-r-001", fleet="research", ready=True)]
    table = SlotTable(lease_ttl_s=300.0)
    assert hydrate.install_nodes(table, rows, slots_per_node=6) == 1

    # The listing goes empty underneath a live fleet: keep what is known.
    assert hydrate.install_nodes(table, [], slots_per_node=6) == 1
    assert [n.sandbox_name for n in table.nodes_for("research")] == ["orch-pool-r-001"]

    # An empty listing onto an empty table is still a no-op, not an error, so
    # a genuine cold start before the fleet is provisioned stays quiet.
    assert hydrate.install_nodes(SlotTable(lease_ttl_s=300.0), [], slots_per_node=6) == 0

    # A non-empty listing is still authoritative: a retired node disappears.
    assert hydrate.install_nodes(table, rows[:1], slots_per_node=6) == 1


# ---------------------------------------------------------------------------
# The reserved lane must not be spent reviewing a book that holds nothing
# ---------------------------------------------------------------------------


def _book_wakes(waker: FakeWaker) -> list[tuple[str, dict[str, Any]]]:
    return [c for c in waker.calls if c[1].get("wake_role") == "book"]


@pytest.mark.asyncio
async def test_no_book_wake_is_forked_for_an_agent_holding_nothing() -> None:
    """A book review of an empty book is a billed wake that decides nothing.

    It reaches ``_empty_book_skip`` and returns in about a second, having
    spent a BOOK_FLEET slot and a sandbox slot on the way. Production traces
    had 13 of 34 book wakes ending this way.
    """
    dispatcher, waker, _ = _dispatcher(book_nodes=1)
    dispatcher.state.put_positions(
        "a1", {"open_positions": [], "position_version": 3}
    )
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert len(waker.research) == 1, "the research lane is untouched"
    assert _book_wakes(waker) == []
    assert dispatcher.stats["book_skipped_empty"] == 1


@pytest.mark.asyncio
async def test_a_book_wake_is_still_forked_when_the_book_is_unknown() -> None:
    """An unhydrated agent is not an agent with nothing to review.

    ``positions_for`` returns ``{}`` both for "holds nothing" and for "this
    process has not learned the book yet". Only the first may skip — the
    worker falls back to its own book in the second, and skipping on it would
    starve reviews for every agent the dispatcher has not heard about.
    """
    dispatcher, waker, _ = _dispatcher(book_nodes=1)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert len(_book_wakes(waker)) == 1
    assert dispatcher.stats["book_skipped_empty"] == 0


@pytest.mark.asyncio
async def test_a_book_wake_is_forked_when_the_agent_holds_something() -> None:
    dispatcher, waker, _ = _dispatcher(book_nodes=1)
    dispatcher.state.put_positions(
        "a1", {"open_positions": [{"position_id": "p1"}], "position_version": 3}
    )
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert len(_book_wakes(waker)) == 1
    assert dispatcher.stats["book_skipped_empty"] == 0


# --- one ceiling, lost answers, leaks ---------------------------------------


@pytest.mark.asyncio
async def test_a_freed_slot_serves_the_parked_book_review_before_parked_research() -> None:
    """Book gets the next free slot: at max_slots=1 the research wake's book
    review parks, and when research finishes the review runs before the
    research event parked behind it."""
    waker = FakeWaker()
    dispatcher, waker, _ = _dispatcher(max_slots=1, book_nodes=1, waker=waker)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
        await dispatcher.handle_trigger(_params(2))
        await _settle(dispatcher)
        assert dispatcher.state.has_pending_book("a1")
        first = waker.research[0][1]["event_id"]

        dispatcher.handle_completion(event_id=first)
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    roles = [c[1].get("wake_role") or "research" for c in waker.calls]
    assert roles == ["research", "book"]
    assert dispatcher.state.queue_depth("a1") == 1  # research still waits its turn
    assert dispatcher.state.in_flight("a1") == 1


@pytest.mark.asyncio
async def test_a_wake_timeout_requeued_an_event_the_worker_was_running() -> None:
    """A timed-out /wake counted as a refusal and was requeued, so a wake the
    worker had accepted ran twice and billed twice. The node is asked first."""
    sent: list[str] = []

    async def waker(sandbox_name: str, envelope: dict[str, Any]) -> dict[str, Any]:
        sent.append(envelope["event_id"])
        return {"accepted": False, "unconfirmed": True, "error": "wake timed out"}

    async def prober(sandbox_name: str) -> list[dict[str, Any]]:
        return [{"event_id": eid, "agent_id": "a1"} for eid in sent]

    dispatcher, _, _ = _dispatcher(max_slots=2, waker=waker, prober=prober)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert len(sent) == 1
    assert dispatcher.stats["dispatched"] == 1
    assert dispatcher.state.queue_depth("a1") == 0
    assert dispatcher.state.in_flight("a1") == 1


@pytest.mark.asyncio
async def test_an_executor_queue_overflow_leaked_the_dropped_items_admission() -> None:
    """A full executor queue dropped its oldest item; a dispatch item had
    already spent an admission, which then never came back."""
    dispatcher, _, _ = _dispatcher(max_slots=5)
    dispatcher.pool._max_pending = 1  # pool not started: items stay queued
    await dispatcher.handle_trigger(_params(1))
    await dispatcher.handle_trigger(_params(2))

    assert dispatcher.stats["dropped_overflow"] == 1
    assert dispatcher.state.in_flight("a1") == 1  # only the surviving item


@pytest.mark.asyncio
async def test_an_event_parked_with_nothing_running_waited_for_a_completion_that_never_came() -> None:
    """``no_nodes`` requeues the event, and only that agent's next completion
    drained it -- for an agent with nothing running, never. The drain tick does."""
    dispatcher, waker, _ = _dispatcher(nodes=0)
    dispatcher.start()
    try:
        await dispatcher.handle_trigger(_params(1))
        await _settle(dispatcher)
        assert dispatcher.state.queue_depth("a1") == 1
        dispatcher.slots.replace_nodes([Node(sandbox_name="r1", total_slots=2)])

        assert dispatcher.drain_waiting() == 1
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert [name for name, _ in waker.research] == ["r1"]


def test_a_config_edit_push_blanked_user_id_and_tool_catalog() -> None:
    """The agent-edit push omits user_id and tool_catalog; replacing the entry
    wholesale blanked them and the worker refused every wake until reconcile."""
    import hydrate

    held = hydrate.config_entry(
        {
            "agent_id": "a1",
            "user_id": "u1",
            "max_slots": 6,
            "tool_catalog": ["find_markets"],
            "config_snapshot": {"version": 3},
        }
    )
    merged = hydrate.merged_config_entry(held, {"agent_id": "a1", "max_slots": 2})

    assert merged["user_id"] == "u1"
    assert merged["tool_catalog"] == ["find_markets"]
    assert merged["config_snapshot"] == {"version": 3}
    assert merged["max_slots"] == 2


@pytest.mark.asyncio
async def test_a_vanished_wake_held_its_slot_until_the_five_minute_fleet_poll() -> None:
    """Only the 300 s fleet poll reconciled slots. The frequent probe of
    occupied nodes frees a vanished wake now, asks no idle node, and -- being
    frequent -- never quarantines a node on its own failures."""
    dispatcher, _, clock = _dispatcher(nodes=2)
    assert dispatcher.slots.claim(
        fleet="research", user_id="u1", agent_id="a1", event_id="e1", now_s=clock()
    ).ok
    dispatcher.slots.confirm("e1")
    probe = FakeProbe()
    asked: list[str] = []

    async def recording(sandbox_name: str) -> list[dict[str, Any]]:
        asked.append(sandbox_name)
        return await probe(sandbox_name)

    summary = await dispatcher.refresh_occupancy(
        recording, only=dispatcher.slots.occupied_nodes(), count_failures=False
    )
    assert asked == ["r1"]
    assert summary["freed"] == 1

    assert dispatcher.slots.claim(
        fleet="research", user_id="u1", agent_id="a1", event_id="e2", now_s=clock()
    ).ok
    probe.failures.update({"r1", "r2"})
    for _ in range(5):
        await dispatcher.refresh_occupancy(
            probe, only=dispatcher.slots.occupied_nodes(), count_failures=False
        )
    assert dispatcher.slots.occupancy(RESEARCH_FLEET)["ready_nodes"] == 2


@pytest.mark.asyncio
async def test_a_wake_lost_to_a_worker_restart_left_no_run_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The poll freed the slot of a wake whose worker process had died (the
    stall watchdog's ``os._exit``) and nothing else happened: the journal died
    with the VM, so the wake left no run row. A node now answering under a
    new worker generation gets its lost wake reported as a failed run. A wake
    whose accepting process still answers (only its completion POST was lost)
    is not, nor is one on a node still delivering results, which could be
    that very wake's real run."""
    import sandbox_client
    from control_plane import interrupted_run_payload

    answers = {
        "r1": {"running": [], "delivering": 0, "worker_generation": "gen-r1-new"},
        "r2": {"running": [], "delivering": 0, "worker_generation": "gen-r2"},
        "r3": {"running": [], "delivering": 1, "worker_generation": "gen-r3-new"},
    }

    async def sandbox_call(sandbox_name: str, path: str, *, method: str, **_kw: Any):
        assert (path, method) == ("/internal/running-wakes", "GET")
        return 200, answers[sandbox_name]

    monkeypatch.setattr(sandbox_client, "_blaxel_configured", lambda: True)
    monkeypatch.setattr(sandbox_client, "_sandbox_call", sandbox_call)
    reported: list[dict[str, Any]] = []

    async def lost_wake(record: dict[str, Any]) -> bool:
        reported.append(record)
        return True

    waker = FakeWaker()
    waker.replies_by_sandbox = {
        "r1": {"accepted": True, "worker_generation": "gen-r1-old"},
        "r2": {"accepted": True, "worker_generation": "gen-r2"},
        "r3": {"accepted": True, "worker_generation": "gen-r3-old"},
    }
    dispatcher, _, clock = _dispatcher(
        max_slots=3, nodes=3, waker=waker, lost_wake=lost_wake
    )
    config = dispatcher.state.config_for("a1")
    dispatcher.state.put_config("a1", {**config, "trigger_id": "trig-1"})
    dispatcher.start()
    try:
        for event_no in (1, 2, 3):
            await dispatcher.handle_trigger(_params(event_no))
        await _settle(dispatcher)
        clock.advance(30.0)
        summary = await dispatcher.refresh_occupancy(sandbox_client.running_wakes)
        await _settle(dispatcher)
    finally:
        await dispatcher.stop()

    assert sorted(name for name, _ in waker.research) == ["r1", "r2", "r3"]
    lost = next(envelope for name, envelope in waker.research if name == "r1")
    assert (summary["freed"], summary["lost_reported"]) == (3, 1)
    [record] = reported
    assert (record["event_id"], record["attempt_id"]) == (lost["event_id"], lost["attempt_id"])
    assert (record["user_id"], record["agent_id"], record["trigger_id"]) == ("u1", "a1", "trig-1")
    run = interrupted_run_payload(record, completed_at_s=clock())["run"]
    assert (run["status"], run["error_class"], run["worker_generation"]) == (
        "failed",
        "interrupted",
        "gen-r1-old",
    )
    assert run["error"] == "wake interrupted: worker exited before completion"
    assert (run["created_at"], run["completed_at"]) == (
        "1970-01-01T00:16:40Z",
        "1970-01-01T00:17:10Z",
    )
