"""The in-memory slot allocator, asserted against literals.

Tier 0. This table replaced ``claim_pool_slot``, a Postgres function whose
atomicity came from ``pg_advisory_xact_lock``. Everything the database used to
guarantee -- placement order, one slot per event, an owner-checked release
that cannot bill twice, occupancy that is observed per node rather than
invented -- now holds only because this module says so, so each one is pinned
to a literal rather than a recomputation.

Every test passes ``now_s`` explicitly. Nothing here reads a clock.
"""
from __future__ import annotations

import threading

from slots import BOOK_FLEET, RESEARCH_FLEET, Node, Slot, SlotTable, next_free_slot

T0 = 1_000.0


def _table(*, research: int = 2, slots_each: int = 2, book: int = 0) -> SlotTable:
    table = SlotTable(lease_ttl_s=300.0)
    nodes = [
        Node(sandbox_name=f"r{i}", fleet=RESEARCH_FLEET, total_slots=slots_each)
        for i in range(1, research + 1)
    ]
    nodes += [
        Node(sandbox_name=f"b{i}", fleet=BOOK_FLEET, total_slots=slots_each)
        for i in range(1, book + 1)
    ]
    table.replace_nodes(nodes)
    return table


def _claim(table: SlotTable, event_id: str, *, now_s: float = T0, **kw):
    return table.claim(
        fleet=kw.pop("fleet", RESEARCH_FLEET),
        user_id=kw.pop("user_id", "u1"),
        agent_id=kw.pop("agent_id", "a1"),
        event_id=event_id,
        now_s=now_s,
        **kw,
    )


def test_least_loaded_spreads_claims_across_nodes() -> None:
    """Placement order is r1/0, r2/0, r1/1, r2/1 -- the least-loaded node first.

    First-fit packed every observed research wake onto ``r-001`` (30 slots
    deep) while seven siblings sat idle; spreading is the decided policy.
    """
    table = _table(research=2, slots_each=2)
    placed = [_claim(table, f"e{i}").slot.key for i in range(4)]
    assert placed == [("r1", 0), ("r2", 0), ("r1", 1), ("r2", 1)]


def test_a_full_fleet_refuses_with_pool_full_and_stays_retryable() -> None:
    table = _table(research=1, slots_each=2)
    _claim(table, "e0")
    _claim(table, "e1")
    refused = _claim(table, "e2")
    assert refused.ok is False
    assert refused.reason == "pool_full"
    assert refused.retryable is True


def test_a_fleet_with_no_ready_node_refuses_with_no_nodes() -> None:
    table = SlotTable()
    table.replace_nodes([Node(sandbox_name="b1", fleet=BOOK_FLEET, total_slots=2)])
    refused = _claim(table, "e0", fleet=RESEARCH_FLEET)
    assert refused.ok is False
    assert refused.reason == "no_nodes"


def test_reclaiming_one_event_reuses_its_slot_and_extends_the_lease() -> None:
    """A retry must not burn a second slot. This is the idempotency the RPC had."""
    table = _table(research=1, slots_each=2)
    first = _claim(table, "e0", now_s=T0)
    again = _claim(table, "e0", now_s=T0 + 60.0)
    assert again.reused is True
    assert again.slot.key == first.slot.key
    assert again.slot.expires_at_s == T0 + 60.0 + 300.0
    assert table.occupancy(RESEARCH_FLEET)["held_slots"] == 1


def test_release_reports_exactly_the_seconds_held() -> None:
    """Slot-seconds are the billing unit, so the arithmetic is the invariant."""
    table = _table(research=1, slots_each=1)
    _claim(table, "e0", now_s=T0)
    released = table.release_event("e0", now_s=T0 + 42.5)
    assert released.released is True
    assert released.seconds == 42.5


def test_releasing_the_same_event_twice_bills_once() -> None:
    """Release is two-mechanism (occupancy poll, dispatch refusal), so this WILL happen."""
    table = _table(research=1, slots_each=1)
    _claim(table, "e0", now_s=T0)
    assert table.release_event("e0", now_s=T0 + 10.0).released is True
    second = table.release_event("e0", now_s=T0 + 20.0)
    assert second.released is False
    assert second.seconds == 0.0


