"""Restart-requeue idempotency checks for the orchestration ledger."""
from __future__ import annotations

import pytest

from persistence.ledger import JsonFileLedger


@pytest.fixture
def ledger(tmp_path) -> JsonFileLedger:
    return JsonFileLedger(root=tmp_path)


def _run_row(*, trigger_id: str, event_id: str) -> dict:
    return {
        "run_id": f"run-{event_id}",
        "user_id": "u1",
        "agent_id": "agent-1",
        "trigger_id": trigger_id,
        "event_id": event_id,
        "kind": "trigger",
        "source": "test",
        "status": "completed",
        "final_action": "ignore_event",
    }


def test_get_runs_existing_empty_pairs_returns_empty_set(ledger) -> None:
    assert ledger.get_runs_existing([]) == set()


def test_get_runs_existing_finds_a_persisted_run(ledger) -> None:
    ledger._write("runs", [_run_row(trigger_id="t1", event_id="e1")])
    result = ledger.get_runs_existing([("t1", "e1"), ("t2", "e2")])
    assert result == {("t1", "e1")}


def test_get_runs_existing_does_not_match_across_different_trigger_ids(ledger) -> None:
    ledger._write("runs", [_run_row(trigger_id="t-other", event_id="e1")])
    result = ledger.get_runs_existing([("t1", "e1")])
    assert result == set()


def test_get_runs_existing_ignores_pairs_with_no_event_id(ledger) -> None:
    ledger._write("runs", [_run_row(trigger_id="t1", event_id="e1")])
    result = ledger.get_runs_existing([("t1", ""), ("t1", "e1")])
    assert result == {("t1", "e1")}


def test_tool_call_record_round_trip_preserves_loop_lifecycle_fields() -> None:
    from contracts.runtime.run import ToolCallRecord

    original = ToolCallRecord(
        tool_call_id="tc-1",
        run_id="run-1",
        user_id="u1",
        agent_id="agent-1",
        trigger_id="trig-1",
        tool_name="websearch",
        pass_no=3,
        round_no=3,
        launched_pass=1,
        status="completed_too_late",
        skip_reason="research_completed_too_late",
    )

    restored = ToolCallRecord.from_dict(original.to_dict())
    assert restored.to_dict() == original.to_dict()


def test_tool_call_record_round_trip_preserves_memory_search() -> None:
    from contracts.runtime.run import ToolCallRecord

    original = ToolCallRecord(
        tool_call_id="tc-1",
        run_id="run-1",
        user_id="u1",
        agent_id="agent-1",
        trigger_id="trig-1",
        tool_name="search_memory_graph",
        memory_search={"query": "reserve audit", "edges": [{"fact": "f"}], "nodes": []},
    )

    restored = ToolCallRecord.from_dict(original.to_dict())
    assert restored.memory_search == original.memory_search


def test_tool_call_write_drops_only_an_unmigrated_memory_search_column(monkeypatch) -> None:
    """A schema without ``memory_search`` must keep the rows and CPU accounting."""
    from persistence.ledger import SupabaseLedger

    ledger = SupabaseLedger("https://example.test", "service-key")
    attempts: list[list[dict]] = []

    def fake_upsert(table: str, rows: list[dict], *, on_conflict: str) -> None:
        attempts.append([dict(r) for r in rows])
        if len(attempts) == 1:
            raise RuntimeError("400 PGRST204 Could not find the 'memory_search' column")

    monkeypatch.setattr(ledger, "_upsert_many", fake_upsert)
    ledger._upsert_tool_calls(
        [{"tool_call_id": "tc-1", "resource_usage": {"cpu_total_ms": 1.0}, "memory_search": {"query": "q"}}]
    )

    assert [sorted(rows[0]) for rows in attempts] == [
        ["memory_search", "resource_usage", "tool_call_id"],
        ["resource_usage", "tool_call_id"],
    ]


