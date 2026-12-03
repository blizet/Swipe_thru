"""The dispatcher's in-memory maps, queues and admission gate.

Tier 1. ``DispatcherState`` is the only thing standing between a trigger and a
sandbox now that the route cache and the config index are gone, so the rules
it encodes are asserted here rather than observed in production.

The admission gate gets the most attention on purpose. It replaced an atomic
Postgres quota check, and unlike that check it has nothing downstream to catch
it if it is wrong.
"""
from __future__ import annotations

import threading

from state import DispatcherState, QueuedEvent, admits

NOW_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z, the suite's frozen instant


def _state(**kw) -> DispatcherState:
    state = DispatcherState(**kw)
    state.put_config(
        "a1", {"agent_id": "a1", "user_id": "u1", "max_slots": 3, "agent_status": "active"}
    )
    return state


def _event(agent_id: str, event_id: str, *, at_ms: int = NOW_MS) -> QueuedEvent:
    return QueuedEvent(
        event_id=event_id,
        base_event_id="base",
        agent_id=agent_id,
        user_id="u1",
        provider_strategy_id=42,
        params={"id": event_id},
        enqueued_at_ms=at_ms,
    )


# --- admission --------------------------------------------------------------


def test_an_agent_is_admitted_exactly_max_slots_times() -> None:
    """max_slots=3 means three admits then refusal, not two and not four."""
    state = _state()
    assert [state.try_admit("a1") for _ in range(5)] == [True, True, True, False, False]
    assert state.in_flight("a1") == 3


def test_releasing_one_slot_admits_exactly_one_more() -> None:
    state = _state()
    for _ in range(3):
        state.try_admit("a1")
    assert state.release("a1") == 2
    assert state.try_admit("a1") is True
    assert state.try_admit("a1") is False


def test_admits_is_the_boundary_and_max_slots_zero_admits_nothing() -> None:
    assert admits(2, 3) is True
    assert admits(3, 3) is False
    assert admits(0, 0) is False


def test_concurrent_admits_never_exceed_max_slots() -> None:
    """Check and increment must be one locked operation.

    Split them and two executors both read ``in_flight == max_slots - 1``, both
    pass, and the agent runs one over its configured concurrency. With the pool
    RPC gone nothing downstream would notice.
    """
    state = _state()
    state.put_config("busy", {"agent_id": "busy", "user_id": "u1", "max_slots": 4})
    granted: list[bool] = []
    guard = threading.Lock()

    def worker() -> None:
        ok = state.try_admit("busy")
        with guard:
            granted.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum(granted) == 4
    assert state.in_flight("busy") == 4


def test_an_unconfigured_slot_count_falls_back_to_the_default_not_to_zero() -> None:
    """Zero would silently stop an agent trading; a missing field is a CP bug."""
    state = DispatcherState(default_max_slots=5)
    state.put_config("a2", {"agent_id": "a2"})
    state.put_config("a3", {"agent_id": "a3", "max_slots": 0})
    state.put_config("a4", {"agent_id": "a4", "max_slots": "nonsense"})
    assert state.max_slots_for("a2") == 5
    assert state.max_slots_for("a3") == 5
    assert state.max_slots_for("a4") == 5


def test_release_floors_at_zero_so_a_double_report_cannot_invent_capacity() -> None:
    state = _state()
    state.try_admit("a1")
    assert state.release("a1") == 0
    assert state.release("a1") == 0
    assert state.in_flight("a1") == 0


# --- the pause fence --------------------------------------------------------


def test_an_agent_with_no_config_is_not_active() -> None:
    """Fail closed: the fence is now memory, so an unknown agent must not run."""
    state = _state()
    assert state.is_active("a1") is True
    assert state.is_active("never-seen") is False


def test_a_pushed_pause_wipes_config_positions_queue_and_routes() -> None:
    """A pause is a wipe, not a flag flip: resume re-fills from fresh pushes."""
    state = _state()
    state.put_route(42, "a1")
    state.put_positions("a1", {"open_positions": [{"id": "p1"}], "position_version": 4})
    state.enqueue(_event("a1", "e1"))
    state.try_admit("a1")

    assert state.set_agent_status("a1", "paused") is True

    assert state.is_active("a1") is False
    assert state.config_for("a1") is None
    assert state.positions_for("a1") == {}
    assert state.queue_depth("a1") == 0
    assert state.agents_for(42) == []
    assert state.in_flight("a1") == 0


def test_a_pause_drops_a_trigger_only_when_it_loses_its_last_agent() -> None:
    """The route hashmap keeps a trigger id that sibling agents still share."""
    state = _state()
    state.put_route(42, "a1")
    state.put_route(42, "a2")
    state.put_route(43, "a1")

    assert state.set_agent_status("a1", "paused") is True

    assert state.agents_for(42) == ["a2"]
    assert state.agents_for(43) == []
    assert state.route_count == 1


