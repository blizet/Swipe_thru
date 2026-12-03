"""Tool execution for the wake loop.

Everything between "the planner named a call" and "the result is in the
evidence store": argument repair, grounding, wake-wide dedupe, dispatch,
background research, and ingest.

Split out of ``context.py`` because Load Context is no longer the only caller.
``context.py`` re-exports every public name here, so importers of the old
locations are unaffected.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

from orchestrator.loop import prompts, toolplan
from orchestrator.loop.state import (
    EvidenceItem,
    ToolObservation,
    _market_key as _market_key,
    _market_rows as _market_rows,
    PassRecord,
    PendingResearch,
    WakeState,
    capped_result_text,
)
from unified_mcp.client import call_agent_tool
from orchestrator.mcp.memory_tools import MEMORY_TOOL_NAMES, call_memory_tool
from orchestrator.mcp.tool_observations import format_observation, result_status

logger = logging.getLogger(__name__)

# Parallel fan-out per wave (discovery, then follow-ups, within one step). The
# follow-up wave is the one that matters here: pricing fifteen candidates has to
# fit in a single wave, or the planner's second step silently loses the tail.
MAX_CALLS_PER_WAVE = 16
# Skips decided BEFORE dispatch. These cost nothing upstream, so they must not
# consume the round budget — a planner that emitted six duplicates would otherwise
# spend six of its 26 slots on calls that never left the process.
_NON_DISPATCHED_SKIPS = frozenset(
    {"ungrounded_id", "duplicate_call", "unavailable", "invalid_input", "out_of_memory_scope"}
)
# Background websearch is counted when launched, not when it later yields
# evidence. Two caps: how many new searches this round may start, and how many
# may be in flight for the whole wake.
# Defined in ``prompts.py`` so the doctrine can quote the enforced number, and
# re-exported here because this is where they are enforced.
MAX_RESEARCH_LAUNCHES_PER_ROUND = prompts.MAX_RESEARCH_LAUNCHES_PER_ROUND
MAX_RESEARCH_IN_FLIGHT = prompts.MAX_RESEARCH_IN_FLIGHT
# Give pending research one bounded chance to finish before the loop starts
# another costly pass. This is deliberately far below the MCP research deadline.
DEFAULT_PENDING_RESEARCH_WAIT_S = 8.0
MAX_PENDING_RESEARCH_WAIT_S = 15.0


def _utc_iso_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )








def _collect_markets(
    state: WakeState, result: dict[str, Any], *, register: bool = True, scope_node: str = ""
) -> None:
    """Compatibility entry point; MarketRegistry owns row registration."""
    state.markets._merge_rows(
        result, register=register, scope_node=scope_node,
        scope=state.memory.memory_scope, id_registry=state.trails.id_registry,
    )


def _drop_researched_questions(
    state: WakeState, tool: str, args: dict[str, Any]
) -> bool:
    """Trim a batch to its unresearched questions; True if none are left.

    Dedupe has to happen per question, not per call: a later batch usually
    overlaps an earlier one only partly, and both re-billing the whole batch and
    skipping it wholesale would be wrong.
    """
    if tool not in toolplan.BATCH_QUERY_TOOLS:
        return False
    batch = toolplan.clean_query_list(args.get("queries"))
    if not batch:
        return False
    fresh = [
        term
        for term in batch
        if toolplan.normalize_query(term) not in state.trails.seen_query_keys
    ]
    if not fresh:
        return True
    args["queries"] = fresh
    return False


def _register_questions(state: WakeState, args: dict[str, Any]) -> None:
    """Record the questions actually sent, so a later batch can skip them."""
    for term in toolplan.clean_query_list(args.get("queries")):
        state.trails.seen_query_keys.add(toolplan.normalize_query(term))


def _anchor_external(state: WakeState, tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Hold open-world research to the memory scope: ``(args, refusal or "")``.

    Web, news and social search take text the model writes, which is how outside
    knowledge re-enters a wake that discovery already confined to memory. Each
    question must use a word of an in-scope entity. Only enforced wakes are held
    to it (a book wake manages what is held). Per ``external_anchor``: ``off``
    skips the rule, ``shadow`` records what it would drop, ``on`` drops the
    unanchored questions and refuses a call with none left.
    """
    from orchestrator.loop import checks, memory_scope

    if tool not in memory_scope.EXTERNAL_RESEARCH_TOOLS or not state.memory.memory_scope_enforced:
        return args, ""
    mode = checks.mode_for(state, checks.EXTERNAL_ANCHOR)
    if mode == "off":
        return args, ""
    scope = state.memory.memory_scope
    kept_args, dropped, kept = memory_scope.anchor_external(scope, args)
    if not dropped:
        return args, ""
    detail = "; ".join(q[:60] for q in dropped[:3])
    if mode == "shadow":
        checks.record_shadow(state, checks.EXTERNAL_ANCHOR, tool, "external_not_anchored", detail)
        return args, ""
    state.audit.external_dropped.append({"tool": tool, "dropped": dropped[:5], "kept": kept})
    if kept:
        return kept_args, ""
    names = ", ".join(n.name for n in scope.ordered()[:6]) if scope is not None and scope.active else "none open"
    return args, f"research must name an entity in your memory scope ({names}); not run: {detail}"


