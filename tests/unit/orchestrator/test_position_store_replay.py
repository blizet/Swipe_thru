"""Position writes must survive being applied twice.

The run-payload POST applies position patches and can still fail afterwards, and
the sandbox's persist outbox re-posts the identical payload on failure — so every
position write is at-least-once. A close that is not idempotent double-books its
realized P&L into equity, and equity is what Kelly sizes against, so the error
compounds into every later wake instead of showing up as one bad number.
"""
from __future__ import annotations

import pytest

import agents.store as store_module
from agents.store import AgentRegistry, SupabaseAgentStore
from contracts.runtime.position import SimulatedPosition


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakePostgrest:
    """The smallest thing that behaves like agent_markets.

    Models the one property the real table has that matters here: the unique
    index is ``where status <> 'closed'``, so duplicate CLOSED rows are legal
    and nothing at the database level will catch them.
    """

    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.get_failures = 0
        self.post_status = 201
        #: (method, params-or-json) for every agent_markets request, in order.
        self.calls = []

    def count(self, method):
        return sum(1 for m, _ in self.calls if m == method)

    # -- httpx surface ----------------------------------------------------
    def get(self, url, headers=None, params=None, timeout=None):
        params = params or {}
        if url.endswith("agent_registry"):
            return _Resp([{"trading_mode": "paper"}])
        if self.get_failures:
            self.get_failures -= 1
            raise RuntimeError("network blip")
        self.calls.append(("GET", dict(params)))
        return _Resp(self._select(params))

    def post(self, url, headers=None, params=None, json=None, timeout=None):
        self.calls.append(("POST", list(json or [])))
        if self.post_status >= 400:
            return _Resp([], status_code=self.post_status)
        on_conflict = (params or {}).get("on_conflict")
        seen = set()
        for row in json or []:
            key = row.get(on_conflict) if on_conflict else None
            # Postgres: one statement may not upsert the same row twice.
            assert key is None or key not in seen, f"duplicate {on_conflict} in one batch"
            seen.add(key)
            for i, existing in enumerate(self.rows):
                if key is not None and existing.get(on_conflict) == key:
                    self.rows[i] = {**existing, **row}  # merge-duplicates
                    break
            else:
                self.rows.append(dict(row))
        return _Resp([], status_code=201)

    def delete(self, url, headers=None, params=None, timeout=None):
        params = params or {}
        self.calls.append(("DELETE", dict(params)))
        doomed = self._select(params)
        self.rows = [r for r in self.rows if r not in doomed]
        return _Resp([], status_code=204)

    # -- helpers ----------------------------------------------------------
    def _select(self, params):
        out = []
        for row in self.rows:
            if all(self._match(row, k, v) for k, v in params.items()):
                out.append(row)
        # PostgREST applies the offset before the limit.
        out = out[int(params.get("offset") or 0):]
        limit = params.get("limit")
        return out[: int(limit)] if limit else out

    @staticmethod
    def _match(row, key, value):
        if key in {"select", "limit", "order", "offset"}:
            return True
        value = str(value)
        if value.startswith("eq."):
            return str(row.get(key) or "") == value[3:]
        if value.startswith("neq."):
            return str(row.get(key) or "") != value[4:]
        if value.startswith("ilike."):
            return str(row.get(key) or "").lower() == value[6:].lower()
        if value.startswith("in.(") and value.endswith(")"):
            wanted = {v.strip().strip('"') for v in value[4:-1].split(",") if v.strip()}
            return str(row.get(key) or "") in wanted
        return True

    @property
    def closed(self):
        return [r for r in self.rows if r.get("status") == "closed"]


@pytest.fixture
def store(monkeypatch):
    fake = FakePostgrest()
    monkeypatch.setattr(store_module, "http_pool", fake)
    s = SupabaseAgentStore("https://example.test", "service-key")
    s.fake = fake  # type: ignore[attr-defined]
    return s


@pytest.fixture
def registry(store, monkeypatch):
    monkeypatch.setattr(store_module, "_store", store)
    r = AgentRegistry("u1")
    r.fake = store.fake  # type: ignore[attr-defined]
    return r