def test_orchestrator_run_round_trip_preserves_newsliquid_event_to_wake_start_ms() -> None:
    from contracts.runtime.run import OrchestratorRun

    original = OrchestratorRun(
        run_id="run-1",
        user_id="u1",
        agent_id="agent-1",
        trigger_id="t1",
        event_id="e1",
        utc_now="2026-01-01T00:00:00Z",
        event_details={"newsliquid_event_to_wake_start_ms": 12_345},
    )
    restored = OrchestratorRun.from_dict(original.to_dict())
    assert restored.event_details["newsliquid_event_to_wake_start_ms"] == 12_345


def test_the_langsmith_trace_id_was_dropped_before_it_reached_its_column() -> None:
    """``orchestrator_runs.langsmith_trace_id`` read NULL for every run: the
    contract had no such field, so ``from_dict`` dropped what the worker sent.
    The attempt and worker-generation ids cross the same boundary."""
    from contracts.runtime.run import OrchestratorRun

    sent = {
        "run_id": "run-1",
        "user_id": "u1",
        "agent_id": "agent-1",
        "trigger_id": "t1",
        "event_id": "ev-1",
        "utc_now": "2026-01-01T00:00:00Z",
        "langsmith_trace_id": "ls-123",
        "attempt_id": "att-2",
        "worker_generation": "gen-9",
        "error_class": "timed_out",
    }
    run = OrchestratorRun.from_dict(OrchestratorRun.from_dict(sent).to_dict())
    row = run.to_db_dict()

    assert (run.langsmith_trace_id, run.attempt_id, run.worker_generation, run.error_class) == (
        "ls-123",
        "att-2",
        "gen-9",
        "timed_out",
    )
    assert row["langsmith_trace_id"] == "ls-123"
    assert row["attempt_id"] == "att-2"
    assert "attempt_id" not in OrchestratorRun.from_dict({**sent, "attempt_id": ""}).to_db_dict()


def test_a_redelivered_run_never_wrote_the_children_its_first_attempt_lost(monkeypatch) -> None:
    """A child write that failed was logged and swallowed, and a re-delivery
    returned early on the existing run, so the gap was permanent. Now the
    failure surfaces (the worker re-delivers) and the re-delivery fills it."""
    from contracts.runtime.run import DecisionRecord, OrchestratorRun, RunPayload
    from persistence.ledger import ChildWriteError, SupabaseLedger

    ledger = SupabaseLedger.__new__(SupabaseLedger)
    stored: dict[str, OrchestratorRun] = {}
    decisions: list[str] = []
    fail_decisions = [True]

    def insert(table, row):
        return row, True

    def upsert(table, row, *, on_conflict):
        if table == "orchestrator_decisions":
            if fail_decisions[0]:
                raise OSError("connection reset")  # not a RuntimeError
            decisions.append(row["decision_id"])
        return row

    monkeypatch.setattr(ledger, "_insert", insert)
    monkeypatch.setattr(ledger, "_upsert", upsert)
    monkeypatch.setattr(ledger, "_upsert_many", lambda *a, **k: [])
    monkeypatch.setattr(ledger, "get_trigger_state", lambda *_a: None)
    monkeypatch.setattr(ledger, "upsert_trigger_state", lambda state: state)
    monkeypatch.setattr(ledger, "get_run_by_event", lambda t, e: stored.get(e))
    payload = RunPayload(
        run=OrchestratorRun(
            run_id="run-1",
            user_id="u1",
            agent_id="agent-1",
            trigger_id="t1",
            event_id="ev-1",
            utc_now="2026-01-01T00:00:00Z",
        ),
        decision=DecisionRecord.from_dict(
            {"decision_id": "dec-1", "run_id": "run-1", "action": "ignore_event"}
        ),
    )

    with pytest.raises(ChildWriteError):
        ledger.persist_run_payload(payload)
    stored["ev-1"] = payload.run
    fail_decisions[0] = False
    ledger.persist_run_payload(payload)

    assert decisions == ["dec-1"]


