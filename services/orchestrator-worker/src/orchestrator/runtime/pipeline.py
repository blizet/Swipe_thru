"""Wake entry points — the boundary between callers and the reasoning loop.

Everything here is plumbing. The thinking lives in
``orchestrator.loop``: one ``while`` running Load Context → Reasoning →
Decision until the agent commits.

Two entry points, same loop:

- ``run_agent_goal``       — in-process (local dev, evals); a thin front for
  ``run_agent_goal_split``, so both run the same commit tail.
- ``run_agent_goal_split`` — sandbox. The loop runs lock-free; only the commit
  tail (fresh position snapshot, vetoes, payload, callback) is serialized.

Sandboxes never write to Supabase and never book a position; they POST the
payload, execution intent included, via the control-plane callback.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from orchestrator.agent.config import WakeConfig
from orchestrator.loop.record import (
    _reasoning_divergence,
    build_reply,
    finalize_run_payload_timing,
    slim_aligned_markets,
)
from orchestrator.loop.run import run_wake_loop
from orchestrator.loop.state import WakeState
from orchestrator.loop.commit import build_run_payload, size_and_veto
from contracts.runtime.run import RunPayload
from core.telemetry import (
    Timer,
    agent_trace_attrs,
    record_exception,
    set_span_attrs,
    traced_span_async,
)
from core.config import Settings

logger = logging.getLogger(__name__)

_COMMIT_LOCKS: dict[str, asyncio.Lock] = {}


def _commit_lock_for(agent_id: str) -> asyncio.Lock:
    key = (agent_id or "default").strip() or "default"
    lock = _COMMIT_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _COMMIT_LOCKS[key] = lock
    return lock


@dataclass
class OrchestratorRunResult:
    agent: WakeConfig
    reply: str
    goal: str = ""
    aligned_markets: list[dict[str, Any]] = field(default_factory=list)
    newly_monitored: int = 0
    research_runtime: str = "orchestrator"
    tool_trail: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    run_payload: dict[str, Any] | None = None
    final_action: str = "ignore_event"
    run_id: str = ""
    reasoning_divergence: float | None = None

    @property
    def success(self) -> bool:
        return self.error is None


# ---------------------------------------------------------------------------
# Event details for the ledger / UI
# ---------------------------------------------------------------------------

_SOURCE_URL_KEYS = (
    "link",
    "url",
    "source_url",
    "sourceUrl",
    "article_url",
    "articleUrl",
    "origin_url",
    "originUrl",
    "permalink",
    "href",
    "tweet_url",
    "tweetUrl",
)


def _http_url(value: Any) -> str:
    text = str(value or "").strip()
    return text[:2000] if text.startswith(("http://", "https://")) else ""


def _extract_source_url(*blobs: Any) -> str:
    """Pull an article/tweet URL from the wake payload or provider raw params."""
    for blob in blobs:
        if not isinstance(blob, dict):
            continue
        for key in _SOURCE_URL_KEYS:
            url = _http_url(blob.get(key))
            if url:
                return url
        for nested_key in ("article", "item", "data", "source", "meta"):
            nested = blob.get(nested_key)
            if not isinstance(nested, dict):
                continue
            for key in _SOURCE_URL_KEYS:
                url = _http_url(nested.get(key))
                if url:
                    return url
    return ""


def _trim_event_raw(raw: dict[str, Any], *, limit: int = 4000) -> dict[str, Any]:
    """Bounded copy of the wake's raw params for ledger storage.

    ``limit`` is a hard ceiling on the copy's ``repr``: fields are kept in
    order until the next one would cross it. Credential-shaped fields
    (``wake_facts.is_secret_key``/``is_secret_value``) are never stored.
    """
    from orchestrator.runtime.wake_facts import is_secret_key, is_secret_value

    def _clean(value: Any, cap: int) -> Any:
        if is_secret_value(value):
            return None
        if isinstance(value, str):
            return value[:cap]
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return None

    out: dict[str, Any] = {}
    for key, value in list(raw.items())[:40]:
        if is_secret_key(str(key)):
            continue
        if isinstance(value, dict):
            kept: Any = {
                str(nk): _clean(nv, 400)
                for nk, nv in list(value.items())[:20]
                if not is_secret_key(str(nk))
                and (isinstance(nv, (str, int, float, bool)) or nv is None)
                and not is_secret_value(nv)
            }
        elif isinstance(value, list):
            kept = [_clean(v, 200) for v in value[:10] if not is_secret_value(v)]
        elif is_secret_value(value):
            continue
        elif isinstance(value, (str, int, float, bool)) or value is None:
            kept = _clean(value, 800)
        else:
            continue
        candidate = {**out, str(key): kept}
        if len(repr(candidate)) > limit:
            break
        out = candidate
    return out


def event_details_from_event(event: Any) -> dict[str, Any]:
    """Ledger-facing description of the wake, preferring unwrapped provider text."""
    payload = getattr(event, "payload", None) if event is not None else None
    if not isinstance(payload, dict):
        return {}
    source = str(getattr(event, "source", "") or "").strip().lower()
    raw = payload.get("raw") if isinstance(payload.get("raw"), dict) else {}
    raw_text = str(raw.get("text") or "").strip()
    raw_title = str(raw.get("heading") or raw.get("title") or "").strip()
    heading = str(
        raw_text or payload.get("heading") or payload.get("title") or raw_title or ""
    ).strip()
    source_text = str(raw_text or raw_title or heading or "").strip()

    provider_raw = payload.get("trigger_id")
    try:
        provider_id = int(provider_raw) if provider_raw not in (None, "") else None
    except (TypeError, ValueError):
        provider_id = None

    details: dict[str, Any] = {}
    headline = str(payload.get("headline") or "").strip()
    summary = str(payload.get("summary") or raw_text or "").strip()
    if headline:
        details["headline"] = headline
    if summary:
        details["summary"] = summary
    if heading:
        details["heading"] = heading
    if source_text:
        details["source_text"] = source_text[:2000]
    if provider_id is not None:
        details["provider_strategy_id"] = provider_id
    source_url = _extract_source_url(payload, raw)
    if source_url:
        details["source_url"] = source_url
    if raw:
        details["raw"] = _trim_event_raw(raw)
    if source == "newsliquid":
        # Reported for CP pricing; sandbox does not debit. Keep in sync with
        # billing.rates.INCOMING_EVENT_MILLICP.
        details["source"] = source
        details["cp_millicp"] = 500
    for key in (
        "provider_created_at",
        "provider_created_at_ms",
        "wss_received_at",
        "wss_received_at_ms",
        "wake_request_sent_at_ms",
        "wake_accepted_at_ms",
        "worker_dequeued_at_ms",
        "agent_started_at_ms",
        "wss_to_agent_started_ms",
        "ingestion_semaphore_wait_ms",
        "sandbox_lock_wait_ms",
        "clock_skew_suspected",
        "newsliquid_event_to_wake_start_ms",
        "newsliquid_event_to_wake_accept_ms",
        "event_time_source",
    ):
        value = payload.get(key)
        if value not in (None, ""):
            details[key] = value
    return details


# ---------------------------------------------------------------------------
# Commit
# ---------------------------------------------------------------------------


async def _commit(state: WakeState, *, goal: str) -> tuple[RunPayload, OrchestratorRunResult]:
    """Turn a finished loop into a payload and a result.

    Every wake emits a high-level intent after factual vetoes, paper and live
    alike. The control plane books it: a paper intent on arrival, a live one
    once it has durably persisted the run.
    """
    state.begin_commit_timing()
    try:
        payload = build_run_payload(state, event_details=event_details_from_event(state.event))
    finally:
        state.finish_commit_timing()
    finalize_run_payload_timing(state, payload)

    result = OrchestratorRunResult(
        agent=state.config,
        reply=build_reply(state),
        goal=goal,
        aligned_markets=slim_aligned_markets(state),
        # Entries only — a wake that closed three positions did not start
        # monitoring three markets.
        newly_monitored=sum(
            1
            for op in (payload.execution_intent or {}).get("operations") or []
            if op.get("kind") == "enter"
        ),
        tool_trail=list(state.trails.tool_trail),
        # A wake that reached a decision is a success even when a tool failed
        # along the way; only a wake that never got to decide is an error.
        error=state.error,
        run_payload=payload.to_dict(),
        final_action=state.final_action,
        run_id=state.run_id or "",
        reasoning_divergence=_reasoning_divergence(state),
    )
    return payload, result


def _resolve_open_positions(
    registry: Any, config: WakeConfig, supplied: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """Positions the agent already holds, so a wake cannot double-enter.

    The sandbox passes its own snapshot; an in-process caller that passes
    nothing gets a lookup rather than a silent blind spot.
    """
    if supplied is not None:
        return [p for p in supplied if isinstance(p, dict)]
    try:
        return [
            p.to_dict()
            for p in registry.list_simulated_positions(
                agent_id=config.agent_id, status="open"
            )
        ]
    except Exception as exc:  # noqa: BLE001 — a lookup failure must not kill the wake
        logger.warning("open position lookup failed: %s", exc)
        return []


def _resolve_bankroll(
    registry: Any,
    config: WakeConfig,
    supplied: Any,
    open_positions: list[dict[str, Any]],
) -> Any:
    """What this agent may spend, derived from its own positions.

    Mirrors ``_resolve_open_positions``: a caller that already has one (the
    sandbox, which is pushed a snapshot) passes it through; an in-process caller
    gets a lookup rather than a silent default.
    """
    from contracts.agent.scoring_policy import starting_capital_for
    from orchestrator.agent import bankroll as agent_bankroll

    if supplied is not None:
        return supplied
    if registry is None:
        return agent_bankroll.from_snapshot(
            starting_capital_for(config), open_positions
        )
    # The open positions were just resolved for the vetoes; reuse them rather
    # than paying a second round trip for the same rows.
    return agent_bankroll.load_bankroll(registry, config, open_positions=open_positions)


def _resolve_trigger(event: Any, trigger: dict[str, Any] | None) -> dict[str, Any]:
    """Trigger ids come from the event payload — never a DB read on the wake path."""
    if trigger is not None:
        return trigger
    payload = getattr(event, "payload", None) if event is not None else None
    if isinstance(payload, dict):
        sid = str(payload.get("local_trigger_id") or payload.get("trigger_id") or "")
        if sid:
            return {"trigger_id": sid, "agent_status": "active"}
    return {}


def _span_attrs(
    *, config: WakeConfig, event: Any, goal: str, trigger: dict[str, Any], monitor_results: bool
) -> dict[str, Any]:
    return {
        **agent_trace_attrs(
            agent_id=config.agent_id,
            user_id=config.user_id,
            event_id=str(getattr(event, "event_id", "") or ""),
            kind=str(getattr(event, "kind", "") or ""),
            source=str(getattr(event, "source", "") or ""),
        ),
        "conduence.goal": (goal or "")[:500],
        "conduence.monitor_results": bool(monitor_results),
        "conduence.trigger_id": str(trigger.get("trigger_id") or ""),
    }


def _record_span(result: OrchestratorRunResult, timer: Timer, state: WakeState | None) -> None:
    set_span_attrs(
        {
            "conduence.run.success": result.success,
            "conduence.run.duration_ms": round(timer.ms(), 3),
            "conduence.run.error": result.error or "",
            "conduence.tool_trail_len": len(result.tool_trail),
            "conduence.decision": result.final_action,
            "conduence.reply": (result.reply or "")[:1000],
            "conduence.loop.rounds": state.round_no if state else 0,
            "conduence.loop.llm_calls": state.llm_calls if state else 0,
            "conduence.run_id": result.run_id or "",
            "conduence.reasoning_divergence": result.reasoning_divergence,
        }
    )


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


async def run_agent_goal(
    *,
    zep,
    settings: Settings,
    registry: Any,
    config: WakeConfig,
    goal: str,
    monitor_results: bool = True,
    event: Any = None,
    trigger: dict[str, Any] | None = None,
    open_positions: list[dict[str, Any]] | None = None,
    bankroll: Any = None,
    capability_token: str = "",
    # Accepted and ignored — kept so old call sites keep binding.
    wake_rules: list[dict[str, Any]] | None = None,
    prior_conviction: float | None = None,
    context_snapshot: dict[str, Any] | None = None,
) -> OrchestratorRunResult:
    """Run one wake in process (local dev, evals) on the production commit tail.

    A thin front for ``run_agent_goal_split``: it resolves the open positions
    and bankroll from ``registry`` and hands over. There is one commit tail —
    sizing, then the factual vetoes under the agent's commit lock, then
    ``_commit`` — so a test or eval that goes through here exercises exactly
    what a sandbox wake does. It used to run the vetoes inside the loop with no
    lock and no re-size, which let the two paths drift apart.
    """
    del wake_rules, prior_conviction, context_snapshot
    held = _resolve_open_positions(registry, config, open_positions)
    return await run_agent_goal_split(
        zep=zep,
        settings=settings,
        config=config,
        goal=goal,
        monitor_results=monitor_results,
        event=event,
        trigger=trigger,
        open_positions=held,
        bankroll=_resolve_bankroll(registry, config, bankroll, held),
        capability_token=capability_token,
    )


async def run_agent_goal_split(
    *,
    zep,
    settings: Settings,
    config: WakeConfig,
    goal: str,
    monitor_results: bool = True,
    event: Any = None,
    trigger: dict[str, Any] | None = None,
    open_positions: list[dict[str, Any]] | None = None,
    bankroll: Any = None,
    commit_lock: asyncio.Lock | None = None,
    refresh_open_positions: Any | None = None,
    refresh_bankroll: Any | None = None,
    on_committed: Any | None = None,
    snapshot_open_positions: Any | None = None,
    early_flush: Any | None = None,
    capability_token: str = "",
    wake_role: str = "unified",
    pending_splice: Any = None,
) -> OrchestratorRunResult:
    """Sandbox wake path: the loop runs concurrently, the commit is serialized.

    The loop is the slow part and touches no shared state, so it runs outside
    the lock. Only the tail — refreshing the open-position snapshot, applying
    the vetoes that depend on it, opening paper positions, and firing the
    callback — needs to be one-at-a-time per agent.

    ``wake_role`` is the sandbox's dual-queue fork: ``"research"`` (open only,
    book check skipped) or ``"book"`` (review only, no entries). Defaults to
    ``"unified"`` — everything outside the sandbox's split worker pool keeps
    doing both jobs in one wake, unchanged.
    """
    timer = Timer()
    trigger = _resolve_trigger(event, trigger)
    attrs = {
        **_span_attrs(
            config=config,
            event=event,
            goal=goal,
            trigger=trigger,
            monitor_results=monitor_results,
        ),
        "conduence.split_runtime": True,
    }
    async with traced_span_async("orchestrator.run_agent_goal_split", attrs):
        state: WakeState | None = None
        try:
            state = await run_wake_loop(
                settings=settings,
                config=config,
                event=event,
                goal=goal,
                trigger=trigger,
                open_positions=open_positions,
                bankroll=bankroll,
                capability_token=capability_token,
                zep=zep,
                monitor_results=monitor_results,
                # Deferred: the vetoes need the position snapshot taken under
                # the lock, not the stale one this wake started with.
                apply_vetoes=False,
                commit_lock=commit_lock,
                refresh_open_positions=snapshot_open_positions,
                early_flush=early_flush,
                wake_role=wake_role,
                pending_splice=pending_splice,
            )

            # Prefer the caller-supplied lock. Never invent a throwaway Lock()
            # per call — that serializes nothing when commit_lock is omitted.
            lock = commit_lock if commit_lock is not None else _commit_lock_for(
                str(getattr(config, "agent_id", "") or "default")
            )
            async with lock:
                state.begin_commit_timing()
                if callable(refresh_open_positions):
                    fresh = refresh_open_positions()
                    if asyncio.iscoroutine(fresh):
                        fresh = await fresh
                    if isinstance(fresh, list):
                        state.book.positions = [p for p in fresh if isinstance(p, dict)]
                if callable(refresh_bankroll):
                    # Sizing ran outside the lock against a snapshot another
                    # wake may since have spent from. Re-size before committing,
                    # or two overlapping wakes each fund from the same dollars.
                    fresh_bankroll = refresh_bankroll()
                    if asyncio.iscoroutine(fresh_bankroll):
                        fresh_bankroll = await fresh_bankroll
                    if fresh_bankroll is not None:
                        state.book.bankroll = fresh_bankroll
                # Sizing ran outside the lock; re-size under it against the
                # current bankroll, after the vetoes that need no stake, so a
                # vetoed entry never funds itself out of the others' pot.
                size_and_veto(state)
                payload, result = await _commit(state, goal=goal)
                if callable(on_committed):
                    committed = on_committed(payload.to_dict())
                    if asyncio.iscoroutine(committed):
                        await committed
        except Exception as exc:
            record_exception(exc)
            set_span_attrs(
                {
                    "conduence.run.success": False,
                    "conduence.run.duration_ms": round(timer.ms(), 3),
                }
            )
            raise
        _record_span(result, timer, state)
        return result


def reset_compiled_graph() -> None:
    """No-op. The loop is a plain ``while``; there is no graph left to compile.

    Kept because the eval harness calls it after hot-reloading agent modules.
    """
    return None
