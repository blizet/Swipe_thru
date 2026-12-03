import asyncio
import copy
import json as jsonlib
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import pytest
from contracts.runtime.orders import OrderIntentV1
from contracts.runtime.run import OrchestratorRun
from persistence.ledger import JsonFileLedger, LedgerRowNotMatched, SupabaseLedger
from trading import intent_processor
from trading.execution_outcome import record_outcome
from agents.deploy import _rejected_market_row
from notify.formatting import format_event


@pytest.mark.parametrize("mixed", [False, True])
def test_refusal_is_durable_and_visible_without_changing_research_action(
    tmp_path, monkeypatch, mixed
):
    ledger = JsonFileLedger(tmp_path)
    row = {
        "run_id": "r",
        "user_id": "u",
        "agent_id": "a",
        "trigger_id": "t",
        "event_id": "e",
        "final_action": "enter_position",
        "status": "completed",
        "reasoning_summary": "research chose NO",
    }
    ledger._write("runs", [row])
    monkeypatch.setattr("persistence.get_ledger", lambda: ledger)
    alerts = []
    monkeypatch.setattr(
        "notifications.telegram_delivery.schedule_execution_rejection",
        lambda *a, **kw: alerts.append(kw),
    )
    ops = [
        {"operation_id": "check", "kind": "reconcile"},
        {"operation_id": "buy", "kind": "enter"},
    ]
    if mixed:
        ops.append({"operation_id": "exit", "kind": "exit"})
    intent = OrderIntentV1(
        intent_id="i",
        user_id="u",
        agent_id="a",
        trading_mode="live",
        context={"run_id": "r"},
        operations=ops,
    )
    refused = [
        {"operation_id": "buy", "kind": "enter", "error": "below minimum 5 shares"}
    ]
    asyncio.run(record_outcome(intent, refused))
    run = ledger.get_run_by_id("u", "a", "r")
    assert run.final_action == "enter_position" and run.status == "completed"
    assert run.execution_outcome["status"] == (
        "partially_rejected" if mixed else "rejected"
    )
    assert "minimum 5" in run.execution_outcome["error"]
    rejected_ids = [r.run_id for r in ledger.list_runs("u", agent_id="a", rejected_only=True)]
    if mixed:
        # Partly executed: the run was entered, so it is not a rejected market.
        assert _rejected_market_row(run) is None
        assert rejected_ids == []
    else:
        assert _rejected_market_row(run)["status"] == "execution_rejected"
        assert rejected_ids == ["r"]
    assert alerts[0]["outcome"]["intent_id"] == "i"
    assert alerts[0]["outcome"]["status"] == (
        "partially_rejected" if mixed else "rejected"
    )
    assert "Execution rejected" in format_event(
        {"event_type": "execution_rejected", "detail": run.execution_outcome}
    )


def test_a_refused_entry_on_the_sandbox_order_route_is_recorded_on_its_run(tmp_path, monkeypatch):
    """Regression: the old ``entry`` route dropped a venue refusal silently."""
    from api.routers.internal_trading import _commit_live_entry
    from trading.domain.models import OrderRecord
    from trading.domain.order_state import OrderStatus

    ledger = JsonFileLedger(tmp_path)
    ledger._write("runs", [{"run_id": "r", "user_id": "u", "agent_id": "a"}])
    monkeypatch.setattr("persistence.get_ledger", lambda: ledger)
    monkeypatch.setattr(
        "notifications.telegram_delivery.schedule_execution_rejection", lambda *a, **kw: None
    )
    record = OrderRecord(
        id="o1", token_id="t1", condition_id="0x1", side="BUY", size=10,
        status=OrderStatus.FAILED, correlation_id="c1", raw={"message": "no liquidity"},
    )
    asyncio.run(
        _commit_live_entry(
            registry=SimpleNamespace(list_simulated_positions=lambda **kw: []),
            config=SimpleNamespace(user_id="u", agent_id="a"),
            record=record, requested=10,
            position_raw={"condition_id": "0x1", "idempotency_key": "k"},
            trigger_id="t", run_id="r", conviction=None,
        )
    )
    outcome = ledger.get_run_by_id("u", "a", "r").execution_outcome
    assert (outcome["status"], outcome["intent_id"]) == ("rejected", "k")
    assert "no liquidity" in outcome["error"]