def _position(**kw):
    base = dict(
        user_id="u1",
        agent_id="agent-1",
        condition_id="0x1",
        title="Will X?",
        side="yes",
        stake_usd=200.0,
        entry_price=0.30,
        status="open",
    )
    base.update(kw)
    return SimulatedPosition(**base)


def test_a_replayed_close_does_not_book_the_pnl_twice(store) -> None:
    pos = _position()
    store.upsert_simulated_position(pos)
    assert len(store.fake.rows) == 1

    pos.status = "closed"
    pos.exit_price = 0.0
    pos.realized_pnl_usd = -200.0
    store.upsert_simulated_position(pos)
    store.upsert_simulated_position(pos)  # the outbox replays the same payload

    assert len(store.fake.closed) == 1
    assert sum(r["realized_pnl_usd"] for r in store.fake.closed) == -200.0


def test_a_replayed_close_whose_row_adopted_a_different_id_inserts_nothing(
    store,
) -> None:
    """The case that actually bites, and the reason ids can differ at all.

    A position opened inside a sandbox adopts the watchlist row's stable
    ``mkt-<sha1>`` market_id in the database, while the sandbox's local book
    keeps carrying the DTO's own ``sim-<uuid>``. The first close still lands —
    it is found by condition_id — but the replay looks for a non-closed row,
    finds none, and used to insert a second closed row under ``sim-<uuid>``.
    """
    store.fake.rows.append(
        {
            "market_id": "mkt-stable00000000",
            "user_id": "u1",
            "agent_id": "agent-1",
            "condition_id": "0x1",
            "title": "Will X?",
            "status": "open",
            "stake_usd": 200.0,
            "entry_price": 0.30,
        }
    )
    pos = _position(
        position_id="sim-abcdef123456",
        status="closed",
        exit_price=0.0,
        realized_pnl_usd=-200.0,
    )

    store.upsert_simulated_position(pos)  # lands on the mkt- row by condition_id
    assert [r["market_id"] for r in store.fake.closed] == ["mkt-stable00000000"]

    store.upsert_simulated_position(pos)  # replay: must not create sim-abcdef123456
    assert len(store.fake.closed) == 1
    assert sum(r["realized_pnl_usd"] for r in store.fake.closed) == -200.0


def test_a_close_never_invents_a_position_that_was_never_opened(store) -> None:
    store.upsert_simulated_position(
        _position(status="closed", exit_price=0.0, realized_pnl_usd=-200.0)
    )
    assert store.fake.rows == []


def test_a_lookup_failure_does_not_drop_a_legitimate_close(store) -> None:
    """The refusal must fail closed. Dropping a close on a network blip loses
    the realized P&L permanently; an unnecessary upsert is idempotent."""
    pos = _position()
    store.upsert_simulated_position(pos)
    pos.status = "closed"
    pos.exit_price = 0.0
    pos.realized_pnl_usd = -200.0

    store.fake.get_failures = 2  # both the find and the market_id existence check
    store.upsert_simulated_position(pos)

    assert len(store.fake.closed) == 1


def test_an_open_position_still_adopts_its_watchlist_row(store) -> None:
    """No regression on the deliberate merge: a watchlist row and the position
    that fills it share one row, so the watchlist does not strand a duplicate."""
    store.fake.rows.append(
        {
            "market_id": "mkt-stable00000000",
            "user_id": "u1",
            "agent_id": "agent-1",
            "condition_id": "0x1",
            "title": "Will X?",
            "status": "watching",
        }
    )
    store.upsert_simulated_position(_position(position_id="sim-abcdef123456"))

    assert len(store.fake.rows) == 1
    assert store.fake.rows[0]["market_id"] == "mkt-stable00000000"
    assert store.fake.rows[0]["status"] == "open"


