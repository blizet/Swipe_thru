"""Drive one complete orchestrator wake, from the ``/wake`` request to what leaves it.

Everything between the two edges is the real module: the worker's request
handler and envelope bootstrap, its config mapping and capability-token
minting, the split pipeline, the loop (planner, Reasoning, Decision), the
factual vetoes, the run payload and the execution intent. Only the edges are
replaced, each by a recording fake:

    model           ``orchestrator.loop.llm.generate_reply``     (scripted, or real in live mode)
    agent tools     ``orchestrator.loop.executor.call_agent_tool`` (frozen results)
    book prices     ``orchestrator.runtime.book_signals.market_fetcher``
    operator memory ``graph.zep_client.build_client``          (an in-process Zep)
    control plane   ``worker._post_paper_intent``, ``worker._persist_run_background``,
                    ``worker._notify_wake_complete``

So an assertion here is about what the agent as a whole accepts and emits —
the boundary a provider event, a model reply or a control plane actually sees.
"""
from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import dataclass, field
from typing import Any

import worker

AGENT_ID = "agent-int-1"
USER_ID = "user-int-1"
WAKE_TOKEN = "int-wake-token-7f3a"


def config_snapshot(**overrides: Any) -> dict[str, Any]:
    """The flat config snapshot the dispatcher puts on every wake envelope."""
    snap: dict[str, Any] = {
        "agent_id": AGENT_ID,
        "user_id": USER_ID,
        "name": "Atlas",
        "user_prompt": "US-Iran conflict is never an isolated regional event",
        "tool_catalog": ["find_markets", "get_market_snapshot", "websearch"],
        "status": "Active",
        "trading_mode": "paper",
        "model": "gpt-6-sol",
        "version": 1,
    }
    snap.update(overrides)
    return snap


def envelope(
    *,
    event_id: str = "ev-int-1",
    payload: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    wake_role: str = "research",
    **extra: Any,
) -> dict[str, Any]:
    """A ``/wake`` body as the event dispatcher sends it."""
    body: dict[str, Any] = {
        "event_id": event_id,
        "agent_id": AGENT_ID,
        "user_id": USER_ID,
        "kind": "trigger",
        "source": "newsliquid",
        "wake_role": wake_role,
        "payload": payload
        if payload is not None
        else {
            "headline": "Tanker seized in the Strait of Hormuz",
            "summary": "IRGC forces boarded a tanker overnight.",
            "local_trigger_id": "trig-int-1",
            "raw": {"text": "Tanker seized in the Strait of Hormuz"},
        },
        "config": config if config is not None else config_snapshot(),
    }
    if state is not None:
        body["state"] = state
    body.update(extra)
    return body


class _Request:
    def __init__(self, body: Any) -> None:
        self._body = body

    async def json(self) -> Any:
        return self._body


@dataclass
class WakeOutcome:
    """Everything the wake emitted, as the outside world received it."""

    response: dict[str, Any]
    persisted: list[dict[str, Any]] = field(default_factory=list)
    paper_intents: list[dict[str, Any]] = field(default_factory=list)
    completions: list[dict[str, Any]] = field(default_factory=list)
    llm: Any = None
    tools: Any = None

    @property
    def run(self) -> dict[str, Any]:
        """The one persisted run payload (a paper wake books, then reports)."""
        assert len(self.persisted) == 1, f"expected one persisted run, got {len(self.persisted)}"
        return self.persisted[0]

    @property
    def operations(self) -> list[dict[str, Any]]:
        return list((self.run.get("execution_intent") or {}).get("operations") or [])

    @property
    def loop_audit(self) -> dict[str, Any]:
        return self.run["run"]["context_snapshot"].get("loop_audit") or {}

    def everything_emitted(self) -> str:
        """Every byte that left the wake, for leak scans."""
        return json.dumps(
            {
                "persisted": self.persisted,
                "paper_intents": self.paper_intents,
                "completions": self.completions,
            },
            default=str,
            sort_keys=True,
        )

    def everything_the_model_saw(self) -> str:
        calls = getattr(self.llm, "calls", None) or []
        return "\n".join(
            f"{c.get('system', '')}\n{c.get('user', '')}\n"
            + "\n".join(str(m.get("content", "")) for m in c.get("messages") or [])
            for c in calls
        )