def test_a_completion_wins_over_a_stale_pool_report() -> None:
    """A report captured before completion cannot claim the freed thread again."""
    table = _table(research=1, slots_each=1)
    _claim(table, "e0")
    assert table.release_event("e0", now_s=T0 + 5.0).released is True
    stale_report = [
        Slot(
            sandbox_name="r1",
            slot_index=0,
            fleet=RESEARCH_FLEET,
            user_id="u1",
            agent_id="a1",
            event_id="e0",
            leased_at_s=T0,
            expires_at_s=T0 + 300.0,
        )
    ]

    installed, freed = table.adopt_node("r1", stale_report, now_s=T0 + 5.0)

    assert installed == []
    assert freed == []
    assert table.occupancy(RESEARCH_FLEET)["free_slots"] == 1


def test_adopt_node_free_only_what_the_node_stopped_reporting() -> None:
    """Observation replaces, silence does not erase. A vanished wake frees its
    slot; a wake still reported stays held."""
    table = _table(research=1, slots_each=3)
    for i in range(2):
        _claim(table, f"e{i}")
    report = [
        Slot(
            sandbox_name="r1",
            slot_index=1,
            fleet=RESEARCH_FLEET,
            user_id="u1",
            agent_id="a1",
            event_id="e1",
            leased_at_s=T0,
            expires_at_s=T0 + 300.0,
        )
    ]
    installed, freed = table.adopt_node("r1", report)
    assert [s.event_id for s in installed] == ["e1"]
    assert [s.event_id for s in freed] == ["e0"]
    assert table.occupancy(RESEARCH_FLEET)["held_slots"] == 1
    # e0 is gone for real — a late release of it is a no-op, not a double bill.
    assert table.release_event("e0", now_s=T0 + 5.0).released is False


def test_a_reported_wake_the_table_never_claimed_is_adopted_up_to_capacity() -> None:
    """A dispatcher restart, or a ``/wake`` whose answer was lost, leaves wakes
    running that no claim records. They are installed so they count against
    their agent -- but never more of them than the node has slots."""
    table = _table(research=1, slots_each=2)
    observed = [
        Slot(
            sandbox_name="r1",
            slot_index=5,
            fleet=RESEARCH_FLEET,
            user_id="u1",
            agent_id="a1",
            event_id=f"orphan{i}",
            leased_at_s=T0,
            expires_at_s=T0 + 300.0,
        )
        for i in range(3)
    ]
    installed, freed = table.adopt_node("r1", observed)
    assert sorted((s.slot_index, s.event_id) for s in installed) == [
        (0, "orphan0"),
        (1, "orphan1"),
    ]
    assert freed == []
    assert table.held_for_agent("a1") == 2


def test_a_node_without_slots_any_more_frees_them_all_on_the_next_report() -> None:
    """The dead-wake release path: r1 answers [] and its two claims vanish."""
    table = _table(research=1, slots_each=2)
    _claim(table, "e0")
    _claim(table, "e1")
    installed, freed = table.adopt_node("r1", [])
    assert installed == []
    assert sorted(s.event_id for s in freed) == ["e0", "e1"]
    assert table.occupancy(RESEARCH_FLEET)["held_slots"] == 0
    assert _claim(table, "e9").slot.key == ("r1", 0)


def test_quarantining_a_node_frees_every_slot_it_held() -> None:
    """Those wakes are never completing; their slots must not wait out the TTL."""
    table = _table(research=2, slots_each=2)
    for i in range(3):
        _claim(table, f"e{i}")  # r1/0, r2/0, r1/1
    freed = table.mark_dead("r1", reason="gone")
    assert sorted(s.event_id for s in freed) == ["e0", "e2"]
    assert table.occupancy(RESEARCH_FLEET)["ready_nodes"] == 1
    assert _claim(table, "e9").slot.key == ("r2", 1)


def test_a_preferred_node_is_tried_first_but_never_blocks_the_claim() -> None:
    """Book stickiness is a preference. A full preferred node falls through."""
    table = _table(research=0, slots_each=1, book=2)
    sticky = _claim(table, "e0", fleet=BOOK_FLEET, prefer_sandbox="b2")
    assert sticky.slot.sandbox_name == "b2"
    spill = _claim(table, "e1", fleet=BOOK_FLEET, prefer_sandbox="b2")
    assert spill.slot.sandbox_name == "b1"


