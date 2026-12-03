"""The loop itself: an explicit state machine, no numbered passes.

    LOAD_CONTEXT ──(always)────────────────▶ REASONING
    REASONING ──(route: decide)───────────▶ DECISION
    REASONING ──(route: request_context)──▶ LOAD_CONTEXT
    DECISION ──(act: gather)──────────────▶ LOAD_CONTEXT
    DECISION ──(act: reason)──────────────▶ REASONING
    DECISION ──(act: enter|skip)──────────▶ DONE

No node hardcodes the next one: every edge is chosen by the structured
signal the node itself produced (Reasoning's ``route``, Decision's ``act``).
LOAD_CONTEXT has exactly one successor, REASONING.

The loop terminates on a committing act (enter/skip) or when the wake budget
runs out. The budget is a single object — LLM calls, tool calls, deadline —
and is checked at every node entry while the two-call reserve still covers a
forced Decision, so a spent wake can always say so. When the budget is
exhausted the active node receives the "commit now" trigger: REASONING has its
request_context edge blocked, and DECISION is forced to commit with the actual
cause stated in its prompt.

Two caps guard the remaining cycles, because the budget is meant to bound
cost, not to be the mechanism that stops a stalled wake:

- ``R → LOAD_CONTEXT`` at most twice per wake, plus once-per-question
  exhaustion shared with Decision's gather.
- ``D → REASONING`` at most twice consecutively — reasoning again over the
  same facts is not a substitute for deciding.

Entry state is chosen by role: the sandbox's reserved book worker starts at
REASONING with the open book and no gathering; research and unified wakes
start at LOAD_CONTEXT.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from orchestrator.agent import bankroll as agent_bankroll
from contracts.agent.scoring_policy import starting_capital_for
from contracts.runtime.time import TimeCapability
from orchestrator.loop.context import (
    _merge_recall_ids,
    await_pending_research,
    bootstrap_book_context,
    build_window,
    cancel_pending_research,
    harvest_research,
    load_context,
    run_readonly,
)
from orchestrator.loop import memory as operator_memory
from orchestrator.loop import memory_scope
from orchestrator.loop import prompts
from orchestrator.loop.decision import decide, request_already_exhausted
from orchestrator.loop.reasoning import reason, reuse_previous_reasoning
from orchestrator.loop.state import (
    ACT_GATHER,
    ACT_REASON,
    ACT_SKIP,
    BudgetExhausted,
    ContextRequest,
    ContextTarget,
    PassRecord,
    ROUTE_REQUEST_CONTEXT,
    Decision,
    WakeBudget,
    WakeState,
    utc_iso_now,
)
from orchestrator.loop.shortlist import forward as forward_to_decision
from orchestrator.loop.vetoes import apply_factual_vetoes
from orchestrator.loop.commit import size_and_veto
from orchestrator.mcp.memory_tools import (
    MEMORY_TOOL_CATALOG,
    MEMORY_TOOL_NAMES,
    memory_manifest,
    memory_tools_available,
    resolve_memory_bindings,
)
from contracts.runtime.run import new_id
from orchestrator.runtime.wake_facts import normalize_wake_facts
from orchestrator.runtime import book_signals
from contracts.security.capability_tokens import remint_capability_token
from unified_mcp.manifest import TOOL_NAMES, agent_tool_catalog

from orchestrator.loop.state import BookContext

from orchestrator.loop.state import WakeTiming

logger = logging.getLogger(__name__)

NODE_LOAD_CONTEXT = "load_context"
NODE_REASONING = "reasoning"
NODE_DECISION = "decision"
NODE_DONE = "done"

# Reasoning is the cut vertex of every cycle, so the two caps here bound every
# way the machine can spin without producing a decision.
_MAX_CONSECUTIVE_REASON_LAPS = 2
_MAX_REASONING_REQUESTS_PER_WAKE = 2
_MAX_REASONING_WEB_QUESTIONS = 2
# Same ceiling as Decision's verify_memory.
_MAX_REASONING_MEMORY_QUESTIONS = 2


def reasoning_memory_calls(state: WakeState, reasoning: Any) -> list[dict[str, Any]]:
    """The memory searches Reasoning asked for, as ``search_memory_graph`` calls.

    None when the wake has no usable memory: the same gate Decision's
    ``verify_memory`` passes (``decision._verification_calls``).
    """
    if not state.memory.memory_enabled or state.memory.memory_graph_empty:
        return []
    if "search_memory_graph" not in state.allowed_tools:
        return []
    queries = [
        str(q or "").strip()
        for q in (getattr(reasoning, "memory_questions", None) or [])
        if str(q or "").strip()
    ][:_MAX_REASONING_MEMORY_QUESTIONS]
    return [{"tool": "search_memory_graph", "arguments": {"query": q}} for q in queries]


def _trigger_id(event: Any, trigger: dict[str, Any] | None) -> str:
    """Local Conduence trigger id — never the numeric provider id."""
    if isinstance(trigger, dict):
        sid = str(trigger.get("trigger_id") or "").strip()
        if sid:
            return sid
    payload = getattr(event, "payload", None) if event is not None else None
    if isinstance(payload, dict):
        return str(payload.get("local_trigger_id") or "").strip()
    return ""


def _active_rules(config: Any, time_cap: TimeCapability) -> list[dict[str, Any]]:
    """The operator's standing orders, for the prompt.

    Advisory only: rules are shown to the agent so it can obey them, and their
    ids are recorded, but they do not mechanically block an entry.
    """
    del time_cap
    # Rules arrive on the wake config snapshot. Sandbox never reads the ledger.
    rows = list(getattr(config, "instruction_rules", None) or [])
    if not rows:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        text = str(row.get("description") or row.get("title") or "").strip()
        if not text:
            continue
        out.append({"rule_id": str(row.get("rule_id") or ""), "text": text})
    return out


def _resolve_tools(state: WakeState) -> str | None:
    """Work out what this agent may call, and build its catalog.

    Returns an error string when the agent has no usable tools.
    """
    config = state.config
    requested = list(dict.fromkeys(config.tool_catalog or []))
    allowed = {name for name in requested if name in TOOL_NAMES}
    if not allowed:
        return f"Agent {config.name} has no enabled Unified MCP tools."

    state.memory.bindings = resolve_memory_bindings(config)
    try:
        priority = getattr(config, "user_graph_priority", None)
        user_priority = int(priority) if priority is not None else None
    except (TypeError, ValueError):
        user_priority = None
    include_personal = user_priority is not None

    state.memory.memory_enabled = memory_tools_available(
        zep=state.zep, bindings=state.memory.bindings, include_personal=include_personal
    )
    # Memory tools are not gated by the MCP allowlist — they are in-process.
    if state.memory.memory_enabled:
        allowed |= set(MEMORY_TOOL_NAMES)
    state.allowed_tools = allowed

    state.memory.graph_manifest = memory_manifest(
        state.memory.bindings,
        include_personal=include_personal,
        user_graph_priority=user_priority,
    )
    state.memory.memory_scope_enforced = memory_scope.enforced_for(state)

    # The static catalog is always rebuilt from the allowlist: memory tools
    # change with Zep availability and stay off the cacheable prefix.
    mcp_tools = sorted(allowed - set(MEMORY_TOOL_NAMES))
    static_catalog = agent_tool_catalog(mcp_tools)
    memory_catalog = MEMORY_TOOL_CATALOG if state.memory.memory_enabled else ""
    state.static_tool_catalog = static_catalog
    state.memory.memory_tool_catalog = memory_catalog
    state.tool_catalog = (
        f"{static_catalog}\n{memory_catalog}".strip()
        if memory_catalog
        else static_catalog
    )
    return None


def _validate(state: WakeState) -> str | None:
    """Cheap preconditions. Returns an error string, or None to proceed."""
    config = state.config
    if not config.is_active:
        return f"Agent {config.name} is not Active (status={config.status})."

    kind = str(getattr(state.event, "kind", "") or "")
    sid = _trigger_id(state.event, state.trigger)
    if state.monitor_results or kind in {"trigger", "news", "new_market", "graph_update", ""}:
        if not sid and state.monitor_results:
            return "trigger_id is required for orchestrator execution"
        agent_status = str((state.trigger or {}).get("agent_status") or "active").lower()
        if sid and agent_status not in {"active", ""}:
            return f"trigger {sid} is {agent_status}; ignoring event"

    if not state.goal.strip():
        return "goal is required"
    return _resolve_tools(state)


def _seed_held_ids(state: WakeState) -> None:
    """Make the agent's own positions groundable identifiers.

    ``id_registry`` is otherwise filled only from tool results, and detail tools
    refuse an identifier that never came back from one. That left the agent
    unable to look up a market it already holds: the planner's
    ``get_market_snapshot`` call was dropped as ungrounded before it ran. A
    position is at least as real as a search hit, so it belongs in the registry.
    """
    for position in state.book.positions or []:
        if not isinstance(position, dict):
            continue
        cid = str(position.get("condition_id") or "").strip().lower()
        if cid:
            state.trails.id_registry["condition_id"].add(cid)
        slug = str(position.get("slug") or "").strip().lower()
        if slug:
            state.trails.id_registry["slug"].add(slug)


_TWEET_URL = re.compile(r"(?:x|twitter)\.com/[^/\s]+/status/(\d{5,25})", re.IGNORECASE)


def _seed_wake_ids(state: WakeState) -> None:
    """Make the identifiers the wake itself carries groundable.

    A NewsLiquid wake for a post carries its ``tweet_id`` (and the post's URL),
    but the registry was filled only from tool results, so the planner's
    ``get_twitter_tweet_by_id`` on the very tweet that woke it was refused as
    ungrounded — "was not returned by any tool in this wake". The trigger is
    an input at least as real as a search hit.
    """
    facts = state.wake_facts if isinstance(state.wake_facts, dict) else {}
    tweet_ids = {str(facts.get("tweet_id") or "").strip()}
    for key in ("source_url", "link"):
        match = _TWEET_URL.search(str(facts.get(key) or ""))
        if match:
            tweet_ids.add(match.group(1))
    extra = facts.get("extra_facts") if isinstance(facts.get("extra_facts"), dict) else {}
    match = _TWEET_URL.search(str(extra.get("link") or ""))
    if match:
        tweet_ids.add(match.group(1))
    state.trails.id_registry["tweet_id"].update(t.lower() for t in tweet_ids if t)


def _refresh_capability_token(state: WakeState) -> None:
    """Remint the MCP capability token before each loop round.

    ``mint_capability_token`` uses a 900s TTL. A wake that runs long (or stalls
    on a slow LLM/tool call) can run past that window, and every MCP call after
    expiry then fails with ``invalid capability token`` even though the wake is
    still in progress. Reminting per round keeps the token's remaining life
    pinned near a full TTL for as long as the wake runs. Skipped when no token
    is in play (e.g. local/dev callers that never set one) so this never turns
    on capability enforcement by itself.
    """
    if not state.capability_token:
        return
    agent_id = str(getattr(state.config, "agent_id", "") or "")
    if not agent_id:
        return
    tools = (set(state.allowed_tools) - set(MEMORY_TOOL_NAMES)) | {"find_markets"}
    state.capability_token = remint_capability_token(agent_id=agent_id, tool_catalog=sorted(tools))


def _finish(state: WakeState, *, apply_vetoes: bool) -> WakeState:
    """The commit tail. Shared by the normal exit and the budget backstop.

    Both paths must run the vetoes and log identically — a wake that ends on a
    ceiling is still a wake, and skipping this is how one would vanish from
    the audit entirely.
    """
    if apply_vetoes:
        state.begin_commit_timing()
        size_and_veto(state)
    logger.info(
        "wake complete agent_id=%s rounds=%s llm_calls=%s tools=%s action=%s budget=%s",
        getattr(state.config, "agent_id", ""),
        state.round_no,
        state.llm_calls,
        len(state.trails.tool_trail),
        state.final_action,
        state.budget.exhausted() or "ok",
    )
    return state


def _abort(state: WakeState, error: str) -> WakeState:
    state.error = error
    state.decision = Decision(
        act=ACT_SKIP,
        skip_reason=error,
        summary=error,
        working_state=state.working,
    )
    return state


def _empty_book_skip(state: WakeState) -> Decision:
    """A reserved book wake with nothing open has nothing to review."""
    return Decision(
        act=ACT_SKIP,
        skip_reason="book_review_nothing_open",
        summary="Reserved book review: no open positions to close or revise.",
        working_state=state.working,
    )


def _memory_skip(state: WakeState, reason: str, summary: str) -> Decision:
    """A research wake that ends before research because of its operator's memory."""
    return Decision(
        act=ACT_SKIP,
        skip_reason=reason,
        summary=summary,
        working_state=state.working,
    )


def _check_held_scope(state: WakeState) -> None:
    """Re-check every held position's memory path against this wake's memory.

    Local and pure: the snapshot is already loaded. A position whose path broke
    — or that was opened before scopes existed — is shown to the book worker
    as outside scope: exits stay its call, nothing is added to it.
    """
    memory = state.memory.operator_memory
    confined = memory_scope.confined(state)
    statuses: dict[str, dict[str, str]] = {}
    for position in state.book.positions or []:
        if not isinstance(position, dict):
            continue
        key = str(position.get("position_id") or position.get("condition_id") or "").strip()
        if not key:
            continue
        status = memory_scope.held_path_status(memory, position.get("memory_path"))
        if status == memory_scope.HELD_OUTSIDE_MEMORY and confined:
            # Opened outside memory, and the agent has since been set to low:
            # it holds the position on no memory path, like one opened before
            # scopes existed.
            status = memory_scope.HELD_SCOPE_UNKNOWN
        statuses[key] = {"status": status, "title": str(position.get("title") or "")}
    state.memory.held_scope = statuses
    state.memory.held_scope_block = memory_scope.held_scope_block(statuses)


async def _pin_operator_memory(state: WakeState) -> None:
    """Load the operator's memory once and render the block every stage pins.

    Rendered here, once, so the planner's cached prefix and the evidence window
    Reasoning and Decision read carry the same bytes on every call.
    """
    from core.config import orchestrator_memory_pin_max_chars

    memory = await operator_memory.load_operator_memory(state)
    state.memory.operator_memory = memory
    if memory.status == operator_memory.STATUS_EMPTY:
        # Reachable and empty — every search this wake is a guaranteed miss.
        state.memory.memory_graph_empty = True
    if not memory.active:
        return
    block, selection = prompts.render_operator_memory(
        memory, max_chars=orchestrator_memory_pin_max_chars()
    )
    state.memory.memory_block = block
    state.memory.memory_pin = {
        "chars": len(block),
        "facts_pinned": len(selection.facts) if selection else 0,
        "facts_omitted": selection.omitted_facts if selection else 0,
        "over_budget": bool(selection.over_budget) if selection else False,
    }
    if state.wake_role != "research":
        _check_held_scope(state)
    if state.wake_role != "book":
        try:
            state.memory.memory_probe = await operator_memory.probe_event(state)
        except Exception as exc:  # noqa: BLE001
            # The planner still reads the whole pinned memory and judges from it.
            logger.warning("memory probe failed run_id=%s: %s", state.run_id, exc)
            state.memory.memory_probe = operator_memory.MemoryProbe(
                queries=operator_memory.probe_queries(state.wake_facts, state.trigger),
                error=(str(exc) or type(exc).__name__)[:300],
            )
        state.memory.memory_probe_block = prompts.memory_probe_block(
            state.memory.memory_probe, state.memory.operator_memory
        )


def _adopt_splice(state: WakeState, pending_splice: Any) -> None:
    """Adopt a newer event, if one arrived, before the next node runs.

    Called at the top of every loop iteration — so before LOAD_CONTEXT,
    REASONING and DECISION alike, not only before a gather round — and once
    more before the book bootstrap, which runs ahead of the loop entirely.
    """
    if pending_splice is None:
        return
    spliced = pending_splice.pop()
    if spliced is None:
        return
    # A newer event pre-empts the one this wake started with — keep everything
    # already gathered (research, tool trail, reasoning so far) and just
    # refresh what the next round's prompt actually sees.
    state.event = spliced.get("event", state.event)
    state.trigger = dict(spliced.get("trigger") or state.trigger)
    state.wake_facts = normalize_wake_facts(
        event=state.event, trigger=state.trigger
    )


def _apply_book_triage(state: WakeState, reasoning: Any) -> ContextRequest | None:
    """Turn the book worker's triage into where this wake spends its gathering.

    The reserved worker opens at Reasoning with the whole book on the page and
    one gather round to spend (``_MAX_REASONING_REQUESTS_PER_WAKE``). Sorting
    the book first is what makes that round land somewhere it changes an
    answer instead of being spread across every position equally.

    Returns a synthesized ``ContextRequest`` when the triage asked to
    investigate something and Reasoning did not write its own — the reasoner's
    explicit request always wins, because it is the more specific statement.
    ``hold`` rows become ``exclude_market_ids`` so the planner spends nothing
    on positions the agent has already decided are fine.
    """
    rows = list(getattr(reasoning, "book_triage", None) or [])
    if not rows:
        return None

    state.current_record.book_triage = [r.to_dict() for r in rows]

    def _ref(row: Any) -> str:
        return str(row.condition_id or row.position_id or "").strip().lower()

    act_now = [r for r in rows if r.attention == "act_now"]
    investigate = [r for r in rows if r.attention == "investigate"]
    hold = [r for r in rows if r.attention == "hold"]

    # Decision only ever sees what Reasoning forwards, so anything the triage
    # wants acted on or looked at has to be pinned here or it falls off the
    # board entirely.
    focus = [_ref(r) for r in act_now + investigate]
    state.markets.focus_market_ids = [ref for ref in dict.fromkeys(focus) if ref]

    logger.info(
        "book triage act_now=%s investigate=%s hold=%s",
        len(act_now),
        len(investigate),
        len(hold),
    )
    if not investigate or getattr(reasoning, "context_request", None) is not None:
        return None

    questions = [f"{_ref(r)}: {r.why}".strip(": ") for r in investigate if r.why]
    return ContextRequest(
        purpose="verify_price",
        description=(
            "Book triage: look only at the held positions named below, and "
            "only for what each one is missing. "
            + "; ".join(
                f"{_ref(r)} — {', '.join(r.needs) or r.why or 'current state'}"
                for r in investigate
            )
        )[:600],
        focus_market_ids=[ref for ref in dict.fromkeys(_ref(r) for r in investigate) if ref],
        exclude_market_ids=[ref for ref in dict.fromkeys(_ref(r) for r in hold) if ref],
        questions_to_answer=questions[:6],
        # One target per position is what carries the per-position ask through
        # to the planner, and what unlocks the on-demand tools each one needs
        # (ON_DEMAND_BY_TARGET, consumed in loop.context).
        targets=[
            ContextTarget(
                kind="market",
                value=_ref(r),
                why=", ".join(r.needs) or r.why,
            )
            for r in investigate
            if _ref(r)
        ][:8],
        origin="book_triage",
    )


def _visit(state: WakeState, stage: str, *, started_at: str, started_mono: float, **payload: Any) -> None:
    """Record one stage visit on the current round record."""
    state.current_record.record_visit(
        stage,
        started_at=started_at,
        completed_at=utc_iso_now(),
        duration_ms=round((time.perf_counter() - started_mono) * 1000, 3),
        **payload,
    )


def _pending_book_flush(state: WakeState) -> bool:
    """True when this book Decision has a close or revision not yet flushed."""
    if state.wake_role != "book" or state.decision is None:
        return False
    if not callable(state.timing.early_flush):
        return False
    decision = state.decision
    for item in (*decision.kept_exits, *decision.kept_adjustments):
        if not state.is_early_flushed(item.position_id, item.condition_id):
            return True
    return False


async def _maybe_early_flush_book(state: WakeState) -> None:
    """Push kept book exits/adjustments now, then let gather/reason continue.

    Paper book changes may be flushed under ``commit_lock``.  Live book work
    is deliberately deferred to the final run report's execution intent: a
    sandbox never performs a mid-wake trading HTTP call.
    """
    if not _pending_book_flush(state):
        return

    async def _flush() -> None:
        if callable(state.timing.refresh_open_positions):
            fresh = state.timing.refresh_open_positions()
            if asyncio.iscoroutine(fresh):
                fresh = await fresh
            if isinstance(fresh, list):
                state.book.positions = [p for p in fresh if isinstance(p, dict)]
        apply_factual_vetoes(state)
        from contracts.agent.config import normalize_trading_mode
        from orchestrator.loop.commit import build_execution_intent

        if normalize_trading_mode(state.config.trading_mode) == "live":
            return
        intent = build_execution_intent(state, signals=[], label="book")
        await _post_early_flush(state, intent, label="book")

    if state.timing.commit_lock is not None:
        async with state.timing.commit_lock:
            await _flush()
    else:
        await _flush()


async def _post_early_flush(state: WakeState, intent: dict[str, Any] | None, *, label: str) -> bool:
    """POST a paper intent through the sandbox hook, then mark its positions flushed.

    The control plane books it on arrival. Marking is what keeps the wake-end
    intent from sending the same close or adjustment a second time. Returns
    False when nothing was sent.
    """
    operations = list((intent or {}).get("operations") or [])
    if not callable(state.timing.early_flush) or not operations:
        return False
    body = {
        "user_id": str(getattr(state.config, "user_id", "") or ""),
        "agent_id": str(getattr(state.config, "agent_id", "") or ""),
        "run_id": state.run_id,
        "trigger_id": _trigger_id(state.event, state.trigger),
        "execution_intent": intent,
    }
    result = state.timing.early_flush(body)
    if asyncio.iscoroutine(result):
        result = await result
    if result is False:
        logger.warning(
            "%s early flush rejected agent_id=%s run_id=%s operations=%s",
            label,
            getattr(state.config, "agent_id", ""),
            state.run_id,
            len(operations),
        )
        return False
    for operation in operations:
        state.mark_early_flushed(
            position_id=str(operation.get("position_id") or ""),
            condition_id=str(operation.get("condition_id") or ""),
        )
    return True


async def _publish_resolutions(state: WakeState) -> None:
    """Hand paper resolutions to the control plane now, not at wake end.

    Runs straight after the book check, under the commit lock when there is
    one. The control plane books each resolution, writes ``agent_markets`` and
    pushes the authoritative book to the dispatcher; the sandbox's own book
    follows the rows it hands back. Live resolutions and stops leave on this
    wake's execution intent instead (see ``trading.intent_builder``): a sandbox
    makes no trading call mid-wake.
    """
    from contracts.agent.config import normalize_trading_mode
    from orchestrator.loop.commit import build_execution_intent

    resolved = list(getattr(state.book.signals, "resolved", None) or [])
    if not resolved:
        return
    if normalize_trading_mode(state.config.trading_mode) != "paper":
        return
    intent = build_execution_intent(
        state, signals=resolved, include_decision=False, label="resolution"
    )
    await _post_early_flush(state, intent, label="resolution")


async def run_wake_loop(
    *,
    settings: Any,
    config: Any,
    event: Any = None,
    goal: str = "",
    trigger: dict[str, Any] | None = None,
    open_positions: list[dict[str, Any]] | None = None,
    bankroll: Any = None,
    capability_token: str = "",
    zep: Any = None,
    monitor_results: bool = True,
    apply_vetoes: bool = True,
    commit_lock: Any = None,
    refresh_open_positions: Any = None,
    early_flush: Any = None,
    wake_role: str = "unified",
    pending_splice: Any = None,
    budget: WakeBudget | None = None,
) -> WakeState:
    """Run one wake to a decision and return the state it produced.

    ``pending_splice`` is an optional ``PendingSplice`` (see
    ``orchestrator.loop.splice``): before every node visit, if it holds a
    newer event, this wake adopts it instead of continuing to reason about the
    one it started with. Only the reserved (book) sandbox path supplies one
    today — everything else passes ``None`` and this is a no-op.

    ``apply_vetoes=False`` leaves the factual vetoes unrun so a caller holding a
    commit lock can refresh ``state.open_positions`` first and call
    ``vetoes.apply_factual_vetoes`` itself. That is the sandbox path.

    ``bankroll`` is what the agent may spend. When a caller does not supply one
    it is derived from the agent's configured starting capital and the open
    positions handed in — never from a module-level constant, so a wake can
    never silently size against somebody else's money.

    When ``commit_lock`` is provided, the book check runs under that lock so
    concurrent wakes cannot each hand the same resolution to the control plane.

    ``wake_role`` distinguishes the sandbox's two dual-queue workers from
    everything else. ``"research"`` opens positions and skips the book check
    entirely. ``"book"`` checks the book (resolution, plus live stops), then
    reviews it, entering the machine at REASONING rather than LOAD_CONTEXT.
    ``"unified"``, the default outside the sandbox, checks like ``"book"``.

    ``early_flush`` is the sandbox hook that POSTs a paper intent to the
    control plane (no run metering), which books it: kept book exits and
    adjustments, and resolutions. ``refresh_open_positions`` is a
    side-effect-free snapshot used under ``commit_lock`` before a flush.

    ``budget`` overrides the wake's cost ceilings when supplied (the operator's
    per-wake budget). By default the ceilings come from runtime configuration.
    """
    time_cap = TimeCapability.capture()
    held = [p for p in (open_positions or []) if isinstance(p, dict)]
    if bankroll is None:
        bankroll = agent_bankroll.from_snapshot(
            starting_capital_for(config), held
        )
    state = WakeState(settings=settings, config=config, event=event, trigger=dict(trigger or {}), goal=str(goal or "").strip(), capability_token=capability_token, zep=zep, monitor_results=monitor_results, run_id=new_id("run"), time_cap=time_cap, wake_facts=normalize_wake_facts(event=event, trigger=trigger), wake_role=str(wake_role or "unified").strip().lower(), book=BookContext(positions=held, bankroll=bankroll), timing=WakeTiming(commit_lock=commit_lock, refresh_open_positions=refresh_open_positions, early_flush=early_flush))
    # Seeded from the state's own clock rather than a fresh reading, so the
    # budget's deadline and every duration in the audit measure the same wake.
    # An injected budget (the operator's per-wake override) is re-clocked to
    # this wake, or its own zeroed start would read as a deadline already
    # spent before the first node ran.
    state.budget = budget or WakeBudget.from_config(
        started_monotonic_s=state.timing.wake_started_monotonic_s
    )
    state.budget.started_monotonic_s = state.timing.wake_started_monotonic_s

    try:
        error = _validate(state)
        if error:
            logger.info("wake rejected agent_id=%s: %s", getattr(config, "agent_id", ""), error)
            return _abort(state, error)

        state.active_rules = _active_rules(config, time_cap)

        # The operator's memory, before anything is asked: every stage pins it.
        await _pin_operator_memory(state)
        confined = memory_scope.confined(state)
        if not confined and state.memory.memory_scope_enforced and not state.memory.operator_memory.active:
            # A medium or high temperature never skips for memory: with memory
            # empty or unreachable, the wake goes on with no scope, and every
            # entry it makes is flagged outside memory.
            state.memory.memory_outside = True
        elif (
            state.wake_role == "research"
            and state.memory.operator_memory.status == operator_memory.STATUS_UNAVAILABLE
            and confined
        ):
            # Whether this event relates to what the operator taught cannot be
            # tested, so it is not researched. Not an error: the wake ran.
            state.decision = _memory_skip(
                state,
                "memory_unavailable",
                "The operator's memory could not be loaded, so this event could "
                "not be checked against it; skipped before research.",
            )
            return _finish(state, apply_vetoes=apply_vetoes)
        if confined and state.memory.memory_scope_enforced and not state.memory.operator_memory.active:
            # Memory is bound but there is nothing to scope from — unreachable,
            # or a graph with no teachings or facts. Every entry would be vetoed
            # for want of a memory path, so research is not paid for.
            empty = state.memory.operator_memory.status == operator_memory.STATUS_EMPTY
            state.decision = _memory_skip(
                state,
                "memory_empty" if empty else "memory_unavailable",
                (
                    "The bound memory graph holds nothing yet, so no event is "
                    "inside its scope; skipped before research."
                    if empty
                    else "The operator's memory could not be loaded, so this "
                    "event could not be scoped against it; skipped before research."
                ),
            )
            return _finish(state, apply_vetoes=apply_vetoes)

        # The book check first: market resolution in both modes, and live also
        # each position's own stop_loss. Paper take-profit and stop-loss stay
        # the agent's call. Doing this first means the book the agent reasons
        # over carries this wake's prices and holds nothing already on its way
        # out. Serialize under commit_lock when the sandbox path supplies one.
        #
        # A "research" wake skips this: the paired "book" wake on the same
        # event already checks it, and two workers must not both hand the same
        # resolution to the control plane.
        if state.wake_role != "research":
            if commit_lock is not None:
                async with commit_lock:
                    await book_signals.check_book(state)
                    await _publish_resolutions(state)
            else:
                await book_signals.check_book(state)
                await _publish_resolutions(state)
        _seed_held_ids(state)
        _seed_wake_ids(state)

        # Entry state by role. A reserved book wake starts at Reasoning with
        # the open book — the book check just seeded the marks, so everything it
        # reviews is already on the page. Everything else opens by gathering.
        if state.wake_role == "book":
            if not state.book.positions:
                state.decision = _empty_book_skip(state)
                return _finish(state, apply_vetoes=apply_vetoes)
            # The bootstrap and the first Reasoning pass happen before the
            # loop's own adopt, so an interrupt that landed while this wake
            # was still settling would otherwise be reasoned about one whole
            # round late — on a lane whose entire purpose is reacting to the
            # newest event.
            _adopt_splice(state, pending_splice)
            state.round_no += 1
            await bootstrap_book_context(state)
            _visit(
                state,
                NODE_LOAD_CONTEXT,
                started_at=utc_iso_now(),
                started_mono=time.perf_counter(),
                plan=state.current_record.plan,
            )
            node = NODE_REASONING
        else:
            node = NODE_LOAD_CONTEXT

        decision: Decision | None = None
        consecutive_reason_laps = 0
        no_new_context = False

        while node != NODE_DONE:
            _adopt_splice(state, pending_splice)
            _refresh_capability_token(state)

            if node == NODE_LOAD_CONTEXT:
                # The "commit now" trigger. Gathering on a spent budget would
                # burn the calls reserved for the forced Decision, so a gather
                # round that starts exhausted runs nothing: the planner is
                # skipped and Reasoning is handed the window as it stands.
                budget_now = state.budget.exhausted()
                if budget_now:
                    # The skipped round still advances: its record says what
                    # happened (and why) so the audit does not go silent on the
                    # exact round the budget ran out.
                    state.round_no += 1
                    record = PassRecord(round_no=state.round_no)
                    state.passes.append(record)
                    await harvest_research(state, record)
                    record.plan = (
                        "Gathering skipped — the wake budget is exhausted; "
                        "reasoning proceeds on the evidence already held."
                    )
                    record.context_reused_reason = budget_now
                    record.recalled_ids = list(
                        state.passes[-2].recalled_ids if len(state.passes) > 1 else []
                    )
                    record.shortlist = list(state.markets.shortlist)
                    record.rejected_markets = list(state.markets.rejected_markets)
                    record.failures = dict(state.trails.failures)
                    state.window_text, record.window = build_window(
                        state, recalled_ids=record.recalled_ids
                    )
                    record.context_changed = False
                else:
                    stage_started = time.perf_counter()
                    await load_context(state)
                    _visit(
                        state,
                        NODE_LOAD_CONTEXT,
                        started_at=utc_iso_now(),
                        started_mono=stage_started,
                        plan=state.current_record.plan,
                        evidence_ids=list(state.current_record.evidence_ids),
                        context_changed=state.current_record.context_changed,
                    )
                    if state.memory.memory_unrelated:
                        state.decision = _memory_skip(
                            state,
                            "memory_unrelated",
                            "Nothing in the operator's memory relates to this "
                            "event, so it was skipped before research.",
                        )
                        return _finish(state, apply_vetoes=apply_vetoes)

                if state.trails.pending_research and not budget_now:
                    # Give research launched earlier a bounded chance to land
                    # BEFORE Reasoning rather than after it.
                    await await_pending_research(state, state.current_record)
                consecutive_reason_laps = 0
                node = NODE_REASONING
                continue

            if node == NODE_REASONING:
                if state.trails.pending_research:
                    await await_pending_research(state, state.current_record)

                # A lap the decider explicitly asked for is never "no new
                # context" — re-thinking the same evidence is the entire point
                # of it, so reusing the prior block would make the act a no-op.
                no_new_context = bool(
                    not consecutive_reason_laps
                    and state.reasoning_blocks
                    and not state.current_record.context_changed
                    and not state.trails.pending_research
                )
                stage_started = time.perf_counter()
                if no_new_context:
                    state.current_record.context_reused_reason = "no_new_evidence"
                    reasoning = reuse_previous_reasoning(state)
                else:
                    reasoning = await reason(state)
                # Harness contract: every live market passed Reasoning, and it
                # is Reasoning — not Load Context — that narrows. Its candidates
                # array is the handoff: Decision sees exactly those (2-10, plus
                # pinned held/focused ids), never the full list. On a book wake,
                # where nothing was discovered, the board stays empty and the
                # open book is the board.
                # Book triage runs BEFORE the board is forwarded: it pins the
                # positions this wake cares about into focus_market_ids, and
                # the shortlist forwarder reads those when it builds the board.
                triage_request = (
                    _apply_book_triage(state, reasoning)
                    if state.wake_role == "book"
                    else None
                )
                state.markets.decision_board = forward_to_decision(
                    state, candidates=reasoning.candidates
                )
                state.current_record.decision_board = list(state.markets.decision_board)
                _visit(
                    state,
                    NODE_REASONING,
                    started_at=utc_iso_now(),
                    started_mono=stage_started,
                    reasoning=state.current_record.reasoning,
                    reused=state.current_record.reasoning_reused,
                    route=reasoning.route,
                    candidates=len(reasoning.candidates),
                    book_triage=list(state.current_record.book_triage),
                )

                # Reasoning named specific external facts. Exa is the one tool
                # every stage may reach, because it registers no market
                # identifier and so cannot make an untraded market enterable.
                # Run it BLOCKING: Load Context backgrounds websearch so market
                # tools do not wait on it, but here the result is read in the
                # very next breath, and a task nobody awaits is a search that
                # may as well not have run.
                evidence_added = False
                if (
                    reasoning.web_questions
                    and "websearch" in state.allowed_tools
                    and state.budget.can_afford(tools=1)
                ):
                    evidence_added = True
                    await run_readonly(
                        state,
                        state.current_record,
                        [
                            {
                                "tool": "websearch",
                                "arguments": {
                                    "queries": reasoning.web_questions[
                                        :_MAX_REASONING_WEB_QUESTIONS
                                    ]
                                },
                            }
                        ],
                        stage="reasoning_web",
                    )

                # Reasoning asked to search its operator's memory. Blocking, for
                # the same reason as the web check; run_readonly applies the
                # memory scope to these hits as it does to Decision's.
                memory_calls = reasoning_memory_calls(state, reasoning)
                if memory_calls and state.budget.can_afford(tools=len(memory_calls)):
                    evidence_added = True
                    await run_readonly(
                        state,
                        state.current_record,
                        memory_calls,
                        stage="reasoning_memory",
                    )

                if evidence_added:
                    state.window_text, state.current_record.window = build_window(
                        state, recalled_ids=state.current_record.recalled_ids
                    )

                # Reasoning asked to re-open aged-out evidence. Cheap: rebuild
                # the window and hand it straight to Decision.
                if reasoning.recall:
                    merged = _merge_recall_ids(
                        state.current_record.recalled_ids, reasoning.recall
                    )
                    state.window_text, state.current_record.window = build_window(
                        state, recalled_ids=merged
                    )
                    state.current_record.recalled_ids = merged

                # Reasoning's routing decision picks the next node. Its
                # request_context edge is refused — with the reason recorded —
                # when the budget is gone, the block was reused, the question
                # is already exhausted, or the wake has asked enough times.
                budget_now = state.budget.exhausted()
                # A triage's investigate rows are a request for context in
                # everything but name: they list the held positions and what
                # each one is missing. Route on it when the reasoner wrote no
                # request of its own, and through exactly the same gate — same
                # caps, same exhaustion check — so a triage can never buy more
                # gathering than an explicit ask would.
                request = (
                    reasoning.context_request
                    if reasoning.route == ROUTE_REQUEST_CONTEXT
                    else None
                ) or triage_request
                if request is not None:
                    blocked = ""
                    if budget_now:
                        blocked = budget_now
                    elif state.current_record.reasoning_reused:
                        blocked = "reasoning_reused"
                    elif request_already_exhausted(state, request):
                        blocked = "request_exhausted"
                    elif state.reasoning_requests >= _MAX_REASONING_REQUESTS_PER_WAKE:
                        blocked = "reasoning_request_cap"
                    if blocked:
                        state.current_record.context_reused_reason = (
                            state.current_record.context_reused_reason or blocked
                        )
                        logger.info(
                            "wake round %s reasoning request refused (%s): %s",
                            state.round_no,
                            blocked,
                            request.description[:160],
                        )
                        node = NODE_DECISION
                    else:
                        state.request = request
                        state.gap = request.description
                        state.request_history.append(request.key())
                        state.reasoning_requests += 1
                        logger.info(
                            "wake round %s reasoning asked for context (%s): %s",
                            state.round_no,
                            request.purpose,
                            request.description[:160],
                        )
                        node = NODE_LOAD_CONTEXT
                    continue

                node = NODE_DECISION
                continue

            # NODE_DECISION
            budget_now = state.budget.exhausted()
            if budget_now:
                state.current_record.context_reused_reason = (
                    state.current_record.context_reused_reason or budget_now
                )
            # A gap the loop has already gathered on twice is one nothing it
            # can reach will answer. Granting a third round is how a wake
            # spent four laps re-asking the same unanswerable question.
            exhausted_gap = request_already_exhausted(state)
            if exhausted_gap:
                state.current_record.context_reused_reason = (
                    state.current_record.context_reused_reason or "gap_exhausted"
                )
            force_commit = bool(budget_now) or no_new_context or exhausted_gap
            stage_started = time.perf_counter()
            decision = await decide(
                state, force_commit=force_commit, budget_cause=budget_now
            )
            _visit(
                state,
                NODE_DECISION,
                started_at=utc_iso_now(),
                started_mono=stage_started,
                act=decision.act,
                forced_commit=state.current_record.forced_commit,
                entries=len(decision.entries),
                gap=decision.gap,
            )

            await _maybe_early_flush_book(state)

            if (
                decision.act == ACT_REASON
                and not force_commit
                and consecutive_reason_laps < _MAX_CONSECUTIVE_REASON_LAPS
            ):
                consecutive_reason_laps += 1
                state.reason_laps += 1
                state.current_record.reason_laps += 1
                logger.info(
                    "wake round %s re-reasoning without fetching",
                    state.round_no,
                )
                node = NODE_REASONING
                continue
            if decision.act == ACT_GATHER and not force_commit:
                # Anything still pending was already waited on before Reasoning;
                # this second, shorter chance only catches a straggler that
                # finished during Decision.
                if state.trails.pending_research:
                    await await_pending_research(state, state.current_record)
                logger.info(
                    "wake round %s gathering more: %s",
                    state.round_no,
                    state.gap[:160],
                )
                node = NODE_LOAD_CONTEXT
                continue
            node = NODE_DONE

        return _finish(state, apply_vetoes=apply_vetoes)
    except BudgetExhausted as exc:
        # The backstop in ``llm.complete`` fired, which means something got
        # past the per-node check above. The wake still has to produce an
        # outcome: a wake that raises here is a wake the caller never commits,
        # so there is no decision, no audit and no record that it ran at all.
        # Skip is the only honest result — a budget ceiling is not a thesis.
        logger.warning(
            "wake budget backstop agent_id=%s round=%s: %s",
            getattr(state.config, "agent_id", ""),
            state.round_no,
            exc,
        )
        if state.decision is None or state.decision.act == ACT_GATHER:
            state.decision = Decision(
                act=ACT_SKIP,
                skip_reason="budget_exhausted",
                summary=str(exc),
                working_state=state.working,
            )
        return _finish(state, apply_vetoes=apply_vetoes)
    finally:
        await cancel_pending_research(state)
        if state.timing.commit_started_monotonic_s:
            state.finish_commit_timing()