def test_a_take_profit_refused_at_entry_books_no_sell_and_is_reported(tmp_path, monkeypatch):
    """Regression: the dead sell's id was booked as the resting take-profit."""
    from api.routers.internal_trading import _commit_live_entry
    from trading.domain.models import OrderRecord
    from trading.domain.order_state import OrderStatus

    ledger = JsonFileLedger(tmp_path)
    ledger._write("runs", [{"run_id": "r", "user_id": "u", "agent_id": "a"}])
    dead = OrderRecord(
        id="s1", exchange_order_id="dead", token_id="t1", condition_id="0x1", side="SELL",
        size=10, status=OrderStatus.FAILED, correlation_id="c2", raw={"message": "bad tick"},
    )

    async def sell(*a, **kw):
        return dead

    monkeypatch.setattr("persistence.get_ledger", lambda: ledger)
    monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: SimpleNamespace(execute_order=sell))
    monkeypatch.setattr("agents.lifecycle.push_current_open_positions", lambda *a, **kw: True)
    for name in ("schedule_execution_rejection", "schedule_payload_notifications"):
        monkeypatch.setattr(f"notifications.telegram_delivery.{name}", lambda *a, **kw: None)
    saved: list[dict] = []
    bought = OrderRecord(
        id="o1", exchange_order_id="x1", token_id="t1", condition_id="0x1", side="BUY", size=10,
        filled_size=10, avg_fill_price=0.5, status=OrderStatus.MATCHED, correlation_id="c1",
    )
    asyncio.run(
        _commit_live_entry(
            registry=SimpleNamespace(
                list_simulated_positions=lambda **kw: [], apply_position_patch=saved.append
            ),
            config=SimpleNamespace(user_id="u", agent_id="a"),
            record=bought, requested=10,
            position_raw={
                "condition_id": "0x1", "token_id": "t1", "idempotency_key": "k",
                "exit_plan": [{"type": "take_profit", "threshold": 0.8}],
            },
            trigger_id="t", run_id="r", conviction=None,
        )
    )
    assert saved[0]["target_sell_order_id"] == ""
    outcome = ledger.get_run_by_id("u", "a", "r").execution_outcome
    assert outcome["status"] == "partially_rejected"
    assert "no take-profit sell is resting" in outcome["error"]


@pytest.mark.parametrize(
    "created_at, closed", [("2020-01-01T00:00:00Z", True), ("2999-01-01T00:00:00Z", False)]
)
def test_a_refused_order_whose_run_never_appears_stops_retrying(monkeypatch, created_at, closed):
    """Regression: the row went back to pending for ever."""
    from api.routers import internal_trading
    from trading.domain.models import OrderRecord
    from trading.domain.order_state import OrderStatus

    marks: list[str] = []
    order = {
        "token_id": "t1", "condition_id": "0x1", "side": "BUY", "price": "0.5", "size": "10",
        "idempotency_key": "k",
    }
    row = {
        "user_id": "u", "agent_id": "a", "order_request": order, "created_at": created_at,
        "entry": {"position": {"condition_id": "0x1"}, "run_id": "gone"}, "lease_token": "l",
    }
    store = SimpleNamespace(
        list_pending_order_commits=lambda **kw: [{"idempotency_key": "k"}],
        claim_order_commit=lambda key: row,
        mark_order_commit_attempt=lambda *a, **kw: marks.append("retry"),
        mark_order_commit_rejected=lambda *a, **kw: marks.append("rejected"),
    )

    async def execute(*a, **kw):
        return OrderRecord(
            id="o1", token_id="t1", condition_id="0x1", side="BUY", size=10,
            status=OrderStatus.FAILED, correlation_id="c1",
        )

    async def commit(**kw):
        raise ValueError("execution outcome has no matching run")

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a, **kw: SimpleNamespace(get=lambda _: object()))
    monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: SimpleNamespace(execute_order=execute))
    monkeypatch.setattr(internal_trading, "_commit_live_entry", commit)
    asyncio.run(internal_trading._process_pending_order_commits())
    assert marks == (["rejected"] if closed else ["retry"])