def test_db_row_reports_the_runs_outcome_and_its_real_start() -> None:
    """Regression: every persisted run read as mid-flight, and ended before it began.

    ``orchestrator_runs.run_status`` defaults to 'processing' and
    ``started_at`` defaults to now(); the writer sent neither. The row is only
    written once the wake is over, so the defaults meant every run on record
    stayed 'processing' forever with a completed_at earlier than its
    INSERT-stamped started_at.
    """
    from contracts.runtime.run import OrchestratorRun

    started = "2026-09-20T11:38:00Z"
    finished = "2026-09-20T11:38:12Z"
    ok = OrchestratorRun(
        run_id="run-1",
        user_id="u1",
        agent_id="agent-1",
        trigger_id="t1",
        event_id="e1",
        utc_now=started,
        created_at=started,
        completed_at=finished,
    ).to_db_dict()
    assert ok["run_status"] == "completed"
    assert ok["started_at"] == started
    assert ok["started_at"] <= ok["completed_at"]

    rejected = OrchestratorRun(
        run_id="run-2",
        user_id="u1",
        agent_id="agent-1",
        trigger_id="t1",
        event_id="e2",
        utc_now=started,
        created_at=started,
        completed_at=finished,
        error="Agent fasdjna is not Active (status=Testing).",
    ).to_db_dict()
    assert rejected["run_status"] == "failed"

    # No start stamp: omit the key so the NOT NULL column keeps its default
    # rather than receiving an empty string.
    unstamped = OrchestratorRun(
        run_id="run-3",
        user_id="u1",
        agent_id="agent-1",
        trigger_id="t1",
        event_id="e3",
        utc_now=started,
    ).to_db_dict()
    assert "started_at" not in unstamped


def test_research_and_book_event_ids_both_insert(ledger) -> None:
    from contracts.runtime.run import OrchestratorRun, RunPayload

    def payload(event_id: str) -> RunPayload:
        return RunPayload(
            run=OrchestratorRun(
                run_id=f"run-{event_id}",
                user_id="u1",
                agent_id="agent-1",
                trigger_id="t1",
                event_id=event_id,
                utc_now="2026-01-01T00:00:00Z",
            )
        )

    research = ledger.persist_run_payload(payload("ev-1"))
    book = ledger.persist_run_payload(payload("ev-1:book"))
    assert research.event_id == "ev-1"
    assert book.event_id == "ev-1:book"
    assert ledger.get_run_by_event("t1", "ev-1") is not None
    assert ledger.get_run_by_event("t1", "ev-1:book") is not None
    again = ledger.persist_run_payload(payload("ev-1"))
    assert again.run_id == research.run_id
    rows = ledger._read("runs")
    assert {str(row.get("event_id")) for row in rows} == {"ev-1", "ev-1:book"}


def test_a_rerun_event_with_a_new_run_id_was_charged_twice(monkeypatch, ledger) -> None:
    """A /wake timeout requeued an event the worker had accepted; the re-run's
    payload carried a fresh run_id and was billed although its run row was
    de-duplicated onto the first."""
    import persistence.ledger as ledger_module
    from contracts.runtime.run import OrchestratorRun, RunPayload

    charged: list[str] = []
    monkeypatch.setattr(ledger_module, "_ledger", ledger)
    monkeypatch.setattr(
        "billing.meter.charge_completed_run",
        lambda payload: charged.append(payload.run.run_id),
    )

    def payload(run_id: str) -> RunPayload:
        return RunPayload(
            run=OrchestratorRun(
                run_id=run_id,
                user_id="u1",
                agent_id="agent-1",
                trigger_id="t1",
                event_id="ev-1",
                utc_now="2026-01-01T00:00:00Z",
            )
        )

    first = ledger_module.persist_run_payload(payload("run-a"))
    rerun = ledger_module.persist_run_payload(payload("run-b"))

    assert rerun.run_id == first.run_id == "run-a"
    assert charged == ["run-a"]


def test_get_runs_existing_handles_a_batch_of_many_pairs(ledger) -> None:
    rows = [_run_row(trigger_id=f"t{i}", event_id=f"e{i}") for i in range(5)]
    ledger._write("runs", rows)
    pairs = [(f"t{i}", f"e{i}") for i in range(10)]
    result = ledger.get_runs_existing(pairs)
    assert result == {(f"t{i}", f"e{i}") for i in range(5)}


