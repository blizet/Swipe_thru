"""Worker admission and completion contracts.

The event dispatcher owns all pending research events.  This worker receives
only an already-admitted wake, runs it directly, and reports completion; it
does not create a sandbox-local queue or replay journal.
"""
from __future__ import annotations

import asyncio
import copy
import json
import time as _real_time
from types import SimpleNamespace

import pytest

import worker

from tests.unit.orchestrator.conftest import make_wake_state


async def _stub_ensure_worker() -> None:
    """Keep route tests independent from executor/watchdog setup."""


class _FakeRequest:
    def __init__(self, body: dict) -> None:
        self._body = body

    async def json(self) -> dict:
        return self._body


def _wake_body(
    event_id: str = "ev-1", *, agent_id: str = "agent-1", wake_role: str = "research"
) -> dict:
    return {
        "event_id": event_id,
        "agent_id": agent_id,
        "user_id": "u1",
        "kind": "trigger",
        "source": "test",
        "wake_role": wake_role,
        "payload": {"headline": "h", "local_trigger_id": "trig-1"},
    }


@pytest.fixture(autouse=True)
def _reset_worker_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset singleton active-run state without recreating a local queue."""
    monkeypatch.setattr(worker, "WAKE_AUTH_TOKEN", "")
    # An unset token now refuses; these tests exercise the handlers, not auth.
    monkeypatch.setenv("ALLOW_UNAUTHENTICATED_INTERNAL", "1")
    monkeypatch.setattr(worker, "_ensure_worker", _stub_ensure_worker)
    if worker._default_executor is not None:
        worker._default_executor.shutdown(wait=False)
    worker._default_executor = None
    worker._watchdog_task = None
    worker._heartbeat_task = None
    worker._runtime_public_url = ""
    worker._runtime_dispatcher_url = ""
    worker._heartbeat_inflight = False
    worker._heartbeat_warned_no_url = False
    worker._seen_events.clear()
    worker._seen_pairs.clear()
    worker._runtimes.clear()
    worker._running_by_agent.clear()
    worker._book_running_by_agent.clear()
    worker._in_flight_wakes.clear()
    worker._active_wake_started_at.clear()
    worker._gate_locks.clear()
    worker._commit_locks.clear()
    worker._active_wakes = 0
    worker._precommit_inflight = 0
    worker._commit_inflight = 0
    worker._outstanding_deliveries.clear()
    worker._delivering.clear()
    worker._keepalive_name = ""
    worker._keepalive_started_at = 0.0
    worker._last_watchdog_wall = 0.0
    yield


def test_without_env_the_limit_falls_back_to_the_cap_forty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MAX_CONCURRENT_WAKES", raising=False)
    assert worker._max_concurrent_wakes() == 40
    assert worker._executor_max_workers() == 48


def test_env_above_the_cap_is_clamped_to_forty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_CONCURRENT_WAKES", "41")
    assert worker._max_concurrent_wakes() == 40


def test_executor_thread_override_beats_the_derived_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_CONCURRENT_WAKES", "6")
    monkeypatch.setenv("WAKE_EXECUTOR_THREADS", "19")
    assert worker._executor_max_workers() == 19


def test_health_has_no_sandbox_queue_depth() -> None:
    body = asyncio.run(worker.health())
    assert body["queue_depth"] == 0
    assert body["research_queue_depth"] == 0
    assert body["book_queue_depth"] == 0
    assert body["worker_tasks"] == 0


def test_health_trace_stats_missed_llm_calls() -> None:
    """``core.llm`` counts into ``core.telemetry``; /health read a second copy
    of that module the worker carried, so its counters never moved."""
    from core import telemetry

    before = asyncio.run(worker.health())["trace_stats"]["llm_invokes"]
    telemetry.incr("llm_invokes")
    assert asyncio.run(worker.health())["trace_stats"]["llm_invokes"] == before + 1


def test_worker_has_no_local_wake_queue_state() -> None:
    assert not hasattr(worker, "_research_queue")
    assert not hasattr(worker, "_book_queue")


def test_accepted_research_wake_runs_directly_without_a_local_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str]] = []

    async def fake_run(job: dict, *, wake_role: str = "research") -> None:
        seen.append((str(job["event_id"]), wake_role))

    monkeypatch.setattr(worker, "_run_wake", fake_run)

    async def go() -> dict:
        response = await worker.wake(_FakeRequest(_wake_body()), authorization=None)
        await asyncio.sleep(0)
        return json.loads(response.body)

    response = asyncio.run(go())
    assert response["accepted"] is True
    assert response["queue_depth"] == 0
    assert seen == [("ev-1", "research")]
    assert worker._in_flight_wakes == {}


def test_duplicate_accepted_wake_is_not_run_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[str] = []

    async def fake_run(job: dict, *, wake_role: str = "research") -> None:
        runs.append(str(job["event_id"]))

    monkeypatch.setattr(worker, "_run_wake", fake_run)

    async def go() -> tuple[dict, dict]:
        first = await worker.wake(_FakeRequest(_wake_body()), authorization=None)
        second = await worker.wake(_FakeRequest(_wake_body()), authorization=None)
        await asyncio.sleep(0)
        return json.loads(first.body), json.loads(second.body)

    first, second = asyncio.run(go())
    assert first["accepted"] is True
    assert second == {"accepted": True, "duplicate": True, "event_id": "ev-1"}
    assert runs == ["ev-1"]


def test_book_wake_splices_while_the_direct_run_is_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_run(_job: dict, *, wake_role: str = "research") -> None:
        assert wake_role == "book"
        started.set()
        await release.wait()

    monkeypatch.setattr(worker, "_run_wake", fake_run)

    async def go() -> tuple[dict, dict, dict]:
        wake_response = await worker.wake(
            _FakeRequest(_wake_body(wake_role="book")), authorization=None
        )
        await started.wait()
        interrupt_response = await worker.wake_interrupt(
            _FakeRequest(
                {"agent_id": "agent-1", "envelope": {"event_id": "ev-2", "payload": {}}}
            ),
            authorization=None,
        )
        splice = worker._runtimes["agent-1"].book_wake_splice.pop()
        release.set()
        await asyncio.sleep(0)
        return (
            json.loads(wake_response.body),
            json.loads(interrupt_response.body),
            splice,
        )

    wake_response, interrupt_response, splice = asyncio.run(go())
    assert wake_response["wake_id"]
    assert interrupt_response == {"interrupted": True}
    assert splice["event_id"] == "ev-2"


def test_pool_wake_without_owner_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POOL_SANDBOX_RUNTIME", "1")
    body = _wake_body()
    body["user_id"] = ""
    with pytest.raises(worker.HTTPException, match="user_id required"):
        asyncio.run(worker.wake(_FakeRequest(body), authorization=None))


async def _noop_async(*_args, **_kwargs) -> None:
    return None


def _committing_pipeline(seen: dict):
    """A scripted loop: commits one run payload, then returns it."""
    from orchestrator.runtime.pipeline import OrchestratorRunResult

    async def run(**kwargs):
        seen["event_id"] = kwargs["event"].event_id
        payload = {"run": {"run_id": "run-1", "context_snapshot": {"stage_trace": []}}}
        # The real pipeline hands on_committed its own ``payload.to_dict()``
        # and returns another; mirror that so the two dicts are distinct.
        await kwargs["on_committed"](copy.deepcopy(payload))
        return OrchestratorRunResult(
            agent=SimpleNamespace(), reply="", run_payload=copy.deepcopy(payload), run_id="run-1"
        )

    return run


def _drive_run_wake(
    monkeypatch: pytest.MonkeyPatch, envelope: dict, *, wake_role: str, run=None
) -> dict:
    """Run ``worker._run_wake`` with a scripted fake at every I/O boundary.

    ``run`` replaces the scripted loop; it defaults to one that commits.
    """
    from orchestrator.runtime import pipeline
    from orchestrator.runtime.events import OrchestratorEvent

    seen: dict = {"completed": [], "persisted": []}
    monkeypatch.setattr(worker, "_ensure_runtime_bootstrap", _noop_async)
    monkeypatch.setattr(worker, "_config_for", lambda agent_id: {"agent_id": agent_id})
    monkeypatch.setattr(
        worker,
        "_config_from_snap",
        lambda snap, *, user_id, agent_id: SimpleNamespace(
            llm_provider="openai", model="m", tool_catalog=[]
        ),
    )
    monkeypatch.setattr(worker, "_ensure_capability_token", lambda envelope, config: "tok")
    monkeypatch.setattr(
        worker, "_notify_wake_complete", lambda **kw: seen["completed"].append(kw)
    )
    monkeypatch.setattr(
        worker,
        "_persist_run_background",
        lambda payload, **_kw: seen["persisted"].append(payload),
    )
    monkeypatch.setattr(OrchestratorEvent, "goal_text", lambda self, config: "goal")
    monkeypatch.setattr(pipeline, "run_agent_goal_split", run or _committing_pipeline(seen))
    asyncio.run(worker._run_wake(envelope, wake_role=wake_role))
    return seen


def test_book_completion_reported_a_double_suffixed_event_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dispatcher claims a book slot under ``<event>:book``; the worker
    re-suffixed it and reported ``<event>:book:book``, which matched no slot,
    so every book slot waited for the 300 s occupancy poll."""
    seen = _drive_run_wake(monkeypatch, _wake_body("ev-1:book", wake_role="book"), wake_role="book")
    assert [c["event_id"] for c in seen["completed"]] == ["ev-1:book"]
    assert seen["event_id"] == "ev-1:book"