# ---------------------------------------------------------------------------
# apply_position_patch: sparse-patch hydration
#
# Position patches (loop.record) are deliberately sparse — a close carries
# only exit_price/exit_at/exit_reason/.../last_mark_price/last_checked_at
# plus an identity header, never the ~20 other columns. AgentRegistry.
# apply_position_patch has to fill those in from the stored row before
# writing, or every close/adjust blanks provenance (market_url, source_goal,
# entry_conditions, current_conviction, entry_run_id, ...) back to
# defaults. This is the regression guard for the whole change: it must start
# from a SLIM patch, not a full-row fixture — a full-row fixture would pass
# even with a broken hydration merge.
# ---------------------------------------------------------------------------

_PROVENANCE_FIELDS = (
    "market_url",
    "platform",
    "entry_at",
    "added_at",
    "source_goal",
    "entry_conditions",
    "current_conviction",
    "entry_run_id",
)


def _slim_close_patch(position_id, condition_id, *, agent_id="agent-1") -> dict:
    """Exactly the shape _close_paper_positions now builds — header + 9 columns."""
    return {
        "_kind": "close",
        "position_id": position_id,
        "condition_id": condition_id,
        "status": "closed",
        "user_id": "u1",
        "agent_id": agent_id,
        "trigger_id": "trig-1",
        "exit_price": 0.72,
        "exit_at": 1_700_000_000_000,
        "exit_reason": "thesis_played_out",
        "exit_criteria_met": [{"type": "agent_judgement", "reason": "thesis_played_out"}],
        "realized_pnl_usd": 140.0,
        "realized_pnl_pct": 70.0,
        "exit_run_id": "dec-close-1",
        "last_mark_price": 0.72,
        "last_checked_at": 1_700_000_000_000,
    }


def test_apply_position_patch_hydrates_a_close_from_a_slim_patch(registry) -> None:
    opened = _position(
        position_id="sim-open-1",
        market_url="https://polymarket.com/x",
        source_goal="hormuz watch",
        entry_conditions=[{"type": "trigger_wake", "summary": "event-driven"}],
        current_conviction=0.8,
        entry_run_id="dec-open-1",
    )
    registry.apply_position_patch(
        {
            "_kind": "open",
            **opened.to_dict(),
        }
    )
    assert len(registry.fake.rows) == 1
    stored = registry.fake.rows[0]

    patch = _slim_close_patch("sim-open-1", "0x1")
    assert set(patch) - {"_kind"} == {
        "position_id", "condition_id", "status", "user_id", "agent_id", "trigger_id",
        "exit_price", "exit_at", "exit_reason", "exit_criteria_met",
        "realized_pnl_usd", "realized_pnl_pct", "exit_run_id",
        "last_mark_price", "last_checked_at",
    }
    registry.apply_position_patch(patch)

    assert len(registry.fake.closed) == 1
    closed_row = registry.fake.closed[0]
    for field in _PROVENANCE_FIELDS:
        assert closed_row[field] == stored[field], field
    assert closed_row["realized_pnl_usd"] == 140.0
    assert closed_row["exit_reason"] == "thesis_played_out"


def test_apply_position_patch_replayed_close_does_not_re_blank_provenance(registry) -> None:
    """The gap the plan's own hydration draft missed: a replay finds the row
    already CLOSED, not open — hydration must still find it there, or the
    second application defaults every column the patch didn't carry."""
    opened = _position(
        position_id="sim-open-2",
        condition_id="0x2",
        market_url="https://polymarket.com/y",
        source_goal="hormuz watch",
        entry_conditions=[{"type": "trigger_wake", "summary": "event-driven"}],
        current_conviction=0.6,
        entry_run_id="dec-open-2",
    )
    registry.apply_position_patch({"_kind": "open", **opened.to_dict()})
    stored = dict(registry.fake.rows[0])

    patch = _slim_close_patch("sim-open-2", "0x2")
    registry.apply_position_patch(patch)
    registry.apply_position_patch(patch)  # the outbox replays the same payload

    assert len(registry.fake.closed) == 1
    closed_row = registry.fake.closed[0]
    for field in _PROVENANCE_FIELDS:
        assert closed_row[field] == stored[field], field
    assert closed_row["realized_pnl_usd"] == 140.0