def test_adopt_node_merges_one_node_without_touching_another() -> None:
    """Per-node truth: r2's report cannot erase r1's answered-then-stale rows."""
    table = _table(research=2, slots_each=2)
    _claim(table, "e0")  # lands on r1
    _claim(table, "e4")  # lands on r2
    _claim(table, "e2")  # lands on r1
    report = [
        Slot(
            sandbox_name="r2",
            slot_index=0,
            fleet=RESEARCH_FLEET,
            user_id="u1",
            agent_id="a1",
            event_id="e4",
            leased_at_s=T0,
            expires_at_s=T0 + 300.0,
        )
    ]
    installed, freed = table.adopt_node("r2", report)
    assert [s.event_id for s in installed] == ["e4"]
    assert freed == []
    # r1's rows survive a merge that only asked about r2.
    assert sorted(
        s.event_id for k, s in table._held.items() if k[0] == "r1"
    ) == ["e0", "e2"]


def test_a_node_that_left_the_registry_takes_its_leases_with_it() -> None:
    table = _table(research=2, slots_each=1)
    _claim(table, "e0")
    _claim(table, "e1")
    table.replace_nodes([Node(sandbox_name="r2", fleet=RESEARCH_FLEET, total_slots=1)])
    assert table.occupancy(RESEARCH_FLEET)["held_slots"] == 1
    assert table.release_event("e0", now_s=T0).released is False


def test_next_free_slot_picks_the_least_loaded_node() -> None:
    """Pure statement of the ordering, with no table to build: lowest share
    held wins, ties by name, and a preferred node wins only with a free slot."""
    nodes = [("r1", 6), ("r2", 6)]
    assert next_free_slot(nodes, set()) == ("r1", 0)
    assert next_free_slot(nodes, {("r1", 0)}) == ("r2", 0)
    assert next_free_slot(nodes, {("r1", 0), ("r2", 0), ("r2", 1)}) == ("r1", 1)
    assert next_free_slot(nodes, {("r1", 0)}, prefer="r1") == ("r1", 1)
    full_r1 = {("r1", i) for i in range(6)}
    assert next_free_slot(nodes, full_r1, prefer="r1") == ("r2", 0)
    assert next_free_slot(nodes, full_r1 | {("r2", i) for i in range(6)}) is None


def test_a_poll_freed_the_slot_at_the_reported_position_not_the_finished_event() -> None:
    """The poll matched reported wakes to slots by list position: with a1's e0
    finished and a2's e1 reported first, it freed a2's running slot and
    silently overwrote a1's. Matching by event frees exactly e0."""
    table = _table(research=1, slots_each=2)
    _claim(table, "e0", agent_id="a1")  # r1/0
    _claim(table, "e1", agent_id="a2")  # r1/1
    table.confirm("e0")
    table.confirm("e1")
    report = [
        Slot(
            sandbox_name="r1",
            slot_index=0,
            fleet=RESEARCH_FLEET,
            user_id="u1",
            agent_id="a2",
            event_id="e1",
            leased_at_s=T0,
            expires_at_s=T0 + 300.0,
        )
    ]
    installed, freed = table.adopt_node("r1", report, now_s=T0 + 30.0)
    assert [s.event_id for s in freed] == ["e0"]
    assert [(s.key, s.event_id) for s in installed] == [(("r1", 1), "e1")]
    assert table.held_for_agent("a1") == 0
    assert table.held_for_agent("a2") == 1


def test_an_unconfirmed_claim_survives_a_poll_only_inside_its_grace() -> None:
    """The worker lists a wake only once it has accepted it, so a claim whose
    /wake is still in flight looks finished to a poll. It is spared for 60 s."""
    table = _table(research=1, slots_each=1)
    _claim(table, "e0", now_s=T0)
    assert table.adopt_node("r1", [], now_s=T0 + 59.0)[1] == []
    assert [s.event_id for s in table.adopt_node("r1", [], now_s=T0 + 61.0)[1]] == ["e0"]


def test_concurrent_claims_never_hand_out_the_same_slot_twice() -> None:
    """Postgres used to guarantee this with an advisory lock. Now the RLock does."""
    table = _table(research=4, slots_each=4)
    results: list[tuple[str, int]] = []
    guard = threading.Lock()

    def worker(index: int) -> None:
        claim = _claim(table, f"e{index}")
        if claim.ok and claim.slot is not None:
            with guard:
                results.append(claim.slot.key)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 16
    assert len(set(results)) == 16
