"""Settling a paused agent's book without every page poll re-asking.

Three pieces, one goal (reading the open-markets / state endpoints should not
mean re-checking every paused agent's markets each time):

* one positions read for every agent, with a fresh re-read only just before a
  close, so the read that was removed cannot let a stale row be closed twice;
* ``reconcile_due``: an agent looked at a moment ago is skipped, before any read
  or snapshot fetch;
* ``ReconcileSweeper``: a lease-guarded timer that does the looking, paper only
  unless live is opted into (settling a live position redeems it for real).
"""
from __future__ import annotations

import asyncio
import time

import pytest

from agents import reconcile_sweep as sweep
from agents import wallet_reconcile as wr
from contracts.runtime.position import SimulatedPosition

_ENV = (
    "RECONCILE_MIN_INTERVAL_S",
    "RECONCILE_SWEEP_INTERVAL_S",
    "RECONCILE_SWEEP_ENABLED",
    "RECONCILE_SWEEP_LIVE",
    "CONDUENCE_ENV",
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    wr._last_reconciled.clear()
    wr._reconcile_inflight.clear()
    yield
    wr._last_reconciled.clear()
    wr._reconcile_inflight.clear()


class _Cfg:
    def __init__(self, agent_id, *, user_id="u1", status="Paused", mode="paper"):
        self.agent_id = agent_id
        self.user_id = user_id
        self.status = status
        self.trading_mode = mode
        self.scoring_policy = None
        self.name = f"bot-{agent_id}"


def _pos(agent_id, cid, *, user_id="u1", status="open"):
    return SimulatedPosition(
        user_id=user_id,
        agent_id=agent_id,
        condition_id=cid,
        title=f"Will {cid}?",
        side="yes",
        stake_usd=100.0,
        entry_price=0.30,
        shares=10.0,
        status=status,
    )


def _resolved(cid):
    return {"conditionId": cid, "outcomes": ["Yes", "No"], "outcomePrices": [1.0, 0.0], "status": "resolved"}


def _open(cid):
    return {"conditionId": cid, "outcomes": ["Yes", "No"], "outcomePrices": [0.4, 0.6], "status": "open"}


class _Registry:
    """The registry surface reconcile uses, with a call log."""

    def __init__(self, configs, rows, *, user_id="u1", fail_user_wide=False):
        self.user_id = user_id
        self.configs = configs
        self.rows = rows
        self.fail_user_wide = fail_user_wide
        self.list_calls: list[str] = []
        self.find_calls = 0
        self.saved: list[SimulatedPosition] = []

    def list_agents(self):
        return list(self.configs)

    def list_simulated_positions(self, agent_id="", status=""):
        self.list_calls.append(agent_id)
        if self.fail_user_wide and not agent_id:
            raise RuntimeError("db down")
        return [
            p for p in self.rows
            if (not agent_id or p.agent_id == agent_id) and (not status or p.status == status)
        ]

    def find_simulated_position(self, *, agent_id, condition_id):
        self.find_calls += 1
        for p in reversed(self.rows):
            if p.agent_id == agent_id and p.condition_id == condition_id:
                return p
        return None

    def save_simulated_position(self, position):
        self.saved.append(position)
        return position


@pytest.fixture
def snapshots(monkeypatch):
    """Stub the Predexon snapshot fetch; records every call."""
    import agents.live_marks as live_marks

    state = {"calls": [], "by_cid": {}, "fail": False}

    async def fetch(ids):
        state["calls"].append(list(ids))
        if state["fail"]:
            raise RuntimeError("predexon down")
        return {cid: state["by_cid"][cid] for cid in ids if cid in state["by_cid"]}

    monkeypatch.setattr(live_marks, "fetch_market_rows_by_condition_id", fetch)
    return state


# ── one read for every agent, and a fresh check only just before a close ─────


def test_supplied_positions_close_without_rereading_the_book() -> None:
    pos = _pos("a1", "0x1")
    registry = _Registry([_Cfg("a1")], [pos])

    out = asyncio.run(
        wr.reconcile_paper_agent(
            registry, _Cfg("a1"),
            market_snapshots={"0x1": _resolved("0x1")},
            positions=[pos],
        )
    )

    assert out["closed"] == 1 and registry.saved[0].status == "closed"
    assert registry.list_calls == []  # no per-agent read at all
    assert registry.find_calls == 1  # one targeted recheck, because a close was due


def test_a_position_that_is_not_closing_costs_no_recheck() -> None:
    pos = _pos("a1", "0x1")
    registry = _Registry([_Cfg("a1")], [pos])

    out = asyncio.run(
        wr.reconcile_paper_agent(
            registry, _Cfg("a1"),
            market_snapshots={"0x1": _open("0x1")},
            positions=[pos],
        )
    )

    assert out["kept"] == 1 and out["closed"] == 0
    assert registry.find_calls == 0 and registry.saved == []


def test_a_position_closed_elsewhere_since_it_was_read_is_not_closed_again() -> None:
    """A stop exit or manual close landed during the snapshot fetch."""
    stale = _pos("a1", "0x1")
    stored = _pos("a1", "0x1", status="closed")
    stored.position_id = stale.position_id
    registry = _Registry([_Cfg("a1")], [stored])

    out = asyncio.run(
        wr.reconcile_paper_agent(
            registry, _Cfg("a1"),
            market_snapshots={"0x1": _resolved("0x1")},
            positions=[stale],
        )
    )

    assert out["closed"] == 0 and out["skipped"] == 1
    assert registry.saved == []  # the P&L is not booked a second time


def test_a_position_replaced_by_a_newer_row_is_left_alone() -> None:
    stale = _pos("a1", "0x1")
    newer = _pos("a1", "0x1")  # same market re-entered: a different row
    assert newer.position_id != stale.position_id
    registry = _Registry([_Cfg("a1")], [newer])

    out = asyncio.run(
        wr.reconcile_paper_agent(
            registry, _Cfg("a1"),
            market_snapshots={"0x1": _resolved("0x1")},
            positions=[stale],
        )
    )

    assert out["closed"] == 0 and out["skipped"] == 1 and registry.saved == []


def test_without_supplied_positions_the_agent_reads_its_own_as_before() -> None:
    pos = _pos("a1", "0x1")
    registry = _Registry([_Cfg("a1")], [pos])

    out = asyncio.run(
        wr.reconcile_paper_agent(
            registry, _Cfg("a1"),
            market_snapshots={"0x1": _resolved("0x1")},
        )
    )

    assert out["closed"] == 1
    assert registry.list_calls == ["a1"] and registry.find_calls == 0


def test_reconcile_registry_reads_every_agents_positions_in_one_query(snapshots) -> None:
    snapshots["by_cid"] = {"0x1": _open("0x1"), "0x2": _open("0x2")}
    registry = _Registry(
        [_Cfg("a1"), _Cfg("a2"), _Cfg("a3")],
        [_pos("a1", "0x1"), _pos("a2", "0x2")],
    )

    asyncio.run(wr.reconcile_registry(registry))

    assert registry.list_calls == [""]  # one user-wide read, not one (or two) per agent
    assert snapshots["calls"] == [["0x1"], ["0x2"]]  # a3 holds nothing: no fetch for it


def test_reconcile_registry_closes_a_resolved_market_from_that_one_read(snapshots) -> None:
    snapshots["by_cid"] = {"0x1": _resolved("0x1")}
    registry = _Registry([_Cfg("a1")], [_pos("a1", "0x1")])

    asyncio.run(wr.reconcile_registry(registry))

    assert [p.status for p in registry.saved] == ["closed"]
    assert registry.list_calls == [""]


def test_a_failed_user_wide_read_falls_back_to_per_agent_reads(snapshots) -> None:
    snapshots["by_cid"] = {"0x1": _resolved("0x1")}
    registry = _Registry([_Cfg("a1")], [_pos("a1", "0x1")], fail_user_wide=True)

    asyncio.run(wr.reconcile_registry(registry))

    assert [p.status for p in registry.saved] == ["closed"]  # an outage is not "no positions"


def test_active_agents_cost_nothing(snapshots) -> None:
    registry = _Registry([_Cfg("a1", status="Active")], [_pos("a1", "0x1")])

    asyncio.run(wr.reconcile_registry(registry))

    assert registry.list_calls == [] and snapshots["calls"] == []


# ── the throttle ─────────────────────────────────────────────────────────────


def test_an_agent_reconciled_a_moment_ago_is_skipped_before_any_read(snapshots) -> None:
    snapshots["by_cid"] = {"0x1": _open("0x1")}
    registry = _Registry([_Cfg("a1")], [_pos("a1", "0x1")])

    asyncio.run(wr.reconcile_registry(registry))
    reads, fetches = list(registry.list_calls), list(snapshots["calls"])
    asyncio.run(wr.reconcile_registry(registry))  # the next poll, a moment later

    assert registry.list_calls == reads and snapshots["calls"] == fetches


def test_the_throttle_lapses_and_the_agent_is_checked_again(snapshots) -> None:
    snapshots["by_cid"] = {"0x1": _open("0x1")}
    registry = _Registry([_Cfg("a1")], [_pos("a1", "0x1")])
    asyncio.run(wr.reconcile_registry(registry))

    wr._last_reconciled["u1:a1"] = time.monotonic() - 31  # default window is 30 s
    asyncio.run(wr.reconcile_registry(registry))

    assert len(snapshots["calls"]) == 2


def test_a_zero_interval_turns_the_throttle_off(monkeypatch, snapshots) -> None:
    monkeypatch.setenv("RECONCILE_MIN_INTERVAL_S", "0")
    snapshots["by_cid"] = {"0x1": _open("0x1")}
    registry = _Registry([_Cfg("a1")], [_pos("a1", "0x1")])

    asyncio.run(wr.reconcile_registry(registry))
    asyncio.run(wr.reconcile_registry(registry))

    assert len(snapshots["calls"]) == 2


def test_a_reconcile_that_raised_does_not_start_the_throttle(monkeypatch) -> None:
    """Only a completed check counts as "looked at"; a crash must be retried next poll."""

    async def boom(*_args, **_kwargs):
        raise RuntimeError("reconcile crashed")

    monkeypatch.setattr(wr, "_reconcile_agent_body", boom)
    config = _Cfg("a1")

    with pytest.raises(RuntimeError):
        asyncio.run(wr.reconcile_agent(_Registry([config], []), config))

    assert wr.reconcile_due(config)


def test_only_a_check_that_really_looked_starts_the_throttle() -> None:
    config = _Cfg("a1")

    wr.mark_checked(config, {"closed": 0, "skipped": 0}, ids=["0x1"], snapshots={"0x1": {}})
    assert not wr.reconcile_due(config)  # everything asked about came back

    wr._last_reconciled.clear()
    wr.mark_checked(config, {"skipped": 0}, ids=["0x1", "0x2"], snapshots={"0x1": {}})
    assert wr.reconcile_due(config)  # a snapshot is missing: an outage, retry next poll

    wr.mark_checked(config, {"skipped": 1}, ids=["0x1"], snapshots={"0x1": {}})
    assert wr.reconcile_due(config)  # a close that did not persist is retried too

    wr.mark_checked(config, {"skipped": 0}, ids=[], snapshots={})
    assert not wr.reconcile_due(config)  # nothing to look up counts as looked at


def test_a_snapshot_outage_is_retried_on_the_next_poll_not_hidden_by_the_throttle(snapshots) -> None:
    snapshots["by_cid"] = {}  # the fetch swallowed its error and came back empty
    registry = _Registry([_Cfg("a1")], [_pos("a1", "0x1")])

    asyncio.run(wr.reconcile_registry(registry))

    assert wr.reconcile_due(registry.configs[0])
    asyncio.run(wr.reconcile_registry(registry))
    assert len(snapshots["calls"]) == 2  # asked again straight away


def test_a_close_that_failed_to_persist_is_retried_on_the_next_poll(snapshots) -> None:
    class _Boom(_Registry):
        def save_simulated_position(self, position):
            raise RuntimeError("write failed")

    snapshots["by_cid"] = {"0x1": _resolved("0x1")}
    registry = _Boom([_Cfg("a1")], [_pos("a1", "0x1")])

    asyncio.run(wr.reconcile_registry(registry))

    assert registry.saved == [] and wr.reconcile_due(registry.configs[0])


def test_an_agent_whose_positions_cannot_be_read_is_left_alone(snapshots) -> None:
    class _Down(_Registry):
        def list_simulated_positions(self, agent_id="", status=""):
            raise RuntimeError("db down")

    registry = _Down([_Cfg("a1")], [_pos("a1", "0x1")])

    asyncio.run(wr.reconcile_registry(registry))

    assert snapshots["calls"] == []  # not mistaken for "holds nothing"
    assert wr.reconcile_due(registry.configs[0])


def test_the_page_waits_for_the_sweep_when_it_runs_in_this_process(monkeypatch) -> None:
    assert wr.reconcile_request_interval_s() == 30.0

    monkeypatch.setenv("RECONCILE_SWEEP_ENABLED", "1")
    monkeypatch.setenv("RECONCILE_SWEEP_INTERVAL_S", "120")
    assert wr.reconcile_request_interval_s("paper") == 120.0  # a backstop, not a second scheduler

    monkeypatch.setenv("RECONCILE_MIN_INTERVAL_S", "0")
    assert wr.reconcile_request_interval_s("paper") == 0.0  # off stays off


def test_a_live_agent_is_not_made_to_wait_for_a_sweep_that_skips_live(monkeypatch) -> None:
    """The sweep settles paper only by default, so a live agent is settled by page
    load alone; widening its throttle would leave a resolved market unsettled."""
    monkeypatch.setenv("RECONCILE_SWEEP_ENABLED", "1")
    monkeypatch.setenv("RECONCILE_SWEEP_INTERVAL_S", "120")

    assert wr.reconcile_request_interval_s("live") == 30.0
    wr._last_reconciled["u1:a1"] = time.monotonic() - 31
    assert wr.reconcile_due(_Cfg("a1", mode="live"))

    monkeypatch.setenv("RECONCILE_SWEEP_LIVE", "1")  # once the sweep covers live, it may wait
    assert wr.reconcile_request_interval_s("live") == 120.0


# ── the sweep ────────────────────────────────────────────────────────────────


class _Cache:
    def __init__(self, held=True, error=None, script=None):
        self.held, self.error, self.claims = held, error, []
        self.script = list(script or [])  # per-claim answers; then ``held``

    def claim_lease(self, name, holder, ttl):
        self.claims.append((name, holder, ttl))
        if self.error:
            raise self.error
        return self.script.pop(0) if self.script else self.held


@pytest.fixture
def world(monkeypatch, snapshots):
    """Two users' books, an owners listing, and per-user registries."""
    state = {"registries": {}, "owners_calls": []}

    def owners(*, trading_modes):
        state["owners_calls"].append(trading_modes)
        return {
            uid: {c.agent_id for c in reg.configs}
            for uid, reg in state["registries"].items()
        }

    monkeypatch.setattr(sweep, "list_open_position_owners", owners)
    monkeypatch.setattr(sweep, "AgentRegistry", lambda user_id: state["registries"][user_id])
    state["snapshots"] = snapshots
    return state


def test_a_replica_without_the_lease_does_nothing(world) -> None:
    sweeper = sweep.ReconcileSweeper(_Cache(held=False))

    summary = asyncio.run(sweeper.run_cycle())

    assert summary["agents"] == 0 and world["owners_calls"] == []


def test_a_failed_lease_claim_is_survived(world) -> None:
    sweeper = sweep.ReconcileSweeper(_Cache(error=RuntimeError("rpc down")))

    assert asyncio.run(sweeper.run_cycle())["agents"] == 0


def test_the_lease_outlives_a_slow_cycle(monkeypatch, world) -> None:
    monkeypatch.setenv("RECONCILE_SWEEP_INTERVAL_S", "100")
    cache = _Cache()

    asyncio.run(sweep.ReconcileSweeper(cache).run_cycle())

    name, _holder, ttl = cache.claims[0]
    assert name == "reconcile-sweep" and ttl.total_seconds() >= 300


def test_the_sweep_closes_a_resolved_market_nobody_is_looking_at(world) -> None:
    world["snapshots"]["by_cid"] = {"0x1": _resolved("0x1")}
    registry = _Registry([_Cfg("a1")], [_pos("a1", "0x1")])
    world["registries"]["u1"] = registry

    summary = asyncio.run(sweep.ReconcileSweeper(_Cache()).run_cycle())

    assert summary["closed"] == 1 and [p.status for p in registry.saved] == ["closed"]
    assert registry.list_calls == [""]  # one read for the user's whole book
    assert world["snapshots"]["calls"] == [["0x1"]]


def test_one_snapshot_fetch_covers_all_of_a_users_paused_agents(world) -> None:
    world["snapshots"]["by_cid"] = {"0x1": _open("0x1"), "0x2": _open("0x2")}
    registry = _Registry(
        [_Cfg("a1"), _Cfg("a2")], [_pos("a1", "0x1"), _pos("a2", "0x2"), _pos("a2", "0x1")]
    )
    world["registries"]["u1"] = registry

    summary = asyncio.run(sweep.ReconcileSweeper(_Cache()).run_cycle())

    assert summary["agents"] == 2
    assert world["snapshots"]["calls"] == [["0x1", "0x2"]]


def test_the_sweep_leaves_active_agents_to_their_book_worker(world) -> None:
    registry = _Registry([_Cfg("a1", status="Active")], [_pos("a1", "0x1")])
    world["registries"]["u1"] = registry

    summary = asyncio.run(sweep.ReconcileSweeper(_Cache()).run_cycle())

    assert summary["agents"] == 0 and world["snapshots"]["calls"] == []


def test_live_agents_are_not_settled_in_the_background_by_default(world) -> None:
    registry = _Registry([_Cfg("a1", mode="live")], [_pos("a1", "0x1")])
    world["registries"]["u1"] = registry

    summary = asyncio.run(sweep.ReconcileSweeper(_Cache()).run_cycle())

    assert world["owners_calls"] == [("paper",)]  # live rows are not even asked for
    assert summary["agents"] == 0 and registry.saved == []


def test_live_is_swept_only_when_explicitly_enabled(monkeypatch, world) -> None:
    monkeypatch.setenv("RECONCILE_SWEEP_LIVE", "1")
    registry = _Registry([_Cfg("a1", mode="live")], [_pos("a1", "0x1")])
    world["registries"]["u1"] = registry

    asyncio.run(sweep.ReconcileSweeper(_Cache()).run_cycle())

    assert world["owners_calls"] == [("paper", "live")]


def test_an_agent_a_page_request_just_reconciled_is_not_swept_again(world) -> None:
    registry = _Registry([_Cfg("a1")], [_pos("a1", "0x1")])
    world["registries"]["u1"] = registry
    wr.mark_reconciled(registry.configs[0])

    summary = asyncio.run(sweep.ReconcileSweeper(_Cache()).run_cycle())

    assert summary["agents"] == 0 and registry.list_calls == []


def test_one_users_failure_does_not_stop_the_next_users_sweep(world) -> None:
    class _Broken(_Registry):
        def list_agents(self):
            raise RuntimeError("boom")

    world["snapshots"]["by_cid"] = {"0x2": _resolved("0x2")}
    world["registries"]["bad"] = _Broken([_Cfg("b1", user_id="bad")], [], user_id="bad")
    good = _Registry([_Cfg("g1", user_id="good")], [_pos("g1", "0x2", user_id="good")], user_id="good")
    world["registries"]["good"] = good

    summary = asyncio.run(sweep.ReconcileSweeper(_Cache()).run_cycle())

    assert summary["errors"] == 1 and summary["closed"] == 1


def test_a_failed_snapshot_fetch_leaves_the_book_untouched_and_unmarked(world) -> None:
    world["snapshots"]["fail"] = True
    registry = _Registry([_Cfg("a1")], [_pos("a1", "0x1")])
    world["registries"]["u1"] = registry

    summary = asyncio.run(sweep.ReconcileSweeper(_Cache()).run_cycle())

    assert summary["agents"] == 0 and registry.saved == []
    assert wr.reconcile_due(registry.configs[0])  # retried next cycle


def test_one_agents_failure_does_not_starve_the_users_other_agents(monkeypatch, world) -> None:
    world["snapshots"]["by_cid"] = {"0x1": _open("0x1"), "0x2": _resolved("0x2")}
    registry = _Registry(
        [_Cfg("a1"), _Cfg("a2")], [_pos("a1", "0x1"), _pos("a2", "0x2")]
    )
    world["registries"]["u1"] = registry
    real = sweep.reconcile_agent

    async def flaky(reg, config, **kwargs):
        if config.agent_id == "a1":
            raise RuntimeError("close failed")
        return await real(reg, config, **kwargs)

    monkeypatch.setattr(sweep, "reconcile_agent", flaky)

    summary = asyncio.run(sweep.ReconcileSweeper(_Cache()).run_cycle())

    assert summary["errors"] == 1 and summary["closed"] == 1  # a2 was still settled
    assert wr.reconcile_due(registry.configs[0])  # a1 is retried next cycle


def test_the_lease_is_renewed_before_each_user(world) -> None:
    for uid in ("u1", "u2"):
        world["registries"][uid] = _Registry([_Cfg("a-" + uid, user_id=uid)], [], user_id=uid)
    cache = _Cache()

    asyncio.run(sweep.ReconcileSweeper(cache).run_cycle())

    assert len(cache.claims) == 3  # the opening claim, then one renewal per user


def test_a_cycle_stops_when_another_replica_has_taken_the_lease(world) -> None:
    world["snapshots"]["by_cid"] = {"0x1": _resolved("0x1"), "0x2": _resolved("0x2")}
    first = _Registry([_Cfg("a1", user_id="u1")], [_pos("a1", "0x1", user_id="u1")], user_id="u1")
    second = _Registry([_Cfg("a2", user_id="u2")], [_pos("a2", "0x2", user_id="u2")], user_id="u2")
    world["registries"]["u1"], world["registries"]["u2"] = first, second
    cache = _Cache(script=[True, True, False])  # lost it before the second user

    summary = asyncio.run(sweep.ReconcileSweeper(cache).run_cycle())

    assert [p.status for p in first.saved] == ["closed"]
    assert second.saved == [] and summary["users"] == 1


class _Http:
    """A scripted PostgREST for the owners query."""

    def __init__(self, paused, positions):
        self.paused, self.positions, self.calls = paused, positions, []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append((url.rsplit("/", 1)[-1], dict(params)))
        params = dict(params)
        offset, limit = int(params["offset"]), int(params["limit"])
        if url.endswith("agent_registry"):
            rows = [{"user_id": u, "agent_id": a} for u, a in self.paused]
        else:
            wanted = {v.strip('"') for v in params["agent_id"][4:-1].split(",")}
            rows = [{"user_id": u, "agent_id": a} for u, a in self.positions if a in wanted]
        body = rows[offset : offset + limit]

        class _R:
            def raise_for_status(self):
                return None

            def json(self):
                return body

        return _R()


def _owners(monkeypatch, paused, positions, **kwargs):
    import agents.store as store_module

    http = _Http(paused, positions)
    monkeypatch.setattr(store_module, "http_pool", http)
    store = store_module.SupabaseAgentStore("https://example.test", "service-key")
    return store.list_open_position_owners(**kwargs), http


def test_owners_are_found_through_the_paused_agents_not_the_whole_fleet(monkeypatch) -> None:
    owners, http = _owners(
        monkeypatch,
        paused=[("u1", "a1"), ("u2", "a2"), ("u3", "a3")],
        positions=[("u1", "a1"), ("u1", "a1"), ("u3", "a3"), ("u9", "active-agent")],
    )

    assert owners == {"u1": {"a1"}, "u3": {"a3"}}  # a2 holds nothing; the active agent is never asked about
    registry_call, markets_call = http.calls
    assert registry_call[1]["status"] == "neq.Active"
    assert markets_call[1]["agent_id"] == 'in.("a1","a2","a3")'
    assert markets_call[1]["status"] == "eq.open" and markets_call[1]["trading_mode"] == "in.(paper)"


def test_no_positions_are_listed_when_no_agent_is_paused(monkeypatch) -> None:
    owners, http = _owners(monkeypatch, paused=[], positions=[("u1", "a1")])

    assert owners == {} and [c[0] for c in http.calls] == ["agent_registry"]


def test_a_large_paused_fleet_is_looked_up_in_bounded_chunks(monkeypatch) -> None:
    paused = [("u1", f"a{i:04d}") for i in range(250)]

    owners, http = _owners(monkeypatch, paused=paused, positions=[("u1", "a0249")])

    assert owners == {"u1": {"a0249"}}
    assert [c[0] for c in http.calls].count("agent_markets") == 3  # 100 + 100 + 50 agents


def test_the_owners_query_pages_past_the_row_cap(monkeypatch) -> None:
    paused = [(f"u{i}", f"a{i}") for i in range(1500)]

    owners, http = _owners(monkeypatch, paused=paused, positions=[])

    assert [c[0] for c in http.calls].count("agent_registry") == 2  # 1000 + 500
    assert owners == {}


def test_the_owners_query_follows_the_modes_the_sweep_settles(monkeypatch) -> None:
    _owners_, http = _owners(
        monkeypatch, paused=[("u1", "a1")], positions=[], trading_modes=("paper", "live")
    )

    assert http.calls[1][1]["trading_mode"] == "in.(paper,live)"


# ── on / off ─────────────────────────────────────────────────────────────────


def test_the_sweep_is_off_for_a_local_or_test_process() -> None:
    assert wr.reconcile_sweep_enabled() is False


def test_the_sweep_is_on_for_a_named_environment_and_can_be_switched_off(monkeypatch) -> None:
    monkeypatch.setenv("CONDUENCE_ENV", "production")
    assert wr.reconcile_sweep_enabled() is True

    monkeypatch.setenv("RECONCILE_SWEEP_ENABLED", "0")
    assert wr.reconcile_sweep_enabled() is False

    monkeypatch.delenv("RECONCILE_SWEEP_ENABLED")
    monkeypatch.setenv("RECONCILE_SWEEP_INTERVAL_S", "0")
    assert wr.reconcile_sweep_enabled() is False


def test_starting_a_disabled_sweep_creates_no_task() -> None:
    async def go():
        sweep.start_reconcile_sweep()
        return sweep._task

    assert asyncio.run(go()) is None


def test_an_enabled_sweep_starts_and_stops_cleanly(monkeypatch) -> None:
    monkeypatch.setenv("RECONCILE_SWEEP_ENABLED", "1")
    monkeypatch.setattr(sweep, "_sweeper", sweep.ReconcileSweeper(_Cache(held=False)))

    async def go():
        sweep.start_reconcile_sweep()
        assert sweep._task is not None and not sweep._task.done()
        await asyncio.sleep(0)  # let the first cycle run and find no lease
        await sweep.stop_reconcile_sweep()
        return sweep._task

    assert asyncio.run(go()) is None