@pytest.mark.parametrize("previous", [0, 2, 97319])
def test_uncertain_order_is_quarantined_after_three_attempts(monkeypatch, previous):
    from api.routers import internal_trading
    from trading.submissions import SubmissionUncertain

    saved = []
    row = {
        "user_id": "u", "agent_id": "a", "lease_token": "l",
        "order_request": {"token_id": "t", "side": "BUY", "size": "10", "idempotency_key": "k"},
        "entry": {"position": {}}, "uncertain_attempt_count": previous,
    }
    store = SimpleNamespace(
        list_pending_order_commits=lambda **kw: [{"idempotency_key": "k"}],
        claim_order_commit=lambda key: row,
        mark_order_commit_uncertain=lambda key, **kw: saved.append((key, kw)),
    )

    async def execute(*args, **kwargs):
        raise SubmissionUncertain("venue outcome unknown")

    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)
    monkeypatch.setattr("agents.store.AgentRegistry", lambda *a, **kw: SimpleNamespace(get=lambda _: object()))
    monkeypatch.setattr("trading.executor.LocalExecutor", lambda registry: SimpleNamespace(execute_order=execute))
    asyncio.run(internal_trading._process_pending_order_commits())
    assert saved[0][0] == "k"
    assert saved[0][1]["attempt_count"] == previous + 1


def test_execution_update_cannot_change_another_agents_run(tmp_path):
    ledger = JsonFileLedger(tmp_path)
    ledger._write("runs", [{"run_id": "r", "user_id": "u", "agent_id": "a"}])
    with pytest.raises(ValueError, match="matching run"):
        ledger.update_run_execution("u", "other", "r", {"status": "rejected"})
    assert "execution_outcome" not in ledger._read("runs")[0]


def test_each_intent_of_one_wake_is_merged_and_a_clean_one_cannot_erase_a_refusal(tmp_path):
    ledger = JsonFileLedger(tmp_path)
    ledger._write("runs", [{"run_id": "r", "user_id": "u", "agent_id": "a"}])
    refusal = {
        "intent_id": "i1",
        "status": "rejected",
        "error": "minimum 5 shares",
        "rejections": [],
        "updated_at": "t1",
    }
    clean = {
        "intent_id": "i2",
        "status": "processed",
        "error": "",
        "rejections": [],
        "updated_at": "t2",
    }
    ledger.update_run_execution("u", "a", "r", refusal)
    merged = ledger.update_run_execution("u", "a", "r", clean)
    assert merged["status"] == "partially_rejected"
    assert "minimum 5 shares" in merged["error"]
    assert set(merged["intents"]) == {"i1", "i2"}
    assert ledger.get_run_by_id("u", "a", "r").execution_outcome == merged
    assert ledger.update_run_execution("u", "a", "r", refusal)["intents"]["i1"]["status"] == "rejected"


def test_supabase_outcome_is_merged_and_written_under_its_scope(monkeypatch):
    ledger = SupabaseLedger("http://localhost", "test")
    earlier = {
        "intent_id": "i0",
        "status": "rejected",
        "error": "minimum 5 shares",
        "rejections": [],
        "updated_at": "t0",
    }
    reads, writes = [], []
    monkeypatch.setattr(
        ledger, "_get", lambda table, params: reads.append(params) or [{"execution_outcome": earlier}]
    )
    monkeypatch.setattr(
        ledger,
        "_patch",
        lambda table, filters, row, *, require_match=False: writes.append(
            (table, filters, row, require_match)
        ),
    )
    merged = ledger.update_run_execution(
        "u",
        "a",
        "r",
        {"intent_id": "i1", "status": "processed", "error": "", "rejections": [], "updated_at": "t1"},
    )
    assert reads[0]["run_id"] == "eq.r"
    assert reads[0]["user_id"] == "eq.u" and reads[0]["agent_id"] == "eq.a"
    assert writes == [
        (
            "orchestrator_runs",
            {
                "run_id": "r", "user_id": "u", "agent_id": "a",
                "execution_outcome": jsonlib.dumps(earlier, separators=(",", ":")),
            },
            {"execution_outcome": merged},
            True,
        )
    ]
    assert merged["status"] == "partially_rejected"
    assert set(merged["intents"]) == {"i0", "i1"}