def test_persisted_run_dropped_the_resource_usage_stamped_at_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Usage was stamped on the dict handed to on_committed, a different dict
    from the one persisted, so all 414 stored runs had ``resource_usage = {}``."""
    seen = _drive_run_wake(monkeypatch, _wake_body("ev-1"), wake_role="research")
    [persisted] = seen["persisted"]
    assert "cpu_total_ms" in persisted["run"]["resource_usage"]


def test_interrupt_with_a_wire_envelope_never_reached_the_running_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loop's splice reads ``event``/``trigger``; the worker stored the raw
    wire envelope, which has neither, so a newer book event was dropped while
    the dispatcher was told ``interrupted: true``."""
    from orchestrator.loop.run import _adopt_splice
    from orchestrator.loop.splice import PendingSplice

    rt = worker._runtime_for("agent-1", "u1")
    rt.book_wake_id = "wake-1"
    rt.book_wake_splice = PendingSplice()
    wire = _wake_body("ev-2:book", wake_role="book")
    wire["payload"]["headline"] = "newer"

    response = asyncio.run(
        worker.wake_interrupt(
            _FakeRequest({"agent_id": "agent-1", "envelope": wire}), authorization=None
        )
    )
    state = make_wake_state(event=None, trigger={}, wake_facts={})
    _adopt_splice(state, rt.book_wake_splice)

    assert json.loads(response.body) == {"interrupted": True}
    assert state.event.event_id == "ev-2:book"
    assert state.event.payload["headline"] == "newer"
    assert state.trigger["trigger_id"] == "trig-1"