def test_module_level_get_runs_existing_delegates_to_the_active_ledger(monkeypatch, ledger) -> None:
    import persistence.ledger as ledger_module

    monkeypatch.setattr(ledger_module, "_ledger", ledger)
    ledger._write("runs", [_run_row(trigger_id="t1", event_id="e1")])
    result = ledger_module.get_runs_existing([("t1", "e1")])
    assert result == {("t1", "e1")}


def test_supabase_get_runs_existing_queries_by_event_id_then_exact_matches(monkeypatch) -> None:
    from persistence.ledger import SupabaseLedger

    ledger = SupabaseLedger("https://example.test", "service-key")
    calls = []

    def fake_get_all(table, params):
        calls.append((table, params))
        return [
            {"trigger_id": "t1", "event_id": "e1"},
            {"trigger_id": "t-other", "event_id": "e1"},
        ]

    monkeypatch.setattr(ledger, "_get_all", fake_get_all)
    result = ledger.get_runs_existing([("t1", "e1")])
    assert result == {("t1", "e1")}
    assert calls[0][0] == "orchestrator_runs"
    assert calls[0][1]["event_id"] == "in.(e1)"
    assert calls[0][1]["select"] == "trigger_id,event_id"


def test_supabase_get_runs_existing_empty_pairs_never_calls_out(monkeypatch) -> None:
    from persistence.ledger import SupabaseLedger

    ledger = SupabaseLedger("https://example.test", "service-key")

    def boom(*args, **kwargs):
        raise AssertionError("must not query for an empty pair list")

    monkeypatch.setattr(ledger, "_get_all", boom)
    assert ledger.get_runs_existing([]) == set()


def test_supabase_persist_retries_without_optional_cpu_column(monkeypatch) -> None:
    """A lagging migration must not discard an otherwise completed wake."""
    from contracts.runtime.run import OrchestratorRun, RunPayload
    from persistence.ledger import SupabaseLedger

    ledger = SupabaseLedger("https://example.test", "service-key")
    attempts: list[dict] = []

    def fake_insert(table: str, row: dict):
        assert table == "orchestrator_runs"
        attempts.append(dict(row))
        if len(attempts) == 1:
            raise RuntimeError(
                "400 PGRST204 Could not find the 'resource_usage' column"
            )
        return row, True

    monkeypatch.setattr(ledger, "_insert", fake_insert)
    monkeypatch.setattr(ledger, "get_run_by_event", lambda *_args: None)
    monkeypatch.setattr(ledger, "_persist_run_children", lambda *_args: None)
    monkeypatch.setattr(ledger, "get_trigger_state", lambda *_args: None)
    monkeypatch.setattr(ledger, "upsert_trigger_state", lambda state: state)

    payload = RunPayload(
        run=OrchestratorRun(
            run_id="run-1",
            user_id="u1",
            agent_id="agent-1",
            trigger_id="trig-1",
            event_id="event-1",
            utc_now="2026-09-04T00:00:00Z",
            resource_usage={"cpu_total_ms": 10.0},
        )
    )
    persisted = ledger.persist_run_payload(payload)

    assert persisted.run_id == "run-1"
    assert "resource_usage" in attempts[0]
    assert "resource_usage" not in attempts[1]


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    from api.server import app

    token = "test-wake-token"
    monkeypatch.setenv("CONDUENCE_WAKE_AUTH_TOKEN", token)
    test_client = TestClient(app)
    test_client.headers.update({"Authorization": f"Bearer {token}"})
    return test_client