def test_apply_position_patch_adjust_leaves_other_columns_untouched(registry) -> None:
    opened = _position(
        position_id="sim-open-3",
        condition_id="0x3",
        market_url="https://polymarket.com/z",
        entry_price=0.40,
    )
    registry.apply_position_patch({"_kind": "open", **opened.to_dict()})
    stored = dict(registry.fake.rows[0])

    registry.apply_position_patch(
        {
            "_kind": "adjust",
            "position_id": "sim-open-3",
            "condition_id": "0x3",
            "status": "open",
            "user_id": "u1",
            "agent_id": "agent-1",
            "trigger_id": "trig-2",
            "exit_plan": [{"type": "stop_loss", "threshold": 0.30, "description": "widened"}],
        }
    )
    assert len(registry.fake.rows) == 1
    row = registry.fake.rows[0]
    assert row["exit_plan"] == [
        {"type": "stop_loss", "threshold": 0.30, "description": "widened"}
    ]
    assert row["entry_price"] == stored["entry_price"]
    assert row["market_url"] == stored["market_url"]
    assert row["status"] == "open"


def test_position_writes_invalidate_the_registry_list_cache(registry) -> None:
    """Open, close, and adjust writes must not leave a 45s stale panel cache."""
    key = store_module._list_cache_key(registry)

    def prime() -> None:
        store_module._list_cache[key] = (0.0, [])

    position = _position(position_id="sim-cache")
    prime()
    registry.open_simulated_position(position)
    assert key not in store_module._list_cache

    prime()
    position.entry_price = 0.31
    registry.save_simulated_position(position)
    assert key not in store_module._list_cache

    prime()
    registry.apply_position_patch(
        {
            "_kind": "adjust",
            "position_id": "sim-cache",
            "condition_id": "0x1",
            "status": "open",
            "agent_id": "agent-1",
            "exit_plan": [{"type": "stop_loss", "threshold": 0.20}],
        }
    )
    assert key not in store_module._list_cache


# ── watchlist writes: one request, not one per market ────────────────────────


def _watch_row(market_id, cid, title, status="watching"):
    return {
        "market_id": market_id,
        "user_id": "u1",
        "agent_id": "agent-1",
        "condition_id": cid,
        "title": title,
        "status": status,
    }


def test_replacing_a_watchlist_is_one_upsert_and_one_delete(store) -> None:
    from agents.config import OpenMarket

    store.fake.rows = [
        _watch_row("m1", "0x1", "One"),
        _watch_row("m2", "0x2", "Two"),
        _watch_row("m3", "0x3", "Three"),
        _watch_row("m4", "0x4", "Four", status="open"),
    ]

    store.replace_agent_open_markets(
        "u1", "agent-1", [OpenMarket("0x1", "One"), OpenMarket("0x5", "Five")]
    )

    assert store.fake.count("POST") == 1
    assert store.fake.count("DELETE") == 1
    by_id = {r["market_id"]: r for r in store.fake.rows}
    # The kept market reuses its row id; the dropped watching rows are gone;
    # an open position is never deleted even though it left the watchlist.
    assert "m1" in by_id and "m4" in by_id
    assert "m2" not in by_id and "m3" not in by_id
    assert by_id["m4"]["status"] == "open"
    assert len(by_id) == 3 and any(r["condition_id"] == "0x5" for r in by_id.values())


def test_an_unchanged_empty_watchlist_sends_nothing(store) -> None:
    store.replace_agent_open_markets("u1", "agent-1", [])

    assert store.fake.count("POST") == 0
    assert store.fake.count("DELETE") == 0


def test_the_same_market_listed_twice_is_one_row_in_the_batch(store) -> None:
    from agents.config import OpenMarket

    # The fake asserts a batch never carries a market_id twice, as Postgres does.
    store.replace_agent_open_markets(
        "u1", "agent-1", [OpenMarket("0x7", "Seven"), OpenMarket("0x7", "Seven")]
    )

    assert store.fake.count("POST") == 1
    assert len(store.fake.rows) == 1