def test_a_full_node_accepted_a_wake_past_its_own_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker applied no limit of its own, so a slot table that lagged the
    wakes really running (after a dispatcher restart) could overfill a node."""
    monkeypatch.setenv("MAX_CONCURRENT_WAKES", "1")
    monkeypatch.setattr(worker, "_run_wake", _noop_async)
    worker._in_flight_wakes["ev-0"] = {"event_id": "ev-0", "agent_id": "agent-1"}

    response = asyncio.run(worker.wake(_FakeRequest(_wake_body("ev-1")), authorization=None))

    assert json.loads(response.body) == {
        "accepted": False,
        "node_full": True,
        "error": "node full",
    }


def test_a_restarted_worker_had_no_heartbeat_url_until_an_ops_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The public and dispatcher URLs lived only in process memory, pushed by
    an ops script; after a restart the heartbeat stayed disabled. Every wake
    envelope now carries them."""
    monkeypatch.delenv("SANDBOX_PUBLIC_URL", raising=False)
    monkeypatch.delenv("EVENT_DISPATCHER_URL", raising=False)
    # setenv first so teardown restores whatever the runtime_env overwrites.
    monkeypatch.setenv("LLM_REQUEST_TIMEOUT_S", "30")
    monkeypatch.setenv("ZEP_API_KEY", "kept")
    envelope = {
        "agent_id": "agent-1",
        "runtime_env": {
            "sandbox_public_url": "https://sbx-r-001.example",
            "event_dispatcher_url": "https://dispatcher.example/",
            "env": {"LLM_REQUEST_TIMEOUT_S": "90", "ZEP_API_KEY": "not-forwarded"},
        },
    }

    asyncio.run(worker._ensure_runtime_bootstrap(envelope))

    assert worker._self_url() == "https://sbx-r-001.example"
    assert worker._dispatcher_url() == "https://dispatcher.example"
    assert worker.os.environ["LLM_REQUEST_TIMEOUT_S"] == "90"
    assert worker.os.environ["ZEP_API_KEY"] == "kept"  # not on the allowlist