def test_check_batch_endpoint_returns_existing_pairs(monkeypatch, client) -> None:
    monkeypatch.setattr(
        "persistence.get_runs_existing",
        lambda pairs: {("t1", "e1")} if pairs == [("t1", "e1")] else set(),
    )
    resp = client.post(
        "/api/internal/orchestrator-runs/check-batch",
        json={"pairs": [{"trigger_id": "t1", "event_id": "e1"}]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["existing"] == [{"trigger_id": "t1", "event_id": "e1"}]


def test_check_batch_endpoint_empty_pairs_short_circuits(client) -> None:
    resp = client.post("/api/internal/orchestrator-runs/check-batch", json={"pairs": []})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "existing": []}


def test_check_batch_endpoint_rejects_invalid_body(client) -> None:
    resp = client.post("/api/internal/orchestrator-runs/check-batch", json={"nope": True})
    assert resp.status_code == 400


def test_check_batch_route_is_not_shadowed_by_the_event_id_wildcard(client) -> None:
    resp = client.post("/api/internal/orchestrator-runs/check-batch", json={"pairs": []})
    assert resp.status_code == 200
    assert "existing" in resp.json()


def test_check_batch_endpoint_rejects_a_wrong_token(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from api.server import app

    monkeypatch.setenv("CONDUENCE_WAKE_AUTH_TOKEN", "test-wake-token")
    resp = TestClient(app).post(
        "/api/internal/orchestrator-runs/check-batch",
        json={"pairs": []},
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert resp.status_code == 401


def test_persisted_failed_run_still_schedules_its_trade_proposal(
    monkeypatch, client
) -> None:
    scheduled: list[dict] = []
    monkeypatch.setattr("persistence.persist_run_payload", lambda payload: payload.run)
    monkeypatch.setattr(
        "notifications.telegram_delivery.schedule_proposal_notifications",
        lambda **kwargs: scheduled.append(kwargs),
    )
    monkeypatch.setattr(
        "agents.event_formatter.schedule_event_formatting", lambda **_kwargs: None
    )
    response = client.post(
        "/api/internal/orchestrator-runs/event-1",
        json={
            "run": {
                "run_id": "run-1",
                "user_id": "user-1",
                "agent_id": "agent-1",
                "trigger_id": "trigger-1",
                "event_id": "event-1",
                "utc_now": "2026-10-06T00:00:00Z",
                "status": "failed",
                "error": "execution failed",
            },
            "decisions": [
                {
                    "decision_id": "decision-1",
                    "run_id": "run-1",
                    "user_id": "user-1",
                    "agent_id": "agent-1",
                    "trigger_id": "trigger-1",
                    "action": "enter_position",
                    "title": "Will rates fall?",
                }
            ],
        },
    )

    assert response.status_code == 200
    assert scheduled[0]["run_id"] == "run-1"
    assert scheduled[0]["decisions"][0]["title"] == "Will rates fall?"


def test_a_tool_call_write_never_mixes_column_sets_in_one_request(monkeypatch) -> None:
    """Regression: a wake's tool trail mixes calls with a start time and calls
    without one. The sanitizer drops the empty ``created_at`` so the column
    default applies, which left the rows with different keys, and PostgREST
    refuses a bulk write whose objects do not all match (PGRST102). The whole
    tool-call write failed, the persist route answered 502 on every redelivery,
    and the run's trace lost its tool calls."""
    from persistence import ledger as ledger_module
    from persistence.ledger import SupabaseLedger

    posted: list[list[dict]] = []

    class _Response:
        status_code = 201
        text = ""

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def post(self, _url, *, json, **_kwargs):
            if len({tuple(sorted(row)) for row in json}) > 1:
                raise AssertionError("PGRST102: All object keys must match")
            posted.append(json)
            return _Response()

    monkeypatch.setattr(ledger_module, "_httpx_client", lambda **_kw: _Client())
    ledger = SupabaseLedger("https://example.test", "service-key")
    ledger._upsert_many(
        "orchestrator_tool_calls",
        [
            {"tool_call_id": "tc-1", "created_at": "2026-11-27T12:00:00Z"},
            {"tool_call_id": "tc-2", "created_at": ""},
            {"tool_call_id": "tc-3", "created_at": "2026-11-27T12:00:01Z"},
        ],
        on_conflict="tool_call_id",
    )

    written = sorted(row["tool_call_id"] for batch in posted for row in batch)
    assert written == ["tc-1", "tc-2", "tc-3"]
    assert {"tool_call_id": "tc-2"} in [row for batch in posted for row in batch]
