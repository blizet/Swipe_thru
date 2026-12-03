"""ConfigRepair: coalescing, and the four gates before an agent is reported."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytestmark = pytest.mark.asyncio


class _Clock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now


class _State:
    """Just the two methods ConfigRepair touches."""

    def __init__(self, configs: dict[str, dict[str, Any]] | None = None) -> None:
        self.configs = dict(configs or {})
        self.dropped: list[str] = []

    def config_for(self, agent_id: str) -> dict[str, Any] | None:
        return self.configs.get(agent_id)

    def drop_agent(self, agent_id: str) -> int:
        self.dropped.append(agent_id)
        self.configs.pop(agent_id, None)
        return 1


def _repair(
    *,
    state: _State,
    summary: dict[str, Any] | None = None,
    repairs: dict[str, dict[str, Any]] | None = None,
    reporter: Any = None,
    clock: _Clock | None = None,
):
    from repair import ConfigRepair

    clock = clock or _Clock()
    calls: list[int] = []

    async def hydrate() -> dict[str, Any]:
        calls.append(1)
        state.configs.update(repairs or {})
        return dict(summary or {"read_ok": True, "bindings": 100})

    rep = ConfigRepair(
        state=state,
        hydrate=hydrate,
        reporter=reporter,
        clock=clock,
    )
    # Past the boot grace unless a test says otherwise.
    rep._started_at = clock.now - 10_000.0
    rep.min_interval_s = 0.0
    return rep, calls, clock


async def test_many_events_for_many_agents_produce_one_read() -> None:
    """The single flight is fleet-wide, because the hydrate is fleet-wide."""
    state = _State()
    rep, calls, _ = _repair(state=state)

    for _ in range(200):
        rep.request("a1")
    for i in range(40):
        rep.request(f"agent-{i}")

    await asyncio.sleep(0)
    await asyncio.sleep(0)
    if rep._inflight is not None:
        await rep._inflight

    assert calls == [1], "one hydrate, not 240"


async def test_the_per_agent_cooldown_suppresses_a_second_request() -> None:
    state = _State()
    rep, calls, clock = _repair(state=state)

    rep.request("a1")
    assert rep._pending == {"a1"}
    rep._pending.clear()
    rep.request("a1")
    assert rep._pending == set(), "inside the cooldown, nothing is queued"

    clock.now += rep.cooldown_s + 1
    rep.request("a1")
    assert rep._pending == {"a1"}


async def test_a_repaired_agent_is_drained_and_never_reported() -> None:
    state = _State()
    reported: list[str] = []

    async def reporter(agent_id: str, reason: str) -> bool:
        reported.append(agent_id)
        return True

    rep, _, _ = _repair(
        state=state,
        repairs={"a1": {"config_snapshot": {"version": 1}}},
        reporter=reporter,
    )
    drained: list[str] = []
    rep._drain = drained.append

    rep.request("a1")
    await rep.run()

    assert drained == ["a1"]
    assert reported == []
    assert state.dropped == []
    assert rep.repaired == 1


async def test_the_first_miss_drops_but_does_not_report() -> None:
    """Strike one is cheap and self-healing; only strike two is a claim."""
    state = _State()
    reported: list[str] = []

    async def reporter(agent_id: str, reason: str) -> bool:
        reported.append(agent_id)
        return True

    rep, _, clock = _repair(state=state, reporter=reporter)

    rep.request("a1")
    await rep.run()
    assert state.dropped == ["a1"]
    assert reported == [], "one bad read must never pause an agent"

    clock.now += rep.cooldown_s + 1
    rep.request("a1")
    await rep.run()
    assert reported == ["a1"]
    assert rep.reports_sent == 1


async def test_a_failed_read_is_never_evidence() -> None:
    """read_ok=False: drop from memory, conclude nothing about the agent."""
    state = _State()
    reported: list[str] = []

    async def reporter(agent_id: str, reason: str) -> bool:
        reported.append(agent_id)
        return True

    rep, _, clock = _repair(
        state=state,
        summary={"read_ok": False, "bindings": 100},
        reporter=reporter,
    )

    for _ in range(4):
        rep.request("a1")
        await rep.run()
        clock.now += rep.cooldown_s + 1

    assert reported == [], "a database that will not answer is not an agent fault"
    assert rep.reports_suppressed >= 1


async def test_a_fleet_wide_miss_reports_nothing() -> None:
    """One infrastructure fault, not N agent faults."""
    state = _State()
    reported: list[str] = []

    async def reporter(agent_id: str, reason: str) -> bool:
        reported.append(agent_id)
        return True

    rep, _, clock = _repair(
        state=state,
        summary={"read_ok": True, "bindings": 100, "agents_missing_config": 90},
        reporter=reporter,
    )

    for strike in range(2):
        for i in range(90):
            rep.request(f"agent-{i}")
        await rep.run()
        clock.now += rep.cooldown_s + 1

    assert reported == [], "90 of 100 missing is a fault in the read, not the agents"
    assert len(state.dropped) == 180, "memory is still cleared; only the claim is held"


async def test_a_small_miss_inside_the_ceiling_still_reports() -> None:
    state = _State()
    reported: list[str] = []

    async def reporter(agent_id: str, reason: str) -> bool:
        reported.append(agent_id)
        return True

    rep, _, clock = _repair(
        state=state,
        summary={"read_ok": True, "bindings": 100, "agents_missing_config": 2},
        reporter=reporter,
    )
    for _ in range(2):
        rep.request("a1")
        rep.request("a2")
        await rep.run()
        clock.now += rep.cooldown_s + 1

    assert sorted(reported) == ["a1", "a2"]


async def test_the_boot_grace_holds_every_report() -> None:
    """A cold boot with a bad read would otherwise report the whole fleet."""
    state = _State()
    reported: list[str] = []

    async def reporter(agent_id: str, reason: str) -> bool:
        reported.append(agent_id)
        return True

    rep, _, clock = _repair(state=state, reporter=reporter)
    rep._started_at = clock.now  # just booted

    for _ in range(2):
        rep.request("a1")
        await rep.run()
        clock.now += rep.cooldown_s + 1

    assert reported == []


async def test_the_report_cooldown_stops_a_flapping_agent_spamming() -> None:
    state = _State()
    reported: list[str] = []

    async def reporter(agent_id: str, reason: str) -> bool:
        reported.append(agent_id)
        return True

    rep, _, clock = _repair(state=state, reporter=reporter)

    for _ in range(6):
        rep.request("a1")
        await rep.run()
        clock.now += rep.cooldown_s + 1

    assert reported == ["a1"], "one report per agent per report-cooldown window"


async def test_a_hydrate_that_raises_requeues_and_concludes_nothing() -> None:
    from repair import ConfigRepair

    state = _State()
    reported: list[str] = []

    async def hydrate() -> dict[str, Any]:
        raise RuntimeError("supabase down")

    async def reporter(agent_id: str, reason: str) -> bool:
        reported.append(agent_id)
        return True

    clock = _Clock()
    rep = ConfigRepair(state=state, hydrate=hydrate, reporter=reporter, clock=clock)
    rep._started_at = clock.now - 10_000.0
    rep.min_interval_s = 0.0

    rep.request("a1")
    summary = await rep.run()

    assert summary == {"read_ok": False}
    assert state.dropped == [], "a failed read must not erase anything"
    assert reported == []
    assert rep._pending == {"a1"}, "the request survives for the next attempt"


async def test_reporting_can_be_switched_off_entirely() -> None:
    state = _State()
    reported: list[str] = []

    async def reporter(agent_id: str, reason: str) -> bool:
        reported.append(agent_id)
        return True

    rep, _, clock = _repair(state=state, reporter=reporter)
    rep.report_enabled = False

    for _ in range(3):
        rep.request("a1")
        await rep.run()
        clock.now += rep.cooldown_s + 1

    assert reported == []
    assert state.dropped, "the drop-and-self-heal half keeps working"