def test_a_sandbox_still_delivering_a_result_was_left_open_to_standby(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The busy check ignored detached persist/completion tasks, so a finished
    wake could be suspended mid-delivery. A pending delivery now holds a Blaxel
    keep-alive process, released once the sandbox is idle."""
    monkeypatch.setenv("BL_NAME", "orch-pool-r-001")
    monkeypatch.delenv("SANDBOX_API_URL", raising=False)
    calls: list[tuple[str, str, dict | None]] = []

    async def fake_api(method: str, path: str, body: dict | None = None) -> int:
        calls.append((method, path, body))
        return 200

    monkeypatch.setattr(worker, "_sandbox_api", fake_api)

    async def go() -> list[str]:
        release = asyncio.Event()
        delivery = worker._track_delivery(release.wait())
        armed = await worker._keepalive_tick(1_000.0)
        held = await worker._keepalive_tick(1_001.0)
        release.set()
        await delivery
        released = await worker._keepalive_tick(1_002.0)
        return [armed, held, released]

    assert asyncio.run(go()) == ["armed", "held", "released"]
    (post, post_path, body), (delete, delete_path, _) = calls
    assert (post, post_path) == ("POST", "/process")
    assert body["keepAlive"] is True and body["timeout"] == 600
    assert (delete, delete_path) == ("DELETE", f"/process/{body['name']}/kill")


def test_the_keepalive_client_supports_every_method_sandbox_api_uses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_sandbox_api`` sent its POST and DELETE through ``client.request``,
    which ``_TimedAsyncClient`` never defined, so every keep-alive tick raised
    and standby was never held off. Driven here through the real forwarder,
    with only the pooled httpx client faked."""
    monkeypatch.setenv("BL_NAME", "orch-pool-r-001")
    monkeypatch.delenv("SANDBOX_API_URL", raising=False)

    class _PooledClient:
        """The ``httpx.AsyncClient`` surface the forwarder wraps."""

        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict]] = []

        async def request(self, method: str, url: str, **kwargs) -> SimpleNamespace:
            self.calls.append((method, url, kwargs))
            return SimpleNamespace(status_code=200)

    pooled = _PooledClient()
    monkeypatch.setattr(worker, "_pooled_async_client", lambda: pooled)

    async def go() -> list[str]:
        release = asyncio.Event()
        delivery = worker._track_delivery(release.wait())
        armed = await worker._keepalive_tick(1_000.0)
        release.set()
        await delivery
        released = await worker._keepalive_tick(1_001.0)
        return [armed, released]

    assert asyncio.run(go()) == ["armed", "released"]
    (post, post_url, post_kw), (delete, delete_url, delete_kw) = pooled.calls
    name = post_kw["json"]["name"]
    assert (post, post_url) == ("POST", "http://127.0.0.1:8080/process")
    assert (delete, delete_url) == ("DELETE", f"http://127.0.0.1:8080/process/{name}/kill")
    assert post_kw["json"]["keepAlive"] is True
    assert (post_kw["timeout"], delete_kw["timeout"]) == (5.0, 5.0)