def test_a_large_watchlist_is_written_in_bounded_chunks(store) -> None:
    from agents.config import OpenMarket

    markets = [OpenMarket(f"0x{i}", f"Market {i}") for i in range(450)]
    store.replace_agent_open_markets("u1", "agent-1", markets)

    assert store.fake.count("POST") == 3  # 200 + 200 + 50
    assert len(store.fake.rows) == 450


def test_dropping_many_markets_deletes_in_bounded_chunks(store) -> None:
    store.fake.rows = [_watch_row(f"m{i}", f"0x{i}", f"T{i}") for i in range(250)]

    store.replace_agent_open_markets("u1", "agent-1", [])

    assert store.fake.count("DELETE") == 3  # 100 + 100 + 50
    assert store.fake.rows == []


def test_a_conflicting_batch_is_reported_as_an_agent_store_error(store) -> None:
    from agents.config import OpenMarket
    from agents.store import AgentStoreError

    store.fake.post_status = 409
    with pytest.raises(AgentStoreError, match="already on this agent"):
        store.replace_agent_open_markets("u1", "agent-1", [OpenMarket("0x1", "One")])


def test_in_filter_quotes_ids_that_contain_special_characters() -> None:
    from agents.store import _postgrest_in

    assert _postgrest_in(["a", "b"]) == 'in.("a","b")'
    assert _postgrest_in(['we"ird']) == 'in.("we\\"ird")'


# ── positions: a user-wide read must page past PostgREST's row cap ───────────


def test_a_user_wide_positions_read_pages_past_the_row_cap(store) -> None:
    from agents.store import _sim_position_row

    store.fake.rows = [
        _sim_position_row(
            _position(agent_id=f"agent-{i % 3}", condition_id=f"0x{i}", title=f"T{i}")
        )
        for i in range(2500)
    ]

    got = store.load_simulated_positions("u1")

    assert len(got) == 2500
    assert len({p.condition_id for p in got}) == 2500  # no row read twice or dropped
    assert store.fake.count("GET") == 3  # 1000 + 1000 + 500


# ── open-markets view: one positions read and one runs read for every agent ──


class _StubRegistry:
    def __init__(self, positions):
        self.positions = positions
        self.calls = []

    def list_simulated_positions(self, *, agent_id="", status=""):
        self.calls.append(agent_id)
        return [p for p in self.positions if not agent_id or p.agent_id == agent_id]


def test_the_open_markets_view_reads_positions_once_for_all_agents() -> None:
    from agents.config import AgentConfig
    from agents.deploy import build_open_markets_by_agent

    agents = [
        AgentConfig(user_id="u1", agent_id=f"agent-{i}", name=f"Bot{i}") for i in range(3)
    ]
    registry = _StubRegistry(
        [
            _position(agent_id="agent-0", condition_id="0xa", title="A"),
            _position(agent_id="agent-1", condition_id="0xb", title="B"),
            _position(
                agent_id="agent-1",
                condition_id="0xc",
                title="C",
                status="closed",
                realized_pnl_usd=5.0,
            ),
        ]
    )

    rows = build_open_markets_by_agent(agents, registry)

    assert registry.calls == [""]  # one user-wide read, not one per agent
    by_id = {r["agent"]["agent_id"]: r for r in rows}
    assert [m["condition_id"] for m in by_id["agent-0"]["markets"]] == ["0xa"]
    assert [m["condition_id"] for m in by_id["agent-1"]["markets"]] == ["0xb"]
    assert [t["condition_id"] for t in by_id["agent-1"]["closed_trades"]] == ["0xc"]
    assert by_id["agent-2"]["markets"] == [] and by_id["agent-2"]["closed_trades"] == []