def test_an_active_push_cannot_resurrect_a_wiped_agent() -> None:
    """Resume is fresh control-plane upserts, never a flag flip on ashes."""
    state = _state()
    assert state.set_agent_status("a1", "paused") is True
    assert state.set_agent_status("a1", "active") is False
    assert state.is_active("a1") is False


def test_an_unknown_agent_is_unknown_to_the_fence_either_way() -> None:
    state = _state()
    assert state.set_agent_status("ghost", "paused") is False
    assert state.set_agent_status("ghost", "active") is False


# --- routes -----------------------------------------------------------------


def test_one_trigger_fans_out_to_every_bound_agent_in_stable_order() -> None:
    state = _state()
    for agent_id in ("a3", "a1", "a2", "a1"):
        state.put_route(42, agent_id)
    assert state.agents_for(42) == ["a1", "a2", "a3"]


def test_replacing_routes_drops_bindings_the_control_plane_removed() -> None:
    """A merge would keep waking an agent whose trigger binding was deleted."""
    state = _state()
    state.put_route(42, "a1")
    state.put_route(43, "a2")
    assert state.replace_routes({42: ["a1"]}) == 1
    assert state.agents_for(43) == []


def test_dropping_an_agent_clears_it_from_every_map_at_once() -> None:
    """A half-removed agent is what produces a wake for something deleted."""
    state = _state()
    state.put_route(42, "a1")
    state.put_positions("a1", {"open_positions": [], "position_version": 2})
    state.put_reserved("a1", "b1")
    state.enqueue(_event("a1", "e1"))
    state.try_admit("a1")

    assert state.drop_agent("a1") == 1
    assert state.agents_for(42) == []
    assert state.config_for("a1") is None
    assert state.positions_for("a1") == {}
    assert state.reserved_for("a1") == ""
    assert state.queue_depth("a1") == 0
    assert state.in_flight("a1") == 0


# --- positions --------------------------------------------------------------


def test_an_unknown_agents_book_reads_as_empty_rather_than_absent() -> None:
    """The envelope omits ``state`` on {}, which leaves the worker's book alone."""
    state = _state()
    assert state.positions_for("a1") == {}
    assert state.position_version_for("a1") == 0
    state.put_positions("a1", {"open_positions": [{"id": "p1"}], "position_version": 9})
    assert state.position_version_for("a1") == 9


def test_an_older_position_snapshot_cannot_replace_a_newer_book() -> None:
    """A delayed durable-outbox delivery must not make an agent appear flat."""
    state = _state()
    assert state.put_positions(
        "a1", {"open_positions": [{"id": "p1"}], "position_version": 10}
    ) is True
    assert state.put_positions("a1", {"open_positions": [], "position_version": 9}) is False
    assert state.positions_for("a1")["open_positions"] == [{"id": "p1"}]


# --- reserved placement -----------------------------------------------------


def test_quarantining_a_node_clears_the_books_pinned_to_it() -> None:
    """Otherwise every later book wake prefers a sandbox that no longer exists."""
    state = _state()
    state.put_reserved("a1", "b1")
    state.put_reserved("a2", "b1")
    state.put_reserved("a3", "b2")
    assert state.forget_reserved_node("b1") == 2
    assert state.reserved_for("a1") == ""
    assert state.reserved_for("a3") == "b2"


# --- active book wake ---------------------------------------------------


def test_active_book_wake_id_is_empty_until_set() -> None:
    state = _state()
    assert state.active_book_wake_id("a1") == ""


def test_put_then_get_active_book_wake_id_round_trips() -> None:
    state = _state()
    state.put_active_book_wake_id("a1", "wake-1")
    assert state.active_book_wake_id("a1") == "wake-1"


def test_clearing_with_a_matching_wake_id_empties_it() -> None:
    state = _state()
    state.put_active_book_wake_id("a1", "wake-1")
    state.clear_active_book_wake_id("a1", "wake-1")
    assert state.active_book_wake_id("a1") == ""


def test_clearing_with_a_stale_wake_id_leaves_the_newer_one_alone() -> None:
    """A late completion report for a wake that already lost an interrupt
    race must not wipe the newer wake's live entry."""
    state = _state()
    state.put_active_book_wake_id("a1", "wake-1")
    state.put_active_book_wake_id("a1", "wake-2")  # a newer wake replaced it
    state.clear_active_book_wake_id("a1", "wake-1")  # late report for the old one
    assert state.active_book_wake_id("a1") == "wake-2"


def test_quarantining_a_node_also_drops_its_active_book_wakes() -> None:
    state = _state()
    state.put_reserved("a1", "b1")
    state.put_active_book_wake_id("a1", "wake-1")
    state.forget_reserved_node("b1")
    assert state.active_book_wake_id("a1") == ""