def test_concurrent_supabase_outcomes_preserve_both_intents(monkeypatch):
    from persistence import ledger as ledger_module

    ledger = SupabaseLedger("http://localhost", "test")
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    stored = {}
    reads = 0
    conflicts = []

    def read(table, params):
        nonlocal reads
        with lock:
            snapshot = copy.deepcopy(stored)
            reads += 1
            first_pair = reads <= 2
        if first_pair:
            barrier.wait(timeout=5)
        return [{"execution_outcome": snapshot}]

    class Client(_Client):
        def patch(self, url, *, headers, params, json):
            assert params["run_id"] == "eq.r"
            assert params["user_id"] == "eq.u" and params["agent_id"] == "eq.a"
            assert headers["Prefer"] == "return=representation"
            expected = params["execution_outcome"].removeprefix("eq.")
            with lock:
                if jsonlib.loads(expected) != stored:
                    conflicts.append(1)
                    rows = []
                else:
                    stored.clear()
                    stored.update(copy.deepcopy(json["execution_outcome"]))
                    rows = [{"execution_outcome": copy.deepcopy(stored)}]
            return SimpleNamespace(status_code=200, json=lambda: rows)

    monkeypatch.setattr(ledger, "_get", read)
    monkeypatch.setattr(ledger_module, "_httpx_client", Client)
    outcomes = [
        {"intent_id": "refused", "status": "rejected", "error": "below minimum", "rejections": []},
        {"intent_id": "clean", "status": "processed", "error": "", "rejections": []},
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(ledger.update_run_execution, "u", "a", "r", item) for item in outcomes]
        results = [future.result(timeout=10) for future in futures]

    assert len(conflicts) == 1 and reads == 3
    assert set(stored["intents"]) == {"refused", "clean"}
    assert stored["status"] == "partially_rejected" and stored["error"] == "below minimum"
    assert stored in results
    assert ledger.update_run_execution("u", "a", "r", outcomes[0])["intents"] == stored["intents"]


def test_supabase_execution_conflicts_have_a_bounded_retry(monkeypatch):
    ledger = SupabaseLedger("http://localhost", "test")
    attempts = []
    monkeypatch.setattr(ledger, "_get", lambda *a: [{"execution_outcome": {}}])

    def conflict(*args, **kwargs):
        attempts.append(1)
        raise LedgerRowNotMatched("concurrent update")

    monkeypatch.setattr(ledger, "_patch", conflict)
    with pytest.raises(RuntimeError, match="eight consecutive"):
        ledger.update_run_execution("u", "a", "r", {"intent_id": "i", "status": "processed"})
    assert len(attempts) == 8


