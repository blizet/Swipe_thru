"""One place where the loop talks to the model.

``core.llm.generate_reply`` is synchronous, so every call goes through a thread.
JSON steps get one repair retry; the free-text reasoning step gets none, because
any text it returns is usable.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from copy import copy
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from formatting.json import parse_json_object
from core.llm import StreamSteered, _static_prefix_hash, generate_reply, model_served_matches
from contracts.agent.model_profiles import (
    model_binding_for_state,
    reasoning_effort_for_state,
    thinking_budget_for,
)
from orchestrator.loop import guard
from orchestrator.loop.prompts import LOOP_DOCTRINE_VERSION
from orchestrator.loop.state import BudgetExhausted

if TYPE_CHECKING:
    from orchestrator.loop.state import WakeState

logger = logging.getLogger(__name__)

_REPAIR_USER = (
    "Your previous reply was not one valid JSON object matching the contract. "
    "Reply with one JSON object only, no prose and no code fence."
)

# The loop may revisit one provider/model lane several times in a wake. Foundry
# Chat Completions is request-stateless, so preserve the provider-local turn
# sequence here and replay it on the next request. This is intentionally a
# character ceiling, not a token estimate: callers already have a full,
# stage-specific prompt and this auxiliary context must never crowd it out.
_MAX_PROVIDER_REPLAY_CHARS = 24_000


def _normalise_messages(
    messages: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Keep only usable chat turns; system doctrine stays request-local."""
    cleaned: list[dict[str, str]] = []
    for message in messages:
        role = str(message.get("role") or "").strip().lower()
        content = str(message.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            cleaned.append({"role": role, "content": content})
    return cleaned


def _bounded_message_history(
    messages: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Return recent complete-enough turns without starting at an assistant."""
    kept_reversed: list[dict[str, str]] = []
    chars = 0
    for message in reversed(messages):
        cost = len(message["content"])
        if kept_reversed and chars + cost > _MAX_PROVIDER_REPLAY_CHARS:
            break
        kept_reversed.append(message)
        chars += cost
    kept = list(reversed(kept_reversed))
    while kept and kept[0]["role"] == "assistant":
        kept.pop(0)
    return kept


def _provider_message_history(state: WakeState, lane_id: str) -> list[dict[str, str]]:
    histories = state.trails.provider_message_history
    if not isinstance(histories, dict):
        histories = {}
        state.trails.provider_message_history = histories
    history = histories.get(lane_id)
    if not isinstance(history, list):
        history = []
        histories[lane_id] = history
    return history


def _replayed_messages(
    state: WakeState,
    *,
    lane_id: str,
    lane: dict[str, Any],
    messages: list[dict[str, str]],
    mark_cache: bool = False,
) -> list[dict[str, Any]]:
    """Replay this lane's prior turns ahead of the stage's new turn.

    With ``mark_cache`` the last replayed turn carries a breakpoint: the
    replayed turns are byte-identical to what the previous step sent, so the
    next step reads them back (81% of a re-plan's prompt, measured, against
    37% with the system prefix alone). The caller asks for it only when the
    system blocks after its breakpoints are also unchanged since the lane's
    last call (see ``_system_tail_hash``); otherwise the history sits behind
    bytes that differ and the breakpoint only buys a write nothing reads.
    """
    history = _provider_message_history(state, lane_id)
    replay: list[dict[str, Any]] = list(_bounded_message_history(history))
    current = _normalise_messages(messages)
    lane["replayed_turns"] = len(replay)
    lane["replayed_chars"] = sum(len(message["content"]) for message in replay)
    if mark_cache and replay:
        replay[-1] = {**replay[-1], "cache": True}
    return [*replay, *current]


def _system_tail_hash(system_blocks: list[dict[str, Any]]) -> str:
    """Hash of the system blocks after the last breakpoint (the per-call tail).

    The planner's tail is the per-wake probe, fixed for the wake; Reasoning's
    and Decision's carry the evidence window, new every round. A replayed
    history breakpoint sits after this tail, so it can only be read back when
    the tail repeats — measured live, marking it behind a changed window wrote
    ~75% of each round-2 prompt and read none of it.
    """
    last = max((i for i, block in enumerate(system_blocks) if block.get("cache")), default=-1)
    tail = "\n\n".join(str(block.get("text") or "") for block in system_blocks[last + 1:])
    return hashlib.sha256(tail.encode("utf-8")).hexdigest()[:16]


def _whole_prompt_cached(usage: dict[str, Any]) -> bool:
    total = int(usage.get("input_tokens") or 0)
    touched = int(usage.get("cache_read_tokens") or 0) + int(usage.get("cache_creation_tokens") or 0)
    return total >= 2048 and touched >= 0.97 * total


def _shared_prefix_hash(system_blocks: list[dict[str, Any]]) -> str:
    """Hash through the FIRST breakpoint: the prefix every stage opens with."""
    first = next((i for i, block in enumerate(system_blocks) if block.get("cache")), -1)
    if first < 0:
        return ""
    return _static_prefix_hash([*system_blocks[:first], {**system_blocks[first], "cache": True}])


def _record_provider_turn(
    state: WakeState,
    *,
    lane_id: str,
    lane: dict[str, Any],
    messages: list[dict[str, str]],
    response: str,
) -> None:
    """Append one successful exchange to the provider-local transient lane."""
    history = _provider_message_history(state, lane_id)
    history.extend(_normalise_messages(messages))
    text = str(response or "").strip()
    if text:
        history.append({"role": "assistant", "content": text})
    bounded = _bounded_message_history(history)
    history[:] = bounded
    lane["history_turns"] = len(bounded)
    lane["history_chars"] = sum(len(message["content"]) for message in bounded)


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else ""


def _context_index(state: WakeState) -> dict[str, dict[str, Any]]:
    index = state.audit.context_index
    if not isinstance(index, dict):
        index = {}
        state.audit.context_index = index
    index.setdefault("windows", {})
    index.setdefault("scopes", {})
    return index


def _context_ref(state: WakeState, *, window_in_prompt: bool) -> dict[str, Any]:
    """What this call could see, stamped at call time.

    The pass record keeps only the last window of its pass, and a pass can
    rebuild its window mid-pass (a reasoning web check, a decision
    verification), so the call itself has to say which window it read. Each
    row carries hashes, counts and the short ev-N ids this call asked to
    re-open; the window's id lists are stored once per distinct window and
    scope in ``state.context_index`` and persisted with the loop audit. No
    prompt text leaves the wake through this.

    ``window_in_prompt`` is declared by the caller that built the prompt
    (Reasoning and Decision carry the window, the memory scope and the
    working state; the planner does not), not inferred from its label.
    """
    if not window_in_prompt:
        return {"window_in_prompt": False}
    audit = state.audit.window_audit or {}
    window_text = str(state.window_text or "")
    window_hash = _short_hash(window_text)
    scope = state.memory.memory_scope
    scope_nodes: list[str] = []
    if scope is not None and getattr(scope, "active", False):
        scope_nodes = [node.short_id for node in scope.ordered()]
    scope_hash = _short_hash("\n".join(scope_nodes))
    working = state.working
    render = getattr(working, "render", None)
    working_text = str(render() if callable(render) else "")

    index = _context_index(state)
    inline_ids = list(audit.get("inline_ids") or [])
    indexed_ids = list(audit.get("indexed_ids") or [])
    if window_hash and window_hash not in index["windows"]:
        index["windows"][window_hash] = {
            "inline_ids": inline_ids,
            "indexed_ids": indexed_ids,
        }
    if scope_hash and scope_hash not in index["scopes"]:
        index["scopes"][scope_hash] = scope_nodes
    return {
        "window_in_prompt": True,
        "window_hash": window_hash,
        # What THIS call asked to re-open. Per call, not per window: two calls
        # can render the same text (the recalled item was already inline)
        # while asking for different things. Survivors are in the window's
        # ``inline_ids``; a requested id the budget evicted is not.
        "recall_requested": [str(i) for i in (audit.get("recalled_ids") or [])][:20],
        "window_chars": len(window_text),
        "inline_count": len(inline_ids),
        "indexed_count": len(indexed_ids),
        "scope_hash": scope_hash,
        "working_state_hash": _short_hash(working_text),
    }


def _orchestrator_cache_key(
    state: WakeState,
    *,
    provider: str,
    model: str,
    system_blocks: list[dict[str, Any]],
) -> str | None:
    """Sticky provider key for an exact shared-prefix cohort.

    Providers match this key *and* the byte-identical prefix at a cache
    breakpoint. Scope it to one tenant/agent so Fireworks affinity never
    deliberately routes another customer's wake into this lane.

    Keyed on the prefix through the FIRST breakpoint — identity and memory,
    the group every stage opens with — so planner, Reasoning and Decision, and
    research and book wakes, route to one cache and read what each other
    wrote. Keyed through the last breakpoint, each stage's own doctrine split
    them into separate cohorts that could never share a byte.
    """
    if not any(block.get("cache") for block in system_blocks):
        return None
    prefix_hash = _shared_prefix_hash(system_blocks)
    if not prefix_hash:
        return None
    # Legacy callers may supply principal IDs directly; these are not WakeState fields.
    principal = str(
        getattr(state, "user_id", "")
        or getattr(state.config, "user_id", "")
        or getattr(state, "agent_id", "")
        or state.run_id
        or "anonymous"
    )
    payload = "|".join(
        (
            LOOP_DOCTRINE_VERSION,
            str(provider or "").lower(),
            str(model or "").lower(),
            principal,
            prefix_hash,
        )
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"orchestrator:{digest}"


def _lane_stage(label: str) -> str:
    """The stage a call belongs to; a JSON repair shares its stage's lane."""
    stage = str(label or "").strip().lower()
    if stage.endswith("_repair"):
        stage = stage[: -len("_repair")]
    return stage or "call"


def _provider_lane(
    state: WakeState,
    *,
    provider: str,
    model: str,
    cache_key: str | None,
    run_id: str,
    stage: str = "call",
) -> tuple[str, dict[str, Any]]:
    """Return this wake's per-provider/model/stage lane audit record.

    Every lane belongs to the same run, but keeps its own turn history. Foundry
    Chat Completions is stateless, so the lane is replayed explicitly.

    Per stage, not per model: every stage already builds a fresh context with
    the earlier stages' results in it, so replaying their raw turns as well
    sent the same material twice (the planner's JSON reached Decision both as
    evidence and as replayed chat). Within a stage -- planner steps, a repair
    -- the continuity is kept.
    """
    provider_name = str(provider or "").strip().lower() or "unknown"
    model_name = str(model or "").strip() or "unknown"
    lane_id = f"{provider_name}:{model_name}:{stage}"
    lanes = state.trails.provider_lanes
    if not isinstance(lanes, dict):
        lanes = {}
        state.trails.provider_lanes = lanes
    lane = lanes.setdefault(
        lane_id,
        {
            "provider": provider_name,
            "model": model_name,
            "mode": "application_replay",
            "calls": 0,
            "cache_key": cache_key or "",
            "run_id": run_id,
            "history_turns": 0,
            "history_chars": 0,
        },
    )
    lane["calls"] = int(lane.get("calls") or 0) + 1
    if cache_key:
        lane["cache_key"] = cache_key
    lane["run_id"] = run_id
    return lane_id, lane


async def complete(
    state: WakeState,
    *,
    system_blocks: list[dict[str, Any]],
    messages: list[dict[str, str]],
    max_tokens: int,
    reasoning_max_tokens: int | None = None,
    response_format: dict[str, Any] | None = None,
    label: str = "",
    window_in_prompt: bool = False,
) -> str:
    """One model call. Returns raw text.

    ``window_in_prompt``: the caller's prompt carries the evidence window, the
    memory scope and the working state, so the call's ``context_ref`` names
    them.
    """
    # Backstop only. The loop checks ``budget.exhausted()`` before each stage
    # and forces a commit while the reserve still covers the final Decision
    # call and its repair retry, so this should never fire.
    budget = state.budget
    if budget is not None and budget.hard_llm_calls_left() <= 0:
        raise BudgetExhausted(
            f"wake exceeded its {budget.max_llm_calls}-call provider budget"
        )
    state.llm_calls += 1
    if budget is not None:
        budget.spent_llm_calls += 1

    config = state.config
    binding = model_binding_for_state(
        getattr(config, "model", ""), label
    )
    agent_effort = getattr(config, "reasoning_effort", None)
    reasoning_effort = reasoning_effort_for_state(
        getattr(config, "model", ""), label, agent_effort
    )
    # The agent's own level, when it applies to this stage: the call may think
    # this many tokens on top of the stage's answer budget, and no more.
    think_budget = thinking_budget_for(getattr(config, "model", ""), label, agent_effort)
    if think_budget:
        reasoning_max_tokens = max_tokens + think_budget
    settings = state.settings
    if binding is not None:
        try:
            settings = replace(
                settings, llm_provider=binding.provider, model=binding.model
            )
        except TypeError:
            # Test doubles and embedders may provide a SimpleNamespace instead
            # of core.config.Settings. Copy it so the state-scoped override
            # remains isolated to this call either way.
            settings = copy(settings)
            settings.llm_provider = binding.provider
            settings.model = binding.model
    cache_key = _orchestrator_cache_key(
        state,
        provider=str(getattr(settings, "llm_provider", "") or ""),
        model=str(getattr(settings, "model", "") or ""),
        system_blocks=system_blocks,
    )
    prompt_cache = cache_key is not None
    prefix_hash = _static_prefix_hash(system_blocks)
    run_id = str(state.run_id or "").strip()
    lane_id, lane = _provider_lane(
        state,
        provider=str(getattr(settings, "llm_provider", "") or ""),
        model=str(getattr(settings, "model", "") or ""),
        cache_key=cache_key,
        run_id=run_id,
        stage=_lane_stage(label),
    )
    tail_hash = _system_tail_hash(system_blocks)
    replayed_messages = _replayed_messages(
        state,
        lane_id=lane_id,
        lane=lane,
        messages=messages,
        mark_cache=prompt_cache and lane.get("system_tail_hash") == tail_hash,
    )
    lane["system_tail_hash"] = tail_hash
    context_ref = _context_ref(state, window_in_prompt=window_in_prompt)
    # Stamped now, before the provider is asked: provenance must not depend on
    # the usage callback firing or on the bounded usage trail keeping the row.
    last_refs = state.audit.last_context_ref
    if isinstance(last_refs, dict):
        last_refs[_lane_stage(label)] = {
            "round": state.round_no,
            "label": label,
            "ref": context_ref,
        }

    def _capture_usage(usage: dict[str, Any]) -> None:
        captured.update(usage)
        retries = int(usage.get("retries") or 0)
        if retries and budget is not None:
            # A retry is a provider call: it spends the wake's budget too.
            budget.spent_llm_calls += retries
            state.llm_calls += retries
        trail = state.trails.llm_call_trail
        requested_model = str(usage.get("model") or "")
        served_model = str(usage.get("model_served") or "")
        # core.llm counts and logs a mismatch for every caller; the loop only
        # records it on the call's own row.
        model_match = model_served_matches(requested_model, served_model)
        input_tokens = int(usage.get("input_tokens") or 0)
        trail.append(
            {
                "step": label,
                "round": state.round_no,
                "provider": str(usage.get("provider") or ""),
                "model": requested_model,
                # What the provider says it ran, next to what was asked for.
                # ``model_mismatch`` is None when it cannot be judged.
                "model_served": served_model,
                "model_mismatch": None if model_match is None else not model_match,
                "context_ref": context_ref,
                "input_tokens": input_tokens,
                "output_tokens": int(usage.get("output_tokens") or 0),
                # Hidden reasoning, already inside output_tokens.
                "reasoning_tokens": int(usage.get("reasoning_tokens") or 0),
                "reasoning_effort": reasoning_effort or "",
                # "agent" when the operator's level set the effort and cap.
                "effort_source": "agent" if think_budget else "default",
                "thinking_budget": int(think_budget or 0),
                "reasoning_max_tokens": int(reasoning_max_tokens or 0),
                "cache_read_tokens": int(usage.get("cache_read_tokens") or 0),
                # A cancelled call has no usage chunk; core.llm applied the
                # lane's last measured cache share to its estimated input.
                "cache_estimated": bool(usage.get("cache_estimated")),
                "cache_creation_tokens": int(usage.get("cache_creation_tokens") or 0),
                "cache_miss_tokens": int(usage.get("cache_miss_tokens") or 0),
                "duration_ms": round(float(usage.get("duration_ms") or 0), 3),
                "prompt_cache_requested": bool(usage.get("cache_requested", prompt_cache)),
                "prompt_cache_supported": bool(usage.get("cache_supported", False)),
                "prompt_cache_key": cache_key or "",
                "static_prefix_hash": prefix_hash,
                "provider_lane": lane_id,
                "provider_lane_mode": str(lane.get("mode") or ""),
                "run_id": run_id,
                "provider_response_id": str(usage.get("response_id") or ""),
                "replayed_turns": int(lane.get("replayed_turns") or 0),
                "retries": retries,
                "retry_errors": list(usage.get("retry_errors") or []),
                "error": str(usage.get("error") or ""),
                # A call the running guardrail cancelled: its usage chunk never
                # arrived, so the tokens are an estimate of what was billed.
                "failure_kind": str(usage.get("failure_kind") or ""),
                "usage_estimated": bool(usage.get("usage_estimated")),
                # What the request finally asked of the cache, after any
                # refused field was stripped: "explicit", "implicit", "off"
                # or "affinity".
                "prompt_cache_mode": str(usage.get("prompt_cache_mode") or ""),
                "response_format_mode": str(usage.get("response_format_mode") or ""),
                # Every input token read or written: the provider cached the
                # prompt whole instead of at its breakpoints, the signature of
                # the schema-in-response_format failure this layout fixed.
                "whole_prompt_cached": _whole_prompt_cached(usage),
            }
        )
        # Repairs and all normal calls are retained for the current bounded
        # wake. Keep a ceiling anyway so an unexpectedly looping caller cannot
        # turn an audit record into unbounded persisted state.
        _trim_trail(trail)

    captured: dict[str, Any] = {}

    kwargs: dict[str, Any] = {
        "system_prompt": "",
        "messages": replayed_messages,
        "system_blocks": system_blocks,
        "max_tokens": max_tokens,
        "reasoning_max_tokens": reasoning_max_tokens,
        "append_utc": False,
        "prompt_cache": prompt_cache,
        "prompt_cache_key": cache_key,
        "on_usage": _capture_usage,
        "context_meta": {
            "loop_step": label,
            "loop_round": state.round_no,
            "prompt_cache_key": cache_key or "",
            "static_prefix_hash": prefix_hash,
            "provider_lane": lane_id,
            "provider_lane_mode": str(lane.get("mode") or ""),
            "run_id": run_id,
            "replayed_turns": int(lane.get("replayed_turns") or 0),
            # The transport resends only what can recover (5xx, 429 after its
            # Retry-After, a connection dropped before any response), once,
            # while this window has time left and the call budget covers it.
            # The window never cuts a call that is still streaming; only a
            # stall does.
            **_transport_meta(budget),
            # What a call cancelled mid-stream should be assumed to have read
            # from cache, since it never reports usage.
            "cache_share_hint": _lane_cache_share(state.trails.llm_call_trail, lane_id),
        },
    }
    if response_format is not None:
        kwargs["response_format"] = response_format
    if reasoning_effort:
        kwargs["reasoning_effort"] = reasoning_effort
        if think_budget:
            kwargs["reasoning_effort_explicit"] = True
    watch = guard.begin(state, label, lambda: _prompt_text(system_blocks, replayed_messages))
    try:
        while True:
            watcher = watch.watcher() if watch is not None else None
            if watcher is not None:
                kwargs["on_delta"] = watcher
            else:
                kwargs.pop("on_delta", None)
            try:
                text = await asyncio.to_thread(generate_reply, settings, **kwargs)
                break
            except StreamSteered as steer:
                # The running guardrail cancelled the stream. The first call was
                # charged when it started; the re-issue is a provider call of its
                # own, charged here. It carries the partial reply and the
                # correction, then runs under a watcher that cannot cancel it
                # again.
                if watch is None:
                    raise
                if budget is not None and budget.hard_llm_calls_left() <= 0:
                    raise BudgetExhausted(
                        f"wake exceeded its {budget.max_llm_calls}-call provider budget"
                    ) from steer
                state.llm_calls += 1
                if budget is not None:
                    budget.spent_llm_calls += 1
                extra = watch.after_steer(steer)
                kwargs["messages"] = [*kwargs["messages"], *extra]
                # The wake's clock and call budget moved while the cancelled
                # call streamed; the transport retries by what is left now.
                kwargs["context_meta"] = {**kwargs["context_meta"], **_transport_meta(budget)}
    except BaseException:
        if watch is not None:
            guard.drain_judge_trail(state)
        raise
    # The lane's replay history keeps the exchange as the wake meant it: the
    # original turn and the reply that was kept. A steer's partial reply and
    # correction quote the very text the guard removed, so they are not kept.
    _record_provider_turn(
        state,
        lane_id=lane_id,
        lane=lane,
        messages=messages,
        response=text,
    )
    if state.trails.llm_call_trail:
        state.trails.llm_call_trail[-1].update(
            {
                "provider_history_turns": int(lane.get("history_turns") or 0),
                "provider_history_chars": int(lane.get("history_chars") or 0),
            }
        )
    if watch is not None:
        # After the update above, which belongs to the model call's own row:
        # the judge calls' tokens are billed like any other.
        guard.drain_judge_trail(state)
    return text


def _trim_trail(trail: list[dict[str, Any]], cap: int = 64) -> None:
    """Keep the trail within ``cap`` rows. Oldest model rows go first; the judge
    rows (one per round, summed in place) cannot be re-drained once dropped."""
    droppable = [i for i, row in enumerate(trail) if row.get("step") != "guard_judge"]
    for index in reversed(droppable[: max(0, len(trail) - cap)]):
        del trail[index]


def _lane_cache_share(trail: list[dict[str, Any]], lane_id: str) -> float:
    """The share of its prompt this lane's last measured call read from cache.

    A call the guard cancels never reports usage; billing it as uncached would
    overcharge a prompt that is mostly cache hits, so this share is applied to
    its estimated input. 0.0 when the lane has no measured call yet.
    """
    for earlier in reversed(trail):
        earlier_input = int(earlier.get("input_tokens") or 0)
        if (
            earlier.get("provider_lane") == lane_id
            and not earlier.get("usage_estimated")
            and earlier_input > 0
        ):
            return min(1.0, int(earlier.get("cache_read_tokens") or 0) / earlier_input)
    return 0.0


def _transport_meta(budget: Any) -> dict[str, Any]:
    """What the transport may spend on retries: the wake clock left and whether
    the call budget covers one more call."""
    return {
        "wake_seconds_left": budget.remaining()["seconds"] if budget is not None else None,
        "max_retries": 1 if budget is None or budget.hard_llm_calls_left() >= 1 else 0,
    }


def _prompt_text(system_blocks: list[dict[str, Any]], messages: list[dict[str, Any]]) -> str:
    """The call's prompt as plain text, for the guard to look ids up in."""
    parts = [
        str(block.get("text") or "") if isinstance(block, dict) else str(block)
        for block in system_blocks or []
    ]
    parts.extend(str(message.get("content") or "") for message in messages or [])
    return "\n".join(parts)


async def complete_json(
    state: WakeState,
    *,
    system_blocks: list[dict[str, Any]],
    messages: list[dict[str, str]],
    max_tokens: int,
    reasoning_max_tokens: int | None = None,
    response_format: dict[str, Any] | None = None,
    required_key: str,
    label: str = "",
    window_in_prompt: bool = False,
) -> tuple[dict[str, Any], str, bool]:
    """One JSON model call with a single repair retry.

    Returns ``(parsed, raw, ok)``. ``ok`` is False when even the retry failed to
    produce an object carrying ``required_key`` — callers decide what that means.
    """

    def _usable(text: str) -> tuple[dict[str, Any], bool]:
        parsed = parse_json_object(text)
        if not isinstance(parsed, dict):
            return {}, False
        return dict(parsed), bool(str(parsed.get(required_key) or "").strip())

    raw = await complete(
        state,
        system_blocks=system_blocks,
        messages=messages,
        max_tokens=max_tokens,
        reasoning_max_tokens=reasoning_max_tokens,
        response_format=response_format,
        label=label,
        window_in_prompt=window_in_prompt,
    )
    parsed, ok = _usable(raw)
    if ok:
        return parsed, raw, True

    logger.info(
        "loop json repair step=%s round=%s preview=%s",
        label,
        state.round_no,
        (raw or "")[:200],
    )
    repaired = await complete(
        state,
        system_blocks=system_blocks,
        # The first malformed reply is already in this provider's replay lane.
        # Supplying only the repair instruction preserves one logical turn
        # instead of duplicating the original user message and malformed reply.
        messages=[{"role": "user", "content": _REPAIR_USER}],
        max_tokens=max_tokens,
        reasoning_max_tokens=reasoning_max_tokens,
        response_format=response_format,
        label=f"{label}_repair",
        window_in_prompt=window_in_prompt,
    )
    parsed, ok = _usable(repaired)
    return parsed, repaired, ok
