"""The orchestrator loop: Load Context → Reasoning → Decision → repeat.

Every test here drives the real loop with a scripted model, so what is being
checked is the control flow and the deterministic layers around it — not the
model's judgement.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from types import SimpleNamespace

import pytest

import agents.store as store_module
import orchestrator.loop.context as loop_context
import orchestrator.loop.executor as loop_executor
import orchestrator.loop.llm as loop_llm
from orchestrator.agent.bankroll import Bankroll
from agents.config import AgentConfig
from contracts.agent.scoring_policy import MAX_FRACTION
from agents.store import AgentRegistry, JsonFileAgentStore
from contracts.agent.config import GraphBinding
from orchestrator.loop.context import MAX_CONTEXT_STEPS
from orchestrator.loop.run import run_wake_loop
from orchestrator.loop.state import ACT_ENTER, ACT_GATHER, ACT_SKIP, WakeState
from orchestrator.loop.vetoes import (
    VETO_MEMORY_PATH_INVALID,
    VETO_MEMORY_UNAVAILABLE,
    VETO_OUT_OF_MEMORY_SCOPE,
    VETO_ADJUST_WRONG_ROLE,
    VETO_CLUSTER_EXPOSURE,
    VETO_ENTRY_WRONG_ROLE,
    VETO_EXIT_NO_PRICE,
    VETO_EXIT_WRONG_ROLE,
    VETO_INSUFFICIENT_CAPITAL,
    VETO_OPEN_POSITION,
    VETO_UNKNOWN_MARKET,
)
from orchestrator.runtime.events import OrchestratorEvent


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class ScriptedLLM:
    """Stands in for ``core.llm.generate_reply``, keyed by loop step.

    Each step gets a queue of responses. The last one repeats, so a test only
    has to script the passes whose answers actually differ.
    """

    def __init__(self, **scripts: list) -> None:
        self.scripts = {key: list(value) for key, value in scripts.items()}
        self.calls: list[dict] = []

    def __call__(self, settings, **kwargs):
        meta = kwargs.get("context_meta") or {}
        step = str(meta.get("loop_step") or "").removesuffix("_repair")
        user_turn = "\n".join(
            m.get("content", "") for m in kwargs.get("messages") or []
        )
        system = "\n".join(b.get("text", "") for b in kwargs.get("system_blocks") or [])
        self.calls.append(
            {
                "step": step,
                "round": meta.get("loop_round"),
                "user": user_turn,
                "system": system,
                "system_blocks": list(kwargs.get("system_blocks") or []),
                "prompt_cache": kwargs.get("prompt_cache"),
                "prompt_cache_key": kwargs.get("prompt_cache_key"),
                "response_format": kwargs.get("response_format"),
                "reasoning_effort": kwargs.get("reasoning_effort"),
                "reasoning_effort_explicit": bool(kwargs.get("reasoning_effort_explicit")),
                "max_tokens": kwargs.get("max_tokens"),
                "reasoning_max_tokens": kwargs.get("reasoning_max_tokens"),
                "messages": [dict(m) for m in kwargs.get("messages") or []],
                "watched": kwargs.get("on_delta") is not None,
                "context_meta": dict(meta),
            }
        )
        queue = self.scripts.get(step)
        if not queue:
            raise AssertionError(f"no scripted response for step {step!r}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        text = item if isinstance(item, str) else json.dumps(item)
        # Stream the reply through the running guardrail's watcher the way
        # core.llm does: piece by piece, then told the stream ended. A watcher
        # that steers raises StreamSteered, cancelling the "call".
        watcher = kwargs.get("on_delta")
        if watcher is not None:
            seen = ""
            for start in range(0, len(text), 25):
                piece = text[start : start + 25]
                seen += piece
                watcher(piece, seen)
            finish = getattr(watcher, "finish", None)
            if callable(finish):
                finish(seen)
        return text

    def user_turns(self, step: str) -> list[str]:
        return [c["user"] for c in self.calls if c["step"] == step]

    def systems(self, step: str) -> list[str]:
        return [c["system"] for c in self.calls if c["step"] == step]

    def full_prompts(self, step: str) -> list[str]:
        """Everything the model saw, whichever block carried it.

        The evidence window rides in a system block after the cache breakpoint
        rather than in the user turn, so "did the model see this evidence?" is a
        question about the whole prompt, not one channel of it.
        """
        return [
            f"{c['system']}\n{c['user']}" for c in self.calls if c["step"] == step
        ]

    def count(self, step: str) -> int:
        return sum(1 for c in self.calls if c["step"] == step)


def market(condition_id="0x1", *, price=0.30, closed=False, end_date=None, question="Will X?"):
    row = {
        "conditionId": condition_id,
        "slug": f"slug-{condition_id}",
        "question": question,
        "outcomes": ["Yes", "No"],
        "outcomePrices": [price, round(1.0 - price, 4)],
        # A zero-spread book: each side's ask is its quoted price. Entries are
        # sized and booked at the ask, and a side with none is refused.
        "yes_ask": price,
        "no_ask": round(1.0 - price, 4),
        # The venue's own order terms, as the Polymarket quote enrichment stamps
        # them on a real row. An entry on a row without them is never sized.
        "min_order_size": 5,
        "fee_rate": 0,
        "fee_exponent": 1,
        "closed": closed,
    }
    if end_date:
        row["endDate"] = end_date
    return row


def _bulk_fetcher(*, price=None, closed=False, per_cid=None):
    async def _fetch(condition_ids):
        out = {}
        for cid in condition_ids:
            row = per_cid(cid) if per_cid is not None else market(cid, price=price, closed=closed)
            if row is not None:
                out[cid] = row
        return out

    return _fetch


def tool_stub(responses: dict):
    seen: list[tuple[str, dict]] = []

    async def _call(name, arguments=None, **kwargs):
        args = dict(arguments or {})
        seen.append((name, args))
        if name not in responses:
            return {"tool": name, "success": False, "data": None, "error": "no such tool"}
        value = responses[name]
        if isinstance(value, list):
            data = value.pop(0) if len(value) > 1 else value[0]
        else:
            data = value
        return {"tool": name, "success": True, "data": data, "error": None}

    _call.seen = seen  # type: ignore[attr-defined]
    return _call


PLAN_FIND = {
    "plan": "find candidate markets",
    "calls": [{"tool": "find_markets", "arguments": {"query": "hormuz tanker"}}],
}
PLAN_NOTHING = {"plan": "nothing further needed", "calls": []}


def decision_enter(*entries, summary="entering"):
    return {
        "working_state": {"thesis": "t", "open_questions": []},
        "act": "enter",
        "entries": list(entries),
        "summary": summary,
    }


def entry(
    condition_id="0x1",
    *,
    side="YES",
    p=0.55,
    m=0.30,
    confidence=0.7,
    stake=200.0,
    exit_conditions=None,
):
    row = {
        "condition_id": condition_id,
        "side": side,
        "estimated_probability": p,
        "market_probability": m,
        "confidence": confidence,
        "stake_usd": stake,
        "rationale": "priced too low versus the base rate",
    }
    # Every entry must name both levels (vetoes.has_exit_levels); default to a
    # take-profit above and a stop-loss below the price it is entered at.
    if exit_conditions is None:
        exit_conditions = [
            {"type": "take_profit", "threshold": round(min(0.99, m + 0.2), 4)},
            {"type": "stop_loss", "threshold": round(max(0.01, m - 0.1), 4)},
        ]
    row["exit_conditions"] = exit_conditions
    return row


def reasoning_says(
    narrative="thinking",
    *,
    route="decide",
    candidates=None,
    recall=None,
    request=None,
):
    """A structured reasoning reply.

    A plain string is still a valid script — Reasoning keeps any text it gets
    and treats it as the narrative — so existing tests need no change. Use this
    when the test is about the structure rather than the prose.
    """
    out = {"narrative": narrative, "route": route}
    if candidates is not None:
        out["candidates"] = candidates
    if recall is not None:
        out["recall"] = recall
    if request is not None:
        out["context_request"] = request
    return out


def context_request(
    description="find later-expiry markets for this event",
    *,
    purpose="expand_market_set",
    question_id=None,
    targets=None,
    recall_checked=None,
):
    out = {"purpose": purpose, "description": description}
    if question_id is not None:
        out["question_id"] = question_id
    if targets is not None:
        out["targets"] = targets
    if recall_checked is not None:
        out["recall_checked"] = recall_checked
    return out


DECISION_GATHER = {
    "working_state": {"thesis": "forming", "open_questions": ["how liquid?"]},
    "act": "gather",
    "gap": "current liquidity for the two Hormuz markets",
    "summary": "need liquidity",
}
DECISION_SKIP = {
    "working_state": {"thesis": "no edge"},
    "act": "skip",
    "skip_reason": "market already prices the disruption at 0.62",
    "summary": "priced in",
}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "_store", JsonFileAgentStore(tmp_path))
    store_module._list_cache.clear()
    return AgentRegistry("sb-test-user")


def make_config(**overrides) -> AgentConfig:
    base = {
        "user_id": "sb-test-user",
        "name": "Atlas",
        "user_prompt": "US-Iran conflict is never an isolated regional event",
        "tool_catalog": ["find_markets", "get_market_snapshot", "websearch"],
    }
    base.update(overrides)
    return AgentConfig(**base)


def make_wake_state(**overrides) -> WakeState:
    """Build the production state, rejecting unknown or misspelled fields."""
    base = {
        "config": make_config(),
        "settings": SimpleNamespace(llm_provider="anthropic", model="claude-sonnet-4-6"),
    }
    base.update(overrides)
    return WakeState(**base)


def make_event() -> OrchestratorEvent:
    return OrchestratorEvent(
        kind="trigger",
        user_id="sb-test-user",
        agent_id="agent-1",
        source="test",
        event_id="ev-test-1",
        payload={
            "headline": "Tanker seized in the Strait of Hormuz",
            "summary": "IRGC forces boarded a tanker overnight.",
            "local_trigger_id": "trig-test",
            "raw": {"text": "Tanker seized in the Strait of Hormuz"},
        },
    )


def run_loop(monkeypatch, *, llm, tools=None, config=None, settings=None, **kwargs):
    monkeypatch.setattr(loop_llm, "generate_reply", llm)
    # The loop now gives in-flight research a bounded chance to land BEFORE
    # Reasoning, not only after Decision. Scripted tools that never complete
    # would otherwise burn the full 8s window on every pass. Tests that care
    # about the wait set this themselves; the default here keeps the suite fast.
    monkeypatch.setenv("ORCHESTRATOR_PENDING_RESEARCH_WAIT_S", "0")
    if tools is not None:
        monkeypatch.setattr(loop_executor, "call_agent_tool", tools)
    return asyncio.run(
        run_wake_loop(
            settings=settings
            or SimpleNamespace(
                llm_provider="anthropic", model="claude-sonnet-4-6"
            ),
            config=config or make_config(),
            event=make_event(),
            goal="Agent objective:\nUS-Iran\n\nIncoming event (trigger):\nTanker seized",
            trigger={"trigger_id": "trig-test", "agent_status": "active"},
            **kwargs,
        )
    )


def _enter_with(monkeypatch, entries, *, tools=None, config=None, **kwargs):
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["r"],
        decision=[decision_enter(*entries)],
    )
    return run_loop(
        monkeypatch,
        llm=llm,
        tools=tools or tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        config=config,
        **kwargs,
    )


def held_position(
    *, position_id="sim-1", condition_id="0x9", entry=0.30, stake=200.0, take_profit=0.45
):
    return {
        "position_id": position_id,
        "user_id": "sb-test-user",
        "agent_id": "agent-1",
        "condition_id": condition_id,
        "title": "Held market",
        "side": "yes",
        "status": "open",
        "stake_usd": stake,
        "entry_price": entry,
        "last_mark_price": entry,
        "last_checked_at": 0,
        "exit_plan": [
            {"type": "take_profit", "threshold": take_profit, "description": "tp"}
        ],
    }


def _settle_with(monkeypatch, *, positions, mark, decision=None, closed=False, **kwargs):
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(
        book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=mark, closed=closed)
    )
    llm = ScriptedLLM(
        load_context=[PLAN_FIND],
        reasoning=["r"],
        decision=[decision or DECISION_SKIP],
    )
    return run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        open_positions=positions,
        **kwargs,
    )


def _exit_wake(monkeypatch, decision, *, positions=None, mark=0.36, **kwargs):
    from orchestrator.runtime import book_signals

    monkeypatch.setattr(book_signals, "market_fetcher", lambda state: _bulk_fetcher(price=mark))
    llm = ScriptedLLM(
        load_context=[PLAN_NOTHING], reasoning=["r"], decision=[decision]
    )
    return run_loop(
        monkeypatch,
        llm=llm,
        tools=tool_stub({"find_markets": {"markets": [market("0x1")]}}),
        open_positions=positions if positions is not None else [held_position(condition_id="0x9")],
        **kwargs,
    )


def exit_item(position_id="sim-1", *, condition_id="0x9", reason="thesis_invalidated"):
    return {
        "position_id": position_id,
        "condition_id": condition_id,
        "reason": reason,
        "rationale": "the strait reopened [ev-1]",
    }


def adjustment_item(
    position_id="sim-1",
    *,
    condition_id="0x9",
    exit_conditions=None,
):
    return {
        "position_id": position_id,
        "condition_id": condition_id,
        "exit_conditions": (
            exit_conditions
            if exit_conditions is not None
            else [{"type": "stop_loss", "threshold": 0.20, "description": "widened"}]
        ),
        "rationale": "volatility picked up since entry [ev-2]",
        "confidence": 0.7,
    }


# ---------------------------------------------------------------------------
# Operator memory: an in-process Zep holding one small memory graph
# ---------------------------------------------------------------------------

MEMORY_ZEP_USER = "zu-g1"
# One graph, laid out so a "tariff" search has a fact at every distance:
#   User ─ tariff headlines ─ trade deals ─ shipping lanes ─ strait of hormuz
#   User ─ bitcoin intraday            (reachable only through the User node)
_U, _T, _D, _H, _X, _B = (
    "cccc0000-0000-4000-8000-000000000000",
    "cccc0001-0000-4000-8000-000000000000",
    "cccc0002-0000-4000-8000-000000000000",
    "cccc0003-0000-4000-8000-000000000000",
    "cccc0004-0000-4000-8000-000000000000",
    "cccc0005-0000-4000-8000-000000000000",
)
TEACHING_TARIFFS = "Tariff headlines often reverse; act only on a signed executive order, and size 1% max."
TEACHING_DEALS = "Trade deals pass through framework, signature and ratification; treat each as distinct."
TEACHING_BITCOIN = "For bitcoin intraday markets, stand down in the last 20 minutes."


def _edge(uuid, source, target, fact, episodes, created, **times):
    return {
        "uuid_": uuid,
        "name": "RELATES_TO",
        "fact": fact,
        "source_node_uuid": source,
        "target_node_uuid": target,
        "episodes": episodes,
        "created_at": created,
        "valid_at": times.get("valid_at"),
        "invalid_at": times.get("invalid_at"),
        "expired_at": times.get("expired_at"),
    }


def memory_graph() -> dict:
    """Three teachings, six active facts, three inactive ones (at 2026-01-01)."""
    e1, e2, e3 = (
        "aaaa0001-0000-4000-8000-000000000000",
        "aaaa0002-0000-4000-8000-000000000000",
        "aaaa0003-0000-4000-8000-000000000000",
    )
    return {
        "episodes": [
            {"uuid_": e2, "content": TEACHING_DEALS, "created_at": "2025-12-02T00:00:00Z"},
            {"uuid_": e1, "content": TEACHING_TARIFFS, "created_at": "2025-12-01T00:00:00Z"},
            {"uuid_": e3, "content": TEACHING_BITCOIN, "created_at": "2025-12-03T00:00:00Z"},
        ],
        "nodes": [
            {"uuid_": _U, "name": MEMORY_ZEP_USER, "labels": ["User"], "summary": ""},
            {"uuid_": _T, "name": "tariff headlines", "labels": ["Topic"], "summary": ""},
            {"uuid_": _D, "name": "trade deals", "labels": ["Topic"], "summary": ""},
            {"uuid_": _H, "name": "shipping lanes", "labels": ["Topic"], "summary": ""},
            {"uuid_": _X, "name": "strait of hormuz", "labels": ["Place"], "summary": ""},
            {"uuid_": _B, "name": "bitcoin intraday", "labels": ["Market"], "summary": ""},
        ],
        "edges": [
            _edge("bbbb0001-0000-4000-8000-000000000000", _U, _T,
                  "User treats tariff headlines as unreliable", [e1], "2025-12-01T00:00:01Z"),
            _edge("bbbb0002-0000-4000-8000-000000000000", _T, _D,
                  "Headline reversals delay trade deals", [e2], "2025-12-02T00:00:01Z"),
            _edge("bbbb0003-0000-4000-8000-000000000000", _D, _H,
                  "Trade deals reroute shipping lanes", [e2], "2025-12-02T00:00:02Z"),
            _edge("bbbb0004-0000-4000-8000-000000000000", _H, _X,
                  "Tanker seizures in the strait close shipping lanes", [e2], "2025-12-02T00:00:03Z"),
            _edge("bbbb0005-0000-4000-8000-000000000000", _U, _B,
                  "User stands down on bitcoin intraday near expiry", [e3], "2025-12-03T00:00:01Z"),
            _edge("bbbb0006-0000-4000-8000-000000000000", _U, _T,
                  "Watch the Federal Register for new instruments", [], "2025-12-04T00:00:00Z"),
            _edge("bbbb0007-0000-4000-8000-000000000000", _U, _B,
                  "User trusts every crypto headline", [e3], "2025-12-03T00:00:02Z",
                  invalid_at="2025-12-10T00:00:00Z"),
            _edge("bbbb0008-0000-4000-8000-000000000000", _U, _B,
                  "User trades bitcoin intraday freely", [e3], "2025-12-03T00:00:03Z",
                  expired_at="2025-12-11T00:00:00Z"),
            _edge("bbbb0009-0000-4000-8000-000000000000", _U, _D,
                  "User will ignore trade deals", [e2], "2025-12-02T00:00:04Z",
                  valid_at="2026-06-01T00:00:00Z"),
        ],
    }


def _words(text: str) -> set[str]:
    # Four letters and up, so "the" and "for" never make two texts match.
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").lower()) if len(w) > 3}


class FakeZep:
    """The Zep calls the wake makes, against graphs held in memory.

    ``graph.search`` matches on shared words, so what a query hits is decided by
    what a test writes. Every call is counted; ``fail=True`` makes every one
    raise, the way an unreachable Zep does.
    """

    def __init__(self, graphs: dict | None = None, *, fail: bool = False) -> None:
        self.graphs = graphs if graphs is not None else {MEMORY_ZEP_USER: memory_graph()}
        self.fail = fail
        self.calls: Counter = Counter()
        self.searched: list[tuple[str, str, str]] = []
        self.graph = SimpleNamespace(
            episode=SimpleNamespace(get_by_user_id=self._episodes),
            edge=SimpleNamespace(get_by_user_id=self._edges),
            node=SimpleNamespace(get_by_user_id=self._nodes),
            search=self._search,
        )

    def _hit(self, what: str) -> None:
        self.calls[what] += 1
        if self.fail:
            raise RuntimeError("zep unreachable")

    def _rows(self, user_id: str, kind: str) -> list[dict]:
        return list((self.graphs.get(user_id) or {}).get(kind) or [])

    def _page(self, rows: list[dict], limit: int, uuid_cursor: str | None) -> list:
        start = 0
        if uuid_cursor:
            start = [r["uuid_"] for r in rows].index(uuid_cursor) + 1
        return [SimpleNamespace(**r) for r in rows[start:start + limit]]

    def _episodes(self, user_id, lastn=None, **_kwargs):
        self._hit("episodes")
        return SimpleNamespace(episodes=[SimpleNamespace(**r) for r in self._rows(user_id, "episodes")])

    def _edges(self, *, user_id, limit=50, uuid_cursor=None):
        self._hit("edges")
        return self._page(self._rows(user_id, "edges"), limit, uuid_cursor)

    def _nodes(self, *, user_id, limit=50, uuid_cursor=None):
        self._hit("nodes")
        return self._page(self._rows(user_id, "nodes"), limit, uuid_cursor)

    def _search(self, *, query, user_id, scope, reranker=None, limit=10):
        self._hit("search")
        self.searched.append((user_id, scope, query))
        wanted = _words(query)
        if scope == "edges":
            rows = [r for r in self._rows(user_id, "edges") if wanted & _words(r["fact"])]
            return SimpleNamespace(edges=[SimpleNamespace(**r) for r in rows[:limit]], nodes=None)
        rows = [r for r in self._rows(user_id, "nodes") if wanted & _words(r["name"])]
        return SimpleNamespace(nodes=[SimpleNamespace(**r) for r in rows[:limit]], edges=None)


def memory_config(**overrides) -> AgentConfig:
    """An agent bound to the one graph ``FakeZep`` holds."""
    return make_config(
        graphs=[GraphBinding(graph_id="g-1", priority=1, zep_user_id=MEMORY_ZEP_USER)],
        **overrides,
    )


def node_ids(graph: dict | None = None) -> dict[str, str]:
    """name -> ``n-…`` short id, exactly as the wake's snapshot assigns them."""
    from orchestrator.loop.memory import _short_ids

    rows = (graph or memory_graph())["nodes"]
    short = _short_ids(sorted(r["uuid_"] for r in rows), prefix="n-")
    return {r["name"]: short[r["uuid_"]] for r in rows}


def seeded(plan: dict, *names: str, graph: dict | None = None) -> dict:
    """An opening planner reply naming these entities as its memory seeds."""
    ids = node_ids(graph)
    return {**plan, "seed_node_ids": [ids[name] for name in names], "memory_ids": []}