class _WallClock:
    """``worker.time`` with a scripted ``time()``; the rest is the real module."""

    def __init__(self, now: float) -> None:
        self.now = now

    def time(self) -> float:
        return self.now

    def __getattr__(self, name: str):
        return getattr(_real_time, name)


def test_a_wake_started_after_an_idle_gap_is_not_killed_by_the_watchdog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blaxel standby froze the watchdog's 30 s sleep while the VM idled, so
    the first wake after an idle stretch met a tick 300-600 s stale and was
    killed seconds in, blamed for a gap it never lived through. A gap now
    kills only a wake that was already running at the previous tick."""
    for name in ("STALL_WATCHDOG_ENABLED", "STALL_GRACE_S", "STALL_MAX_WAKE_AGE_S"):
        monkeypatch.delenv(name, raising=False)
    clock = _WallClock(10_000.0)
    monkeypatch.setattr(worker, "time", clock)
    exits: list[int] = []
    monkeypatch.setattr(worker.os, "_exit", exits.append)

    # An idle tick, then standby: the next tick lands 600 s of wall time later.
    assert worker._check_stall_once() is False
    clock.now += 600.0
    ticks: list[bool] = []

    async def run(**kwargs):
        # The stale tick fires just after this wake registered: no exit.
        ticks.append(worker._check_stall_once())
        # Now this wake itself is frozen past the grace: that is a real stall.
        clock.now += 600.0
        ticks.append(worker._check_stall_once())
        return await _committing_pipeline({})(**kwargs)

    _drive_run_wake(monkeypatch, _wake_body("ev-1"), wake_role="research", run=run)

    assert ticks == [False, True]
    assert exits == [1]


def test_a_wake_that_hit_its_deadline_left_no_run_row_at_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline path logged and returned, so a timed-out wake had no
    terminal record anywhere. It now persists a failed run classed timed_out,
    stamped with its attempt and this worker's generation."""
    from orchestrator.runtime import pipeline

    seen = {"persisted": []}

    async def deadline(**_kwargs):
        raise asyncio.TimeoutError

    body = _wake_body("ev-9")
    body["attempt_id"] = "att-7"
    monkeypatch.setattr(worker, "_ensure_runtime_bootstrap", _noop_async)
    monkeypatch.setattr(worker, "_config_for", lambda agent_id: {"agent_id": agent_id})
    monkeypatch.setattr(
        worker,
        "_config_from_snap",
        lambda snap, *, user_id, agent_id: SimpleNamespace(
            llm_provider="openai", model="m", tool_catalog=[]
        ),
    )
    monkeypatch.setattr(worker, "_ensure_capability_token", lambda envelope, config: "tok")
    monkeypatch.setattr(worker, "_notify_wake_complete", lambda **_kw: None)
    monkeypatch.setattr(
        worker,
        "_persist_run_background",
        lambda payload, **_kw: seen["persisted"].append(payload),
    )
    from orchestrator.runtime.events import OrchestratorEvent

    monkeypatch.setattr(OrchestratorEvent, "goal_text", lambda self, config: "goal")
    monkeypatch.setattr(pipeline, "run_agent_goal_split", deadline)

    asyncio.run(worker._run_wake(body, wake_role="research"))

    [payload] = seen["persisted"]
    run = payload["run"]
    assert (run["event_id"], run["status"], run["error_class"]) == ("ev-9", "failed", "timed_out")
    assert run["trigger_id"] == "trig-1"
    assert run["attempt_id"] == "att-7"
    assert run["worker_generation"] == worker._WORKER_GENERATION