def test_dropping_an_agent_clears_its_active_book_wake_too() -> None:
    state = _state()
    state.put_reserved("a1", "b1")
    state.put_active_book_wake_id("a1", "wake-1")
    state.drop_agent("a1")
    assert state.active_book_wake_id("a1") == ""


# --- queues -----------------------------------------------------------------


def test_draining_rotates_across_agents_instead_of_emptying_one_queue() -> None:
    """One agent with a deep queue must not consume every slot that frees."""
    state = _state()
    for i in range(3):
        state.enqueue(_event("a1", f"a1-{i}"))
    state.enqueue(_event("a2", "a2-0"))
    first = state.next_ready(NOW_MS).event
    second = state.next_ready(NOW_MS).event
    assert (first.agent_id, second.agent_id) == ("a1", "a2")


def test_a_full_queue_evicts_the_oldest_signal_not_the_newest() -> None:
    state = _state(max_per_agent=2)
    assert state.enqueue(_event("a1", "old")) is None
    assert state.enqueue(_event("a1", "mid")) is None
    evicted = state.enqueue(_event("a1", "new"))
    assert evicted.event_id == "old"
    assert state.queue_depth("a1") == 2


def test_a_stale_event_is_dropped_on_the_way_out_and_never_returned() -> None:
    """Returning it would make every caller re-implement the staleness check."""
    state = _state(max_age_ms=120_000)
    state.enqueue(_event("a1", "stale", at_ms=NOW_MS - 120_001))
    state.enqueue(_event("a1", "fresh", at_ms=NOW_MS))
    result = state.next_ready(NOW_MS)
    assert [e.event_id for e in result.expired] == ["stale"]
    assert result.event.event_id == "fresh"


def test_a_requeued_event_goes_to_the_front_of_its_own_queue() -> None:
    """It already waited its turn; the tail would invert the age ordering."""
    state = _state()
    state.enqueue(_event("a1", "second"))
    state.requeue_front(_event("a1", "first"))
    assert state.next_ready(NOW_MS).event.event_id == "first"


def test_draining_one_agent_serves_only_that_agent() -> None:
    """A completion frees a specific agent's slot; rotation would misdirect it."""
    state = _state()
    state.enqueue(_event("a2", "a2-0"))
    state.enqueue(_event("a1", "a1-0"))
    assert state.next_ready_for("a1", NOW_MS).event.event_id == "a1-0"
    assert state.next_ready_for("a3", NOW_MS).event is None


def test_running_wakes_are_counted_from_the_slot_table_after_a_failover() -> None:
    """A new leader's empty counters would double-book nodes already busy, so
    running wakes are read from the slots the occupancy poll installed and only
    the admitted-but-unplaced count resets."""
    state = _state()
    running = {"a7": 2, "a8": 1}
    state.bind_running(lambda aid: running.get(aid, 0), lambda: dict(running))
    state.try_admit("a1")
    state.reset_pending()
    assert state.in_flight("a1") == 0
    assert state.in_flight("a7") == 2
    assert state.fleet_in_flight == 3


def _bound_state(max_slots: int, running: dict[str, int]) -> DispatcherState:
    state = DispatcherState()
    state.put_config(
        "a1", {"agent_id": "a1", "user_id": "u1", "max_slots": max_slots, "agent_status": "active"}
    )
    state.bind_running(lambda aid: running.get(aid, 0), lambda: dict(running))
    return state


def test_research_and_book_share_one_max_slots() -> None:
    """Six concurrent wakes means six across both fleets: five research slots
    leave room for exactly one book review, six leave none."""
    running = {"a1": 5}
    state = _bound_state(6, running)
    assert state.try_admit("a1") is True  # the book review
    state.handoff("a1")
    running["a1"] = 6
    assert state.try_admit("a1") is False
    assert state.in_flight("a1") == 6


def test_a_newer_book_review_supersedes_the_parked_one() -> None:
    state = _state()
    assert state.park_book(_event("a1", "old")) is None
    assert state.park_book(_event("a1", "new")).event_id == "old"
    assert state.take_book("a1").event_id == "new"
    assert state.take_book("a1") is None


def test_lowering_max_slots_admits_nothing_until_in_flight_falls_under_it() -> None:
    """Running wakes are never cancelled; the lower limit takes effect as they
    finish, and until then the agent reports itself draining."""
    running = {"a1": 5}
    state = _bound_state(6, running)
    state.put_config(
        "a1", {"agent_id": "a1", "user_id": "u1", "max_slots": 2, "agent_status": "active"}
    )
    assert state.try_admit("a1") is False
    assert state.admission("a1") == {
        "max_slots": 2,
        "in_flight": 5,
        "draining": True,
        "effective_max_slots": 5,
    }
    running["a1"] = 2
    assert state.try_admit("a1") is False
    running["a1"] = 1
    assert state.try_admit("a1") is True
    assert state.admission("a1")["draining"] is False