class _StubLedger:
    """Answers like list_runs: this agent's runs, newest first, within the limit."""

    def __init__(self, runs=(), fail_for=()):
        self.runs = list(runs)
        self.fail_for = set(fail_for)
        self.calls = []

    def list_runs(self, user_id, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("agent_id") in self.fail_for:
            raise RuntimeError("down")
        rows = [r for r in self.runs if not kwargs.get("agent_id") or r.agent_id == kwargs["agent_id"]]
        return rows[: kwargs["limit"]] if kwargs.get("limit") is not None else rows


def _run(run_id, agent_id, action="ignore_event", status="completed"):
    from contracts.runtime.run import OrchestratorRun

    return OrchestratorRun.from_dict(
        {
            "run_id": run_id,
            "user_id": "u1",
            "agent_id": agent_id,
            "action": action,
            "status": status,
            "created_at": "2026-11-21T00:00:00+00:00",
        }
    )


def test_rejected_events_are_one_bounded_read_per_live_agent(monkeypatch) -> None:
    import persistence
    from agents.deploy import attach_rejected_markets

    ledger = _StubLedger(
        [
            _run("r1", "agent-0"),
            _run("r2", "agent-1", "avoid_market"),
            _run("r3", "agent-0"),
            _run("r4", "agent-1", "enter_position"),  # not a rejection
            _run("g1", "deleted-agent"),  # its agent is gone; its runs are never fetched
        ]
    )
    monkeypatch.setattr(persistence, "get_ledger", lambda: ledger)
    view = [
        {"agent": {"agent_id": "agent-0"}},
        {"agent": {"agent_id": "agent-1"}},
        {"agent": {}},
    ]

    out = attach_rejected_markets(view, user_id="u1")

    assert sorted(c["agent_id"] for c in ledger.calls) == ["agent-0", "agent-1"]
    for call in ledger.calls:  # bounded and filtered by the database, not whole histories
        assert call["limit"] == 500 and call["rejected_only"] is True
    assert [r["run_id"] for r in out[0]["rejected_markets"]] == ["r1", "r3"]
    assert [r["run_id"] for r in out[1]["rejected_markets"]] == ["r2"]
    assert out[2]["rejected_markets"] == []


def test_an_agent_keeps_only_its_newest_rejected_events(monkeypatch) -> None:
    import persistence
    from agents.deploy import _rejected_markets_for_agent

    ledger = _StubLedger([_run(f"r{i}", "agent-0") for i in range(5)])
    monkeypatch.setattr(persistence, "get_ledger", lambda: ledger)

    out = _rejected_markets_for_agent("u1", "agent-0", limit=2)

    assert [r["run_id"] for r in out] == ["r0", "r1"]  # runs arrive newest first
    assert ledger.calls[0]["limit"] == 2  # the cap reaches the database


def test_one_agents_failed_read_does_not_blank_the_others(monkeypatch) -> None:
    import persistence
    from agents.deploy import attach_rejected_markets

    ledger = _StubLedger([_run("r1", "agent-0"), _run("r2", "agent-1")], fail_for={"agent-1"})
    monkeypatch.setattr(persistence, "get_ledger", lambda: ledger)
    view = [{"agent": {"agent_id": "agent-0"}}, {"agent": {"agent_id": "agent-1"}}]

    out = attach_rejected_markets(view, user_id="u1")

    assert [r["run_id"] for r in out[0]["rejected_markets"]] == ["r1"]
    assert out[1]["rejected_markets"] == []


def test_the_supabase_ledger_pushes_the_rejected_filter_before_the_limit(monkeypatch) -> None:
    from persistence.ledger import SupabaseLedger

    sent = []
    ledger = SupabaseLedger("https://example.test", "service-key")
    monkeypatch.setattr(ledger, "_get", lambda table, params: sent.append(params) or [])

    ledger.list_runs("u1", agent_id="a1", limit=500, slim=True, rejected_only=True)
    ledger.list_runs("u1", agent_id="a1", limit=500, slim=True)

    assert sent[0]["or"] == "(action.in.(ignore_event,avoid_market),status.eq.ignored,execution_outcome->>status.eq.rejected)"
    assert sent[0]["limit"] == "500" and sent[0]["agent_id"] == "eq.a1"
    assert "or" not in sent[1]


def test_the_local_ledger_filters_rejections_before_it_applies_the_limit(tmp_path) -> None:
    """Otherwise 500 newest wakes that all entered a position would show no rejections."""
    from persistence.ledger import JsonFileLedger

    ledger = JsonFileLedger(tmp_path)
    rows = [
        {"run_id": f"enter{i}", "user_id": "u1", "agent_id": "a1", "action": "enter_position",
         "created_at": f"2026-11-21T00:00:{59 - i:02d}+00:00"}
        for i in range(5)
    ] + [
        {"run_id": "skip", "user_id": "u1", "agent_id": "a1", "action": "ignore_event",
         "created_at": "2026-11-20T00:00:00+00:00"},
        {"run_id": "other-user", "user_id": "u2", "agent_id": "a1", "action": "ignore_event",
         "created_at": "2026-11-21T00:00:00+00:00"},
    ]
    ledger._write("runs", rows)

    only = ledger.list_runs("u1", agent_id="a1", limit=2, rejected_only=True)
    everything = ledger.list_runs("u1", agent_id="a1", limit=2)

    assert [r.run_id for r in only] == ["skip"]
    assert [r.run_id for r in everything] == ["enter0", "enter1"]


def test_both_ledgers_and_the_panel_agree_on_what_a_rejection_is() -> None:
    from agents.deploy import _REJECT_ACTIONS
    from persistence.ledger import REJECTED_ACTIONS, REJECTED_STATUS

    assert set(REJECTED_ACTIONS) == set(_REJECT_ACTIONS)
    assert REJECTED_STATUS == "ignored"


def test_racing_threads_probe_the_ledger_once(monkeypatch) -> None:
    """get_ledger() probes the table over the network on first use; N threads must
    share that one probe instead of each running their own."""
    import threading
    import time

    import persistence.ledger as ledger_module

    probes = []

    def slow_probe():
        probes.append(1)
        time.sleep(0.05)  # long enough for every thread to arrive while it runs
        return object()

    monkeypatch.setattr(ledger_module, "_ledger", None)
    monkeypatch.setattr(ledger_module, "_default_ledger", slow_probe)
    got = []
    threads = [threading.Thread(target=lambda: got.append(ledger_module.get_ledger())) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(probes) == 1
    assert len({id(x) for x in got}) == 1


def test_every_request_reuses_one_reader_pool(monkeypatch) -> None:
    import persistence
    from agents import deploy

    monkeypatch.setattr(deploy, "_rejected_pool", None)
    monkeypatch.setattr(persistence, "get_ledger", lambda: _StubLedger([_run("r1", "agent-0")]))

    def view():
        return [{"agent": {"agent_id": "agent-0"}}, {"agent": {"agent_id": "agent-1"}}]

    deploy.attach_rejected_markets(view(), user_id="u1")
    first = deploy._rejected_pool
    deploy.attach_rejected_markets(view(), user_id="u1")

    assert first is not None and deploy._rejected_pool is first  # not rebuilt per request
    assert first._max_workers == deploy._REJECTED_READ_WORKERS


@pytest.mark.parametrize("closed_first", [True, False])
def test_a_market_with_a_closed_and_an_open_row_rewatches_the_open_one(
    store, closed_first: bool
) -> None:
    """Regression: a paper close beside the live position on one market. The
    sync kept whichever row came back last; when that was the closed row it
    re-watched it under its own id, which hit the "status <> 'closed'" unique
    index (409) and failed every settings save of the agent."""
    from agents.config import OpenMarket

    closed = _watch_row("m-paper", "0x9", "Nine", status="closed")
    live = _watch_row("m-live", "0x9", "Nine", status="open")
    store.fake.rows = [closed, live] if closed_first else [live, closed]

    store.replace_agent_open_markets("u1", "agent-1", [OpenMarket("0x9", "Nine")])

    by_id = {r["market_id"]: r for r in store.fake.rows}
    assert by_id["m-paper"]["status"] == "closed", "a finished trade was re-watched"
    assert by_id["m-live"]["status"] == "open"
    posted = [row["market_id"] for _method, batch in store.fake.calls if _method == "POST" for row in batch]
    assert posted == ["m-live"]