def test_a_run_persist_that_failed_once_was_never_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The persist was one fire-and-forget POST: a 5xx or a dropped connection
    lost the run. It is now journaled and retried until acknowledged."""
    monkeypatch.setenv("CONDUENCE_JOURNAL_DIR", str(tmp_path))
    outcomes = ["retry", "retry", "acked"]
    attempts: list[str] = []

    async def attempt(event_id: str, payload: dict) -> str:
        attempts.append(event_id)
        return outcomes.pop(0)

    monkeypatch.setattr(worker, "_persist_run_attempt", attempt)
    monkeypatch.setattr(worker, "_delivery_sleep", _noop_async)
    payload = {"run": {"run_id": "run-1", "event_id": "ev-1"}}

    async def go() -> str:
        worker._persist_run_background(payload, journal_key="ev-1")
        assert len(list(tmp_path.glob("*.json"))) == 1
        [task] = list(worker._outstanding_deliveries)
        return await task

    assert asyncio.run(go()) == "acked"
    assert attempts == ["ev-1", "ev-1", "ev-1"]
    assert list(tmp_path.glob("*.json")) == []


def test_a_result_lost_to_a_process_restart_was_never_resent(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Results lived only in process memory, so ``os._exit`` or a restart lost
    them. A journaled result is re-sent by the next process."""
    monkeypatch.setenv("CONDUENCE_JOURNAL_DIR", str(tmp_path))
    worker._journal_write(
        "ev-1", {"state": "result", "event_id": "ev-1", "payload": {"run": {"run_id": "run-1"}}}
    )
    sent: list[tuple[str, str, dict]] = []

    async def deliver(key: str, event_id: str, payload: dict) -> str:
        sent.append((key, event_id, payload))
        return "acked"

    monkeypatch.setattr(worker, "_deliver_run", deliver)

    async def go() -> int:
        count = worker._replay_journal(interrupted_only_other_generations=False)
        await asyncio.gather(*worker._outstanding_deliveries)
        return count

    assert asyncio.run(go()) == 1
    assert sent == [("ev-1", "ev-1", {"run": {"run_id": "run-1"}})]


def test_a_wake_accepted_by_a_process_that_died_left_no_trace(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """An accepted wake whose process died (the watchdog's ``os._exit``) left
    nothing. The next process turns its journaled accept into an interrupted
    run -- but never one belonging to a wake it is itself still running."""
    monkeypatch.setenv("CONDUENCE_JOURNAL_DIR", str(tmp_path))
    book = _wake_body("ev-2:book", wake_role="book")
    book["attempt_id"] = "att-1"
    monkeypatch.setattr(worker, "_WORKER_GENERATION", "gen-dead")
    worker._journal_accept(book, wake_role="book")
    monkeypatch.setattr(worker, "_WORKER_GENERATION", "gen-live")
    worker._journal_accept(_wake_body("ev-3"), wake_role="research")
    sent: list[dict] = []

    async def deliver(key: str, event_id: str, payload: dict) -> str:
        sent.append(payload["run"])
        return "acked"

    monkeypatch.setattr(worker, "_deliver_run", deliver)

    async def go() -> None:
        worker._replay_journal()
        await asyncio.gather(*worker._outstanding_deliveries)

    asyncio.run(go())
    [run] = sent
    assert (run["event_id"], run["error_class"], run["status"]) == (
        "ev-2:book",
        "interrupted",
        "failed",
    )
    assert (run["attempt_id"], run["worker_generation"]) == ("att-1", "gen-dead")