def _prepare(
    state: WakeState, call: dict[str, Any], *, force: bool = False
) -> tuple[str, dict[str, Any], str, dict[str, Any] | None]:
    """Repair, ground and dedupe one planned call before anything is dispatched.

    Returns ``(tool, args, key, skip_envelope_or_None)``. A non-None envelope
    means the call must NOT go out, and says why.

    One function, two callers — the blocking wave and the background research
    launcher. They used to be two copies of this sequence and had already
    drifted: the background copy silently dropped the id-repair log, so a
    truncated condition_id repaired on a websearch left no trace.

    ``force`` is for a deliberate re-fetch. ``seen_calls`` is wake-wide and
    ``call_key`` is deterministic, so asking for the same snapshot twice in one
    wake is normally ``duplicate_call`` — correct for a planner that forgot what
    it already has, wrong for a verification round whose whole purpose is that
    the price may have moved. It also bypasses the sticky per-tool failure,
    which is otherwise wake-permanent: one transient timeout would disable a
    tool for every later targeted request.
    """
    tool = str(call.get("tool") or "")
    args = toolplan.prepare_arguments(
        tool,
        call.get("arguments"),
        wake_text=str(state.wake_facts.get("headline") or ""),
        goal=state.goal,
    )

    # Complete abbreviated identifiers before anything keys off them, so a
    # repaired call also dedupes against the full-id version of itself.
    args, id_repairs = toolplan.resolve_id_prefixes(tool, args, state.trails.id_registry)
    if id_repairs:
        logger.info(
            "loop repaired truncated id agent_id=%s tool=%s %s",
            getattr(state.config, "agent_id", ""),
            tool,
            "; ".join(id_repairs),
        )

    # A call the tool would refuse is refused here, with the reason the agent
    # needs, instead of costing a round trip: unknown or misspelled parameters,
    # bad enums, a missing required one. Valid numbers come back coerced.
    from contracts.tool_params import validate_arguments

    args, invalid = validate_arguments(tool, args, check_ids=False)
    if invalid:
        return tool, args, toolplan.call_key(tool, args), {
            "success": False,
            "data": None,
            "error": invalid,
            "_skip_reason": "invalid_input",
        }

    args, out_of_scope = _anchor_external(state, tool, args)
    if out_of_scope:
        return tool, args, toolplan.call_key(tool, args), {
            "success": False,
            "data": None,
            "error": out_of_scope,
            "_skip_reason": "out_of_memory_scope",
        }

    exhausted = _drop_researched_questions(state, tool, args)
    key = toolplan.call_key(tool, args)

    # Grounding is never waived, force or not: a market no tool returned this
    # wake must not become reachable just because a later stage asked for it.
    ungrounded = toolplan.ungrounded_reason(tool, args, state.trails.id_registry)
    if ungrounded:
        return tool, args, key, {
            "success": False,
            "data": None,
            "error": ungrounded,
            "_skip_reason": "ungrounded_id",
        }
    if not force and (exhausted or key in state.trails.seen_calls):
        return tool, args, key, {
            "success": False,
            "data": None,
            "error": "already fetched this wake — see the evidence index",
            "_skip_reason": "duplicate_call",
        }
    if not force and tool in state.trails.failures:
        # Already failed once this wake (e.g. auth/timeout) — the planner is
        # told via the prompt, but nothing stopped it retrying and burning
        # another timeout on a call that's already known bad this wake.
        return tool, args, key, {
            "success": False,
            "data": None,
            "error": state.trails.failures[tool],
            "_skip_reason": "unavailable",
        }
    return tool, args, key, None