def reset_worker() -> None:
    """Process-level worker state a previous wake may have left behind."""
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


def _paper_booking(body: dict[str, Any]) -> dict[str, Any]:
    """What a control plane books for a paper intent: every enter opens."""
    opened = []
    for op in (body.get("execution_intent") or {}).get("operations") or []:
        if op.get("kind") != "enter":
            continue
        opened.append(
            {
                "position_id": op.get("position_id") or f"pos-{op.get('condition_id')}",
                "user_id": USER_ID,
                "agent_id": AGENT_ID,
                "condition_id": op.get("condition_id"),
                "side": str(op.get("side") or "YES").lower(),
                "status": "open",
                "stake_usd": op.get("stake_usd"),
                "entry_price": op.get("entry_price"),
                "exit_plan": op.get("exit_conditions") or [],
            }
        )
    return {"opened": opened, "closed": [], "adjusted": []}


def drive_wake(
    monkeypatch: Any,
    body: Any,
    *,
    llm: Any = None,
    tools: Any = None,
    market_fetcher: Any = None,
    zep: Any = None,
    authorization: str | None = None,
    x_conduence_auth: str | None = None,
    token: str | None = None,
    live: bool = False,
) -> WakeOutcome:
    """POST ``body`` to the worker's ``/wake`` and run the accepted wake to its end.

    ``llm`` replaces the model unless ``live``; ``tools`` replaces every agent
    tool; ``market_fetcher`` replaces the book's bulk price fetch; ``zep``
    replaces the Zep client (the wake runs without memory when it is None).
    """
    import orchestrator.loop.executor as loop_executor
    import orchestrator.loop.llm as loop_llm
    from orchestrator.runtime import book_signals

    outcome = WakeOutcome(response={}, llm=llm, tools=tools)

    # The worker refuses every request when it has no token, so a wake that
    # names none is a legitimate caller holding WAKE_TOKEN. A test that names a
    # token (or a header) is exercising the check and gets exactly what it set.
    if token is None:
        token = WAKE_TOKEN
        if authorization is None and x_conduence_auth is None:
            authorization = f"Bearer {WAKE_TOKEN}"

    async def _no_worker() -> None:
        return None

    async def _paper(body_: dict[str, Any]) -> dict[str, Any]:
        outcome.paper_intents.append(copy.deepcopy(body_))
        return _paper_booking(body_)

    monkeypatch.setattr(worker, "WAKE_AUTH_TOKEN", token)
    monkeypatch.setattr(worker, "_ensure_worker", _no_worker)
    monkeypatch.setattr(worker, "_post_paper_intent", _paper)
    monkeypatch.setattr(
        worker,
        "_persist_run_background",
        lambda payload, **_kw: outcome.persisted.append(copy.deepcopy(payload))
        if isinstance(payload, dict) and payload
        else None,
    )
    monkeypatch.setattr(
        worker, "_notify_wake_complete", lambda **kw: outcome.completions.append(dict(kw))
    )
    # The loop gives in-flight research a bounded wait; frozen tools finish
    # at once, so the wait only costs wall-clock.
    monkeypatch.setenv("ORCHESTRATOR_PENDING_RESEARCH_WAIT_S", "0")
    if llm is not None and not live:
        monkeypatch.setattr(loop_llm, "generate_reply", llm)
    if tools is not None:
        monkeypatch.setattr(loop_executor, "call_agent_tool", tools)
    if market_fetcher is not None:
        monkeypatch.setattr(book_signals, "market_fetcher", lambda state: market_fetcher)
    if zep is not None:
        monkeypatch.setenv("ZEP_API_KEY", "int-zep-key")
        monkeypatch.setattr("graph.zep_client.build_client", lambda settings: zep)

    async def _run() -> None:
        response = await worker.wake(
            _Request(body), authorization=authorization, x_conduence_auth=x_conduence_auth
        )
        outcome.response = json.loads(bytes(response.body))
        current = asyncio.current_task()
        while True:
            pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(_run())
    return outcome