def test_supabase_execution_does_not_retry_unrelated_write_errors(monkeypatch):
    ledger = SupabaseLedger("http://localhost", "test")
    attempts = []
    monkeypatch.setattr(ledger, "_get", lambda *a: [{"execution_outcome": {}}])

    def fail(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(ledger, "_patch", fail)
    with pytest.raises(RuntimeError, match="database unavailable"):
        ledger.update_run_execution("u", "a", "r", {"intent_id": "i", "status": "processed"})
    assert len(attempts) == 1


def test_supabase_outcome_for_a_run_that_is_not_stored_raises(monkeypatch):
    ledger = SupabaseLedger("http://localhost", "test")
    monkeypatch.setattr(ledger, "_get", lambda table, params: [])
    monkeypatch.setattr(ledger, "_patch", lambda *a, **kw: pytest.fail("must not write"))
    with pytest.raises(ValueError, match="matching run"):
        ledger.update_run_execution("u", "a", "r", {"intent_id": "i", "status": "rejected"})


class _Response:
    status_code = 200
    text = ""

    def json(self):
        return []


class _Client:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def patch(self, *args, **kwargs):
        return _Response()


def test_a_patch_that_matches_no_row_is_an_error_not_a_write(monkeypatch):
    from persistence import ledger as ledger_module

    monkeypatch.setattr(ledger_module, "_httpx_client", lambda: _Client())
    ledger = SupabaseLedger("http://localhost", "test")
    with pytest.raises(ValueError, match="matched no row"):
        ledger._patch("orchestrator_runs", {"run_id": "r"}, {"x": 1}, require_match=True)


def test_runs_read_falls_back_when_execution_outcome_is_not_migrated(monkeypatch):
    ledger = SupabaseLedger("http://localhost", "test")
    calls = []

    def fake_get(table, params):
        calls.append(dict(params))
        if len(calls) == 1:
            raise RuntimeError(
                'ledger get orchestrator_runs failed: 400 {"code":"42703",'
                '"message":"column orchestrator_runs.execution_outcome does not exist"}'
            )
        return []

    monkeypatch.setattr(ledger, "_get", fake_get)
    assert ledger.list_runs("u1", agent_id="a1", limit=500, slim=True, rejected_only=True) == []
    assert len(calls) == 2
    assert "execution_outcome" in calls[0]["or"]
    assert "execution_outcome" not in calls[1].get("or", "")
    assert "execution_outcome" not in calls[1]["select"]


def test_runs_read_does_not_hide_other_errors(monkeypatch):
    ledger = SupabaseLedger("http://localhost", "test")

    def boom(table, params):
        raise RuntimeError("ledger get orchestrator_runs failed: 500 upstream down")

    monkeypatch.setattr(ledger, "_get", boom)
    with pytest.raises(RuntimeError, match="upstream down"):
        ledger.list_runs("u1", limit=500, slim=True, rejected_only=True)


def test_worker_callback_cannot_write_control_plane_execution_outcome():
    run = OrchestratorRun.from_dict(
        {"run_id": "r", "execution_outcome": {"status": "submitted"}}
    )
    assert "execution_outcome" not in run.to_db_dict()


def _drain_harness(monkeypatch, *, process, persistence_fails):
    marks = []
    intent = OrderIntentV1(
        intent_id="i",
        user_id="u",
        agent_id="a",
        trading_mode="live",
        context={"run_id": "r"},
        operations=[
            {"operation_id": "check", "kind": "reconcile"},
            {
                "operation_id": "buy",
                "kind": "enter",
                "condition_id": "0x1",
                "side": "NO",
                "stake_usd": 1,
            },
        ],
    )
    store = SimpleNamespace(
        list_pending_execution_intents=lambda **kw: [{"intent_id": "i"}],
        claim_execution_intent=lambda _: {"intent": intent.to_dict()},
        mark_execution_intent_complete=lambda *a, **kw: marks.append("completed"),
        mark_execution_intent_rejected=lambda *a, **kw: marks.append("rejected"),
        mark_execution_intent_attempt=lambda *a, **kw: marks.append("retry"),
    )
    monkeypatch.setattr("fleet.route_store.get_route_store", lambda **kw: store)

    def persist(*a):
        marks.append("persist")
        if persistence_fails:
            raise RuntimeError("database temporarily unavailable")

    async def no_sleep(*a, **kw):
        return None

    monkeypatch.setenv("EXECUTION_OUTCOME_MAX_ATTEMPTS", "3")
    monkeypatch.setattr(intent_processor.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(intent_processor, "_process_intent", process)
    monkeypatch.setattr(
        "persistence.get_ledger", lambda: SimpleNamespace(update_run_execution=persist)
    )
    monkeypatch.setattr(
        "notifications.telegram_delivery.schedule_execution_rejection",
        lambda *a, **kw: None,
    )
    return marks


@pytest.mark.parametrize("persistence_fails", [False, True])
def test_drain_does_not_hide_refused_entries_behind_a_successful_reconcile(
    monkeypatch, persistence_fails
):
    runs = []

    async def process(*a, **kw):
        runs.append(1)
        return [{"operation_id": "buy", "kind": "enter", "error": "minimum 5 shares"}]

    marks = _drain_harness(monkeypatch, process=process, persistence_fails=persistence_fails)
    asyncio.run(intent_processor.process_pending_execution_intents())
    # An outcome that cannot be written is recorded as terminal and never re-runs the intent.
    assert marks == (
        ["persist"] * 3 + ["completed"] if persistence_fails else ["persist", "rejected"]
    )
    assert len(runs) == 1


def test_a_refused_intent_whose_outcome_cannot_be_written_is_terminal_not_retried(monkeypatch):
    runs = []

    async def process(*a, **kw):
        runs.append(1)
        raise intent_processor.ExecutionIntentRejected("minimum 5 shares")

    marks = _drain_harness(monkeypatch, process=process, persistence_fails=True)
    asyncio.run(intent_processor.process_pending_execution_intents())
    assert marks == ["persist"] * 3 + ["rejected"]
    assert len(runs) == 1