def _prepared_call(
    state: WakeState, call: dict[str, Any]
) -> tuple[str, dict[str, Any], str, dict[str, Any] | None]:
    """Back-compat alias for ``_prepare``. Kept for existing importers."""
    return _prepare(state, call)


async def _run_one(
    state: WakeState, call: dict[str, Any], *, force: bool = False
) -> dict[str, Any]:
    """Run a single call, or record why it was not run."""
    tool = str(call.get("tool") or "")
    started = _utc_iso_now()
    t0 = time.perf_counter()
    tool, args, key, skip = _prepare(state, call, force=force)
    skip_reason = ""
    if skip is not None:
        skip_reason = str(skip.get("_skip_reason") or "")
        result: dict[str, Any] = {
            "success": False,
            "data": None,
            "error": skip.get("error"),
        }
        # A duplicate is already in ``seen_calls`` by definition; the other two
        # are recorded so the same rejected call is not re-planned all wake.
        if skip_reason != "duplicate_call":
            state.trails.seen_calls.add(key)
    else:
        state.trails.seen_calls.add(key)
        _register_questions(state, args)
        if call.get("outside_scope"):
            state.memory.memory_outside_calls += 1
        try:
            result = await _invoke_mcp(state, tool, args)
        except Exception as exc:  # noqa: BLE001 — one bad tool must not kill the wave
            result = {"success": False, "data": None, "error": str(exc)}

    result["_tool"] = tool
    result["_arguments"] = args
    result["_skip_reason"] = skip_reason
    result["_latency_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    result["_created_at"] = started
    result["_scope_node"] = str(call.get("scope_node") or "")
    return result


async def _invoke_mcp(state: WakeState, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run one allowlisted tool. Isolated so ``websearch`` can be tasked."""
    if tool in MEMORY_TOOL_NAMES:
        result = dict(
            await call_memory_tool(
                tool,
                args,
                zep=state.zep,
                config=state.config,
                bindings=state.memory.bindings,
                agent_id=getattr(state.config, "agent_id", ""),
                # The pinned snapshot, when the wake has one: results then cite
                # the same m-/f- ids the prompt does and follow connected facts.
                memory=state.memory.operator_memory,
            )
        )
        # Both memory tools are query searches (``load_memory_graph`` is an
        # alias that also needs a query), so ``node_count``/``edge_count`` are
        # hits for that query, never the graph's size. Zero hits used to mark
        # the whole graph empty and suppress every later, unrelated search; a
        # miss now stays a miss for its own query, recorded as evidence.
        return result
    return dict(
        await call_agent_tool(
            tool,
            args,
            allowed=state.allowed_tools - set(MEMORY_TOOL_NAMES),
            settings=state.settings,
            agent_id=getattr(state.config, "agent_id", ""),
            capability_token=state.capability_token,
        )
    )


def _budget_exhausted(state: WakeState) -> bool:
    """Whether the wake budget is spent — the machine's commit-now trigger."""
    return bool(state.budget.exhausted())


def _research_trail_status(
    *, success: bool, error: str, skip_reason: str, code: str = ""
) -> str:
    if skip_reason == "research_completed_too_late":
        return "completed_too_late"
    if skip_reason == "research_cancelled":
        return "cancelled"
    if skip_reason == "research_pending":
        return "pending"
    if not success and (
        code == "timeout" or "timeout" in error.lower() or "deadline" in error.lower()
    ):
        return "timeout"
    return "completed" if success else "failed"


# A trail row records how complete the call's answer was, not merely whether it
# ran: a timeout is never "completed", even when rows landed before it.
_TRAIL_STATUS = {
    "complete": "completed",
    "empty": "completed",
    "partial": "partial",
    "timeout": "timeout",
}


def _new_research_trail_row(
    state: WakeState, *, args: dict[str, Any], created_at: str
) -> dict[str, Any]:
    return {
        "round": state.round_no,
        "pass": state.round_no,
        "launched_pass": state.round_no,
        "tool": "websearch",
        "arguments": args,
        "success": False,
        "error": None,
        "skip_reason": "research_pending",
        "status": "pending",
        "latency_ms": None,
        "created_at": created_at,
        "evidence_id": "",
        "evidence_class": "",
        "condition_ids": [],
        "fingerprint": "",
        "result_full": "",
        "result_preview": "",
    }


def _research_elapsed_ms(item: PendingResearch) -> float:
    """Monotonic elapsed time for a background research task."""
    started = float(getattr(item, "started_monotonic_s", 0.0) or 0.0)
    if not started:
        return 0.0
    return round(max(0.0, (time.perf_counter() - started) * 1000), 2)


def pending_research_wait_s() -> float:
    """Bounded post-decision wait for research already running in this wake."""
    try:
        value = float(
            os.getenv("ORCHESTRATOR_PENDING_RESEARCH_WAIT_S")
            or DEFAULT_PENDING_RESEARCH_WAIT_S
        )
    except ValueError:
        value = DEFAULT_PENDING_RESEARCH_WAIT_S
    return max(0.0, min(MAX_PENDING_RESEARCH_WAIT_S, value))


def _finalize_research_trail(
    state: WakeState,
    item: PendingResearch,
    *,
    status: str,
    skip_reason: str,
    success: bool = False,
    error: str = "",
    preview: str = "",
) -> None:
    idx = item.trail_index
    if 0 <= idx < len(state.trails.tool_trail):
        row = state.trails.tool_trail[idx]
    else:
        row = _new_research_trail_row(
            state, args=item.arguments, created_at=item.started_at
        )
        state.trails.tool_trail.append(row)
    row["status"] = status
    row["skip_reason"] = skip_reason
    row["success"] = success
    row["error"] = error or None
    row["pass"] = state.round_no
    row["round"] = state.round_no
    row.setdefault("launched_pass", item.round_no)
    row["latency_ms"] = _research_elapsed_ms(item)
    if preview:
        row["result_preview"] = preview[:2000]


def _research_launches_this_round(state: WakeState) -> int:
    return sum(
        1
        for row in state.trails.tool_trail
        if row.get("tool") == "websearch"
        and int(row.get("launched_pass") or 0) == state.round_no
    )


async def _launch_research(
    state: WakeState, record: PassRecord, calls: list[dict[str, Any]]
) -> int:
    """Start planner-approved ``websearch`` calls without blocking the wave.

    Returns how many tasks were actually launched. Over-budget calls are
    recorded as skipped and may be retried on a later pass.
    """
    launched = 0
    for call in calls:
        tool, args, key, skip = _prepare(state, call)
        if skip is not None:
            skip_reason = str(skip.get("_skip_reason") or "")
            if skip_reason != "duplicate_call":
                state.trails.seen_calls.add(key)
            record.skipped_calls.append(
                {"tool": tool, "arguments": args, "reason": skip_reason}
            )
            continue
        if _budget_exhausted(state):
            record.skipped_calls.append(
                {
                    "tool": tool,
                    "arguments": args,
                    "reason": "research_not_launched_budget_exhausted",
                }
            )
            continue
        if _research_launches_this_round(state) >= MAX_RESEARCH_LAUNCHES_PER_ROUND:
            record.skipped_calls.append(
                {
                    "tool": tool,
                    "arguments": args,
                    "reason": f"over_research_round_limit_{MAX_RESEARCH_LAUNCHES_PER_ROUND}",
                }
            )
            continue
        if len(state.trails.pending_research) >= MAX_RESEARCH_IN_FLIGHT:
            record.skipped_calls.append(
                {
                    "tool": tool,
                    "arguments": args,
                    "reason": f"over_research_inflight_limit_{MAX_RESEARCH_IN_FLIGHT}",
                }
            )
            continue
        state.trails.seen_calls.add(key)
        _register_questions(state, args)
        state.budget.spent_tool_calls += 1
        started = _utc_iso_now()
        started_monotonic_s = time.perf_counter()
        trail_index = len(state.trails.tool_trail)
        state.trails.tool_trail.append(
            _new_research_trail_row(state, args=args, created_at=started)
        )
        task = asyncio.create_task(_invoke_mcp(state, tool, args))
        batch = toolplan.clean_query_list(args.get("queries"))
        query = (
            "; ".join(batch)
            if batch
            else str(
                args.get("query") or args.get("q") or args.get("keywords") or ""
            ).strip()
        )
        state.trails.pending_research.append(
            PendingResearch(
                call_key=key,
                arguments=args,
                round_no=state.round_no,
                task=task,
                started_at=started,
                started_monotonic_s=started_monotonic_s,
                query=query,
                trail_index=trail_index,
            )
        )
        launched += 1
    return launched


def _research_result(item: PendingResearch) -> dict[str, Any]:
    task = item.task
    try:
        payload = task.result()
        if isinstance(payload, BaseException):
            result: dict[str, Any] = {
                "success": False,
                "data": None,
                "error": str(payload),
            }
        elif isinstance(payload, dict):
            result = dict(payload)
        else:
            result = {"success": False, "data": None, "error": "invalid research result"}
    except Exception as exc:  # noqa: BLE001
        result = {"success": False, "data": None, "error": str(exc)}
    result["_tool"] = "websearch"
    result["_arguments"] = item.arguments
    result["_skip_reason"] = ""
    result["_created_at"] = item.started_at
    result["_trail_index"] = item.trail_index
    result["_launched_pass"] = item.round_no
    result["_latency_ms"] = _research_elapsed_ms(item)
    return result


async def harvest_research(state: WakeState, record: PassRecord) -> None:
    """Ingest only completed research tasks. Never waits."""
    still: list[PendingResearch] = []
    finished: list[dict[str, Any]] = []
    for item in state.trails.pending_research:
        task = item.task
        if task is None or not getattr(task, "done", lambda: False)():
            still.append(item)
            continue
        finished.append(_research_result(item))
    state.trails.pending_research = still
    if finished:
        _ingest(state, record, finished)


async def await_pending_research(state: WakeState, record: PassRecord) -> int:
    """Wait briefly for background research before starting another pass.

    The task stays asynchronous during tool waves. This small, explicit wait is
    only used after Decision has asked to gather again, so a result that is
    nearly ready is not discarded by a rapid, duplicate loop lap.
    """
    tasks = [
        item.task
        for item in state.trails.pending_research
        if item.task is not None and not getattr(item.task, "done", lambda: True)()
    ]
    if not tasks:
        await harvest_research(state, record)
        return 0

    record.research_wait_started_at = _utc_iso_now()
    started = time.perf_counter()
    done, _ = await asyncio.wait(tasks, timeout=pending_research_wait_s())
    record.research_wait_ms = round((time.perf_counter() - started) * 1000, 3)
    record.research_wait_completed_at = _utc_iso_now()
    await harvest_research(state, record)
    record.research_completed_during_wait = len(done)
    return len(done)


async def cancel_pending_research(state: WakeState) -> None:
    """Cancel leftover research so a wake never leaks tasks.

    A task that already finished after Decision is ``completed_too_late`` —
    the package is not ingested. A still-running task is cancelled.
    """
    leftover = list(state.trails.pending_research)
    state.trails.pending_research = []
    for item in leftover:
        task = item.task
        payload: dict[str, Any] | None = None
        completed = False
        if task is not None and not getattr(task, "done", lambda: True)():
            task.cancel()
        if task is not None:
            try:
                raw = await task
            except asyncio.CancelledError:
                payload = None
                completed = False
            except Exception as exc:  # noqa: BLE001
                payload = {"success": False, "data": None, "error": str(exc)}
                completed = True
            else:
                payload = raw if isinstance(raw, dict) else None
                completed = True
        reason = (
            "research_completed_too_late" if completed else "research_cancelled"
        )
        preview = ""
        if completed and isinstance(payload, dict) and payload.get("data") is not None:
            preview = json.dumps(payload.get("data"), default=str)
        _finalize_research_trail(
            state,
            item,
            status=_research_trail_status(
                success=bool(payload and payload.get("success")),
                error=str((payload or {}).get("error") or ""),
                skip_reason=reason,
            ),
            skip_reason=reason,
            success=bool(payload and payload.get("success")),
            error=str((payload or {}).get("error") or ""),
            preview=preview,
        )
        if state.passes:
            state.current_record.skipped_calls.append(
                {
                    "tool": "websearch",
                    "arguments": item.arguments,
                    "reason": reason,
                }
            )


#: Failure classes (``vendors.transport.FAILURE_CLASSES``) that say no call to
#: this tool can work this wake. Anything else is treated as transient.
PERMANENT_FAILURE_CODES = frozenset({"auth", "not_configured", "circuit_open"})
#: Attempts at one call (same tool, same arguments) before it is given up.
CALL_MAX_ATTEMPTS = 2
#: Distinct failing calls before the whole tool is benched for the wake.
TOOL_BREAKER_DISTINCT_FAILURES = 3
#: Discovery tools whose timeouts and rate limits never count toward the
#: breaker: an empty or partial answer from them is still a usable answer, and
#: a rate limit on one call must not bench the tool for every later call.
_SOFT_TIMEOUT_TOOLS = frozenset({"find_markets", "websearch", "get_market_snapshot"})
_SOFT_FAILURES = frozenset({"timeout", "rate_limited"})
#: Refusals of one call for what it named, never of the tool: a malformed call
#: must not bench every later, well-formed call. The call stays in
#: ``seen_calls``: asking again gets the same answer.
_CALL_REFUSALS = frozenset({"invalid_input"})


def _failure_code(error: str, code: str) -> str:
    """The failure class, from ``code`` or, for envelopes that predate it, text."""
    if code:
        return code
    text = error.lower()
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if "429" in text or "too many requests" in text or "rate limit" in text:
        return "rate_limited"
    if any(token in text for token in ("401", "403", "unauthorized", "forbidden")):
        return "auth"
    return ""


def record_call_failure(
    state: WakeState, tool: str, args: dict[str, Any], *, error: str, code: str
) -> None:
    """Scope a failure to the call that failed, not the whole tool.

    One failed call used to disable its tool for the rest of the wake, so a
    single timeout on one market's snapshot blocked every other market's. Now:
    a permanent class benches the tool; anything else gives that exact call one
    retry, and the tool is benched only after several distinct calls fail.
    """
    failure = _failure_code(error, code)
    if failure in _CALL_REFUSALS:
        return
    if failure in PERMANENT_FAILURE_CODES:
        state.trails.failures[tool] = error or failure
        return
    key = toolplan.call_key(tool, args)
    attempts = state.trails.call_failures.get(key, 0) + 1
    state.trails.call_failures[key] = attempts
    if attempts < CALL_MAX_ATTEMPTS:
        # The dedupe set would otherwise refuse the retry as a duplicate.
        state.trails.seen_calls.discard(key)
    if failure in _SOFT_FAILURES and tool in _SOFT_TIMEOUT_TOOLS:
        return
    failed = state.trails.failed_call_keys.setdefault(tool, set())
    failed.add(key)
    if len(failed) >= TOOL_BREAKER_DISTINCT_FAILURES:
        state.trails.failures[tool] = (
            f"failed on {len(failed)} different calls this wake; last: {error or failure}"
        )


def _observe_result(state: WakeState, result: dict[str, Any]) -> ToolObservation:
    """Ingest one raw result into an observation, without changing market state."""
    tool = str(result.get("_tool") or "")
    args = result.get("_arguments") if isinstance(result.get("_arguments"), dict) else {}
    success = bool(result.get("success"))
    skip_reason = str(result.get("_skip_reason") or "")
    error = str(result.get("error") or "")
    code = str(result.get("code") or "").strip().lower()
    status = "skipped" if skip_reason else result_status(
        success=success,
        status=str(result.get("status") or ""),
        code=code,
        error=error,
        partial=bool(result.get("partial")),
    )
    # Rows that landed before a deadline: kept as evidence marked partial,
    # never read as a complete answer.
    partial_data = result.get("partial_data") if status == "timeout" else None

    if not success and not skip_reason:
        record_call_failure(state, tool, args, error=error, code=code)

    observation = format_observation(
        tool_name=tool,
        success=success,
        data=result.get("data"),
        error=error or None,
        skip_reason=skip_reason,
        arguments=args,
        partial=bool(result.get("partial")),
        status=str(result.get("status") or ""),
        code=code,
        partial_data=partial_data,
        reason=str(result.get("reason") or ""),
    )
    fingerprint = str(observation.get("fingerprint") or "")
    if fingerprint and fingerprint in state.trails.seen_fingerprints and not skip_reason:
        skip_reason = "duplicate_result"
        observation["evidence_class"] = "duplicate_or_echo"
    if fingerprint:
        state.trails.seen_fingerprints.add(fingerprint)

    return ToolObservation(result, observation, tool, args, success, skip_reason, error, code, status, partial_data)


def _ingest(
    state: WakeState,
    record: PassRecord,
    results: list[dict[str, Any]],
    *,
    stage: str = "load_context",
    register_market_ids: bool = True,
) -> None:
    for result in results:
        ingested = _observe_result(state, result)
        state.markets.record(
            ingested, register=register_market_ids,
            scope=state.memory.memory_scope, id_registry=state.trails.id_registry,
        )
        observation = ingested.formatted
        tool, args = ingested.tool, ingested.arguments
        success, skip_reason = ingested.success, ingested.skip_reason
        error, code, status = ingested.error, ingested.code, ingested.status
        partial_data = ingested.partial_data
        fingerprint = str(observation.get("fingerprint") or "")

        # Whole payload, bounded by EVIDENCE_ITEM_CHAR_CAP — which sits above
        # WINDOW_CHAR_BUDGET, so nothing droppable here was ever renderable.
        if success:
            result_text, dropped_chars = capped_result_text(result.get("data"))
        elif partial_data:
            result_text, dropped_chars = capped_result_text(partial_data)
        else:
            result_text, dropped_chars = "", 0
        if dropped_chars:
            logger.warning(
                "evidence capped round=%s tool=%s dropped=%s chars",
                state.round_no,
                tool,
                dropped_chars,
            )

        item = state.evidence.add(
            EvidenceItem(
                evidence_id=state.evidence.next_id(),
                round_no=state.round_no,
                tool=tool,
                arguments=args,
                success=success,
                error=error,
                skip_reason=skip_reason,
                full_text=result_text,
                truncated_chars=dropped_chars,
                salient=observation.get("salient") or {},
                fingerprint=fingerprint,
                condition_ids=[str(c) for c in (observation.get("condition_ids") or [])],
                untrusted=bool(observation.get("untrusted")),
                evidence_class=str(observation.get("evidence_class") or ""),
                latency_ms=result.get("_latency_ms"),
                created_at=str(result.get("_created_at") or ""),
                status=status,
            )
        )
        record.evidence_ids.append(item.evidence_id)
        record.calls.append({"tool": tool, "arguments": args, "evidence_id": item.evidence_id})
        if tool == "find_markets":
            if observation.get("empty_result"):
                record.empty_evidence_ids.append(item.evidence_id)
        if skip_reason:
            record.skipped_evidence_ids.append(item.evidence_id)
            record.skipped_calls.append(
                {"tool": tool, "arguments": args, "reason": skip_reason}
            )

        trail_row = {
            # ``round`` and ``pass`` stay INTEGERS. record.py builds a
            # ToolCallRecord with int(call["round"]) against a typed, DB-backed
            # column, so a stage name here raises ValueError and takes the
            # whole run payload with it. Attribution goes in its own key.
            "round": state.round_no,
            "pass": state.round_no,
            "stage": stage,
            "launched_pass": result.get("_launched_pass", state.round_no),
            "tool": tool,
            "arguments": args,
            "success": success,
            "error": error or None,
            "skip_reason": skip_reason,
            "status": _research_trail_status(
                success=success, error=error, skip_reason=skip_reason, code=code
            )
            if tool == "websearch"
            else _TRAIL_STATUS.get(status, "failed"),
            "latency_ms": result.get("_latency_ms"),
            "resource_usage": result.get("resource_usage")
            if isinstance(result.get("resource_usage"), dict)
            else {},
            "created_at": result.get("_created_at") or "",
            "evidence_id": item.evidence_id,
            "evidence_class": item.evidence_class,
            "condition_ids": list(item.condition_ids),
            "fingerprint": fingerprint,
            "result_full": item.full_text,
            "result_truncated_chars": item.truncated_chars,
            "result_preview": json.dumps(item.salient, default=str)[:2000],
            # A memory search's query and hits as Zep returned them, for the
            # trace UI. Kept out of ``result_full``: the model never sees it.
            "memory_search": result.get("memory_search")
            if isinstance(result.get("memory_search"), dict)
            else {},
        }
        trail_index = result.get("_trail_index")
        if isinstance(trail_index, int) and 0 <= trail_index < len(state.trails.tool_trail):
            existing = state.trails.tool_trail[trail_index]
            launched = existing.get("launched_pass", result.get("_launched_pass"))
            existing.update(trail_row)
            if launched is not None:
                existing["launched_pass"] = launched
        else:
            state.trails.tool_trail.append(trail_row)

async def _run_wave(
    state: WakeState,
    record: PassRecord,
    calls: list[dict[str, Any]],
    *,
    stage: str = "load_context",
    force: bool = False,
    register_market_ids: bool = True,
) -> int:
    if not calls:
        return 0
    batch = calls[:MAX_CALLS_PER_WAVE]
    dropped = calls[MAX_CALLS_PER_WAVE:]
    if dropped:
        # Never silently: the agent is told what was not run.
        record.skipped_calls.extend(
            {
                "tool": str(c.get("tool") or ""),
                "arguments": c.get("arguments") or {},
                "reason": f"over_wave_limit_{MAX_CALLS_PER_WAVE}",
            }
            for c in dropped
        )
        logger.info(
            "loop deferred %s call(s) over wave limit round=%s", len(dropped), state.round_no
        )
    gathered = await asyncio.gather(
        *[_run_one(state, call, force=force) for call in batch],
        return_exceptions=True,
    )
    results: list[dict[str, Any]] = []
    for call, item in zip(batch, gathered):
        if isinstance(item, BaseException):
            results.append(
                {
                    "success": False,
                    "data": None,
                    "error": str(item),
                    "_tool": str(call.get("tool") or ""),
                    "_arguments": call.get("arguments") or {},
                    "_skip_reason": "",
                    "_latency_ms": 0.0,
                    "_created_at": _utc_iso_now(),
                    "_scope_node": str(call.get("scope_node") or ""),
                }
            )
        else:
            results.append(item)
    _ingest(
        state,
        record,
        results,
        stage=stage,
        register_market_ids=register_market_ids,
    )
    dispatched = sum(
        1
        for r in results
        if str(r.get("_skip_reason") or "") not in _NON_DISPATCHED_SKIPS
    )
    # Only calls that actually left the process cost budget. A duplicate the
    # planner re-asked for is a planning mistake, not a spend.
    state.budget.spent_tool_calls += dispatched
    return dispatched


async def run_readonly(
    state: WakeState,
    record: PassRecord,
    calls: list[dict[str, Any]],
    *,
    stage: str,
) -> int:
    """Dispatch for a stage that may look again but may not discover.

    Three differences from a Load Context wave, and each one is the point:

    - ``force`` — the caller is re-fetching something the wake already has.
      Without it the wake-wide dedupe rejects a re-price before dispatch and
      the whole round is a no-op.
    - ``register_market_ids=False`` — a refreshed price may reach the window; a
      new market id may not reach the grounding registry.
    - no backgrounding. ``websearch`` normally returns a task so market tools
      do not wait on it, but a caller here reads the result in the very next
      breath, so a task it never awaits is a search that may as well not have
      run.
    """
    return await _run_wave(
        state,
        record,
        calls,
        stage=stage,
        force=True,
        register_market_ids=False,
    )
