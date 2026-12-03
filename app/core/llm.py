"""
LLM wrapper for the app's chat and agent flows.

Every model — Claude, GPT, Qwen — is called through one Azure AI Foundry
resource. ``settings.llm_provider`` is a display grouping for telemetry,
not a client selector.

    generate_reply(settings, system_prompt, conversation_messages) -> str

where `conversation_messages` is always a plain list of
{"role": "user" | "assistant", "content": str} dicts, oldest first.

Optional ``system_blocks`` carries cache markers (``cache: True``) for a
stable prefix. GPT-5.6+ on Foundry gets explicit ``prompt_cache_breakpoint``
parts plus an optional ``prompt_cache_key``. When ``append_utc=False``,
callers must place UTC on the user turn themselves.

A JSON-schema ``response_format`` defeats those breakpoints: measured on
gpt-6-sol, a request carrying one is cached whole (every token written, at the
write premium) and only an exact extension of it ever reads back, while the
same request with ``json_object`` honours each breakpoint. So when breakpoints
are sent, a non-strict schema travels as text instead (an ``output_contract``
system block, placed by the caller where it caches, or appended here). A
strict schema keeps strict mode: its guarantee is worth more than the cache.

    generate_tool_step(settings, system_prompt, messages, tools) -> ToolStep

is the same call offering function tools. The caller runs the loop: it
appends ``step.assistant_message()`` and one ``{"role": "tool", ...}`` result
per call, then asks again.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Protocol

from core.config import Settings
from core.utc_clock import append_utc_time_context

logger = logging.getLogger(__name__)

MAX_TOKENS = 1024

UsageCallback = Callable[[dict[str, Any]], None]
#: Sees each piece of text as it streams: ``(new_text, text_so_far)``. It runs on
#: the thread reading the stream and may raise ``StreamSteered`` to cancel the
#: call. An object with a ``finish(text)`` method is also told when the stream
#: ends, and may raise there too. Any other exception it raises is logged and the
#: callback is dropped for the rest of the call: a watcher never breaks a reply.
DeltaCallback = Callable[[str, str], None]


@dataclass(frozen=True)
class ToolCall:
    """One function call the model asked for.

    ``arguments`` is ``{}`` when the model sent JSON that does not parse;
    ``raw_arguments`` is what it sent, replayed as-is on the next step.
    """

    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = "{}"


@dataclass(frozen=True)
class ToolStep:
    """One model turn: text, the tools it asked for, or both."""

    text: str
    tool_calls: tuple[ToolCall, ...] = ()

    def assistant_message(self) -> dict[str, Any]:
        """This turn as the assistant message the next step must carry."""
        return {
            "role": "assistant",
            "content": self.text or None,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.raw_arguments},
                }
                for call in self.tool_calls
            ],
        }


class CallObserver(Protocol):
    """Told about every model call made inside ``observe_calls``.

    ``call_closed`` gets the call's usage, or ``None`` when the provider billed
    nothing that is known. ``usage_estimated`` marks a call cut off before the
    provider reported its usage.
    """

    def call_opened(self) -> None: ...

    def call_closed(self, usage: dict[str, Any] | None) -> None: ...


_call_observer: ContextVar[CallObserver | None] = ContextVar("llm_call_observer", default=None)


@contextmanager
def observe_calls(observer: CallObserver | None) -> Iterator[None]:
    """Report every model call in this context to ``observer``: those awaited,
    run in tasks created here, or in ``asyncio.to_thread`` workers."""
    token = _call_observer.set(observer)
    try:
        yield
    finally:
        _call_observer.reset(token)


def _notify_usage(callback: UsageCallback | None, payload: dict[str, Any]) -> None:
    """Emit internal usage metadata without letting observability break a reply."""
    if callback is not None:
        try:
            callback(payload)
        except Exception:
            # Usage sinks are optional observability hooks. The completion is still
            # valid if a caller's recorder fails.
            pass


class LLMCallStalled(TimeoutError):
    """The provider sent no bytes for the call's whole stall budget."""


class LLMCallCeilingExceeded(TimeoutError):
    """A call kept streaming past ``LLM_CALL_CEILING_TIMEOUT_S`` without finishing."""


class StreamSteered(Exception):
    """A stream watcher cancelled the call to correct it, not because it failed.

    Carries what had streamed (``partial_text``) and what to tell the model
    (``note``). The caller re-issues the call with both; the transport never
    does, because a stream that has started is never resent.
    """

    def __init__(
        self,
        note: str,
        *,
        partial_text: str = "",
        violations: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(note)
        self.note = note
        self.partial_text = partial_text
        self.violations = list(violations or [])
        # The provider's own usage, set when the stream had already delivered
        # it (a steer at the end of a complete reply); None when cancelled
        # earlier, and the caller then estimates.
        self.usage: dict[str, Any] | None = None
        # How much text had streamed when it was cancelled: the partial reply
        # is cut at the violation, but the provider billed everything sent.
        self.streamed_chars = 0


#: How long a call may go without one byte from the provider, per model
#: family: ``(model prefixes, env override, default seconds)``. A call that
#: keeps streaming is never cut by this. A fixed total timeout used to be
#: here, and it killed grok-4.6 wakes that were still working (120s, then a
#: retry of the same 120s). For a model that streams nothing while it
#: reasons, the stall budget is in effect a cap on reasoning time, so it must
#: sit above the longest silence ``.agents/ops/bench_foundry_llm.py``
#: measures for that model.
#:
#: Measured 2026-10-08 on an ~8k-token wake prompt with a strict JSON answer
#: (n=4 per model):
#: - grok-4.6 streams no reasoning, but after headers it sends an SSE
#:   keep-alive every ~15s; its longest silence is the wait for headers
#:   (max 25.3s). 90s covers that with room for production running slower.
#: - FW-DeepSeek-V4-Pro streams its reasoning; longest silence 2.2s.
#: - DeepSeek-V4.1-Flash (2026-10-29, ~39k tokens, 5 concurrent) went silent
#:   mid-answer for up to 60.2s, so its family budget is 120s.
#: - gpt-6-sol/luna reason silently before headers (~140 reasoning tokens/s),
#:   so their budget must cover the reasoning cap, not the observed gap.
_STALL_FAMILIES: tuple[tuple[tuple[str, ...], str, float], ...] = (
    (("grok-",), "LLM_GROK_STALL_TIMEOUT_S", 90.0),
    (("deepseek", "fw-deepseek"), "LLM_DEEPSEEK_STALL_TIMEOUT_S", 120.0),
    (("gpt-", "o1", "o3", "o4"), "LLM_GPT_STALL_TIMEOUT_S", 180.0),
)
#: Models with no family row.
_STALL_TIMEOUT_DEFAULT_S = 180.0
#: Backstop for a call that never stalls and never ends (keep-alives forever).
#: Below the worker's 1800s watchdog; checked as each chunk lands.
_CALL_CEILING_DEFAULT_S = 900.0


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name) or default)
    except ValueError:
        value = default
    return max(1.0, value)


def _llm_stall_timeout_s(model: str = "") -> float:
    """Seconds a call to ``model`` may go without a byte before it is cut.

    ``LLM_STALL_TIMEOUT_S`` covers only models with no family row, so it can
    never undercut a family's measured budget.
    """
    normalized = str(model or "").strip().lower()
    for prefixes, env, default in _STALL_FAMILIES:
        if normalized.startswith(prefixes):
            return _env_seconds(env, default)
    return _env_seconds("LLM_STALL_TIMEOUT_S", _STALL_TIMEOUT_DEFAULT_S)


def _llm_call_ceiling_s() -> float:
    return _env_seconds("LLM_CALL_CEILING_TIMEOUT_S", _CALL_CEILING_DEFAULT_S)


def _foundry_timeout(stall_s: float) -> Any:
    """httpx applies ``read`` to every socket read -- the wait for response
    headers and each read of the streamed body -- so on a stream it is an idle
    timer, not a cap on the whole call."""
    import httpx

    return httpx.Timeout(connect=10.0, read=stall_s, write=30.0, pool=10.0)


# Reasoning models (o-series, gpt-5+) spend hidden reasoning tokens out of the
# same completion budget, so a small cap leaves nothing for the visible answer.
REASONING_MAX_COMPLETION_TOKENS = 16000
FAST_REASONING_MAX_COMPLETION_TOKENS = 4096
# Tight budgets for simple discussion + memory side-tasks (target ~3–5s turns).
SHAPE_MAX_TOKENS = 220
SHAPE_REASONING_MAX_TOKENS = 768
DISCUSSION_MAX_TOKENS = 320
DISCUSSION_WITH_TOOLS_MAX_TOKENS = 480
DISCUSSION_BRIEFING_MAX_TOKENS = 1600
DISCUSSION_REASONING_MAX_TOKENS = 1280
DISCUSSION_WITH_TOOLS_REASONING_MAX_TOKENS = 1792
DISCUSSION_BRIEFING_REASONING_MAX_TOKENS = 4096


def _join_system_blocks(system_blocks: list[dict[str, Any]] | None, system_prompt: str) -> str:
    if system_blocks:
        return "\n\n".join(
            str(b.get("text") or "") for b in system_blocks if str(b.get("text") or "").strip()
        ).strip()
    return (system_prompt or "").strip()


def _static_prefix_hash(system_blocks: list[dict[str, Any]] | None) -> str:
    """Stable hash of the exact cached prefix (through the last breakpoint)."""
    if not system_blocks:
        return ""
    import hashlib

    last_cache = -1
    for index, block in enumerate(system_blocks):
        if block.get("cache"):
            last_cache = index
    if last_cache < 0:
        return ""
    parts = [str(block.get("text") or "") for block in system_blocks[: last_cache + 1]]
    return hashlib.sha256("\n\n".join(parts).encode("utf-8")).hexdigest()[:16]


def _has_explicit_breakpoints(
    system_blocks: list[dict[str, Any]] | None,
    messages: list[dict[str, Any]] | None,
) -> bool:
    if any(block.get("cache") for block in (system_blocks or [])):
        return True
    return any(message.get("cache") for message in (messages or []))


def _sends_explicit_breakpoints(
    model: str,
    prompt_cache: bool,
    system_blocks: list[dict[str, Any]] | None,
    messages: list[dict[str, Any]] | None,
) -> bool:
    return bool(
        prompt_cache
        and _supports_explicit_prompt_cache(model)
        and _has_explicit_breakpoints(system_blocks, messages)
    )


def _schema_travels_as_text(response_format: dict[str, Any] | None) -> bool:
    """A non-strict JSON schema: guidance only, so text guides as well."""
    if not isinstance(response_format, dict) or response_format.get("type") != "json_schema":
        return False
    spec = response_format.get("json_schema")
    return isinstance(spec, dict) and isinstance(spec.get("schema"), dict) and not spec.get("strict")


def output_contract_text(response_format: dict[str, Any]) -> str:
    """The schema of a ``json_schema`` response format, as prompt text."""
    schema = (response_format.get("json_schema") or {}).get("schema") or {}
    return (
        "Output contract: reply with one JSON object and nothing else, matching "
        "this JSON Schema:\n" + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    )


def output_contract_block(response_format: dict[str, Any], *, role: str = "output_contract") -> dict[str, Any]:
    """A system block carrying ``response_format`` as text.

    Sent only when the request carries explicit breakpoints (then the schema
    goes as text and ``json_object`` replaces it); every other request drops
    the block and keeps the schema in ``response_format``, unchanged.
    """
    return {"text": output_contract_text(response_format), "role": role, "output_contract": True}


def _without_output_contracts(
    system_blocks: list[dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Drop contract blocks; a breakpoint one carried moves to the block before it."""
    if not system_blocks or not any(b.get("output_contract") for b in system_blocks):
        return system_blocks
    kept: list[dict[str, Any]] = []
    for block in system_blocks:
        if block.get("output_contract"):
            if block.get("cache") and kept:
                kept[-1] = {**kept[-1], "cache": True}
            continue
        kept.append(block)
    return kept


def _prompt_cache_mode(base_kwargs: dict[str, Any]) -> str:
    """What the request that was finally sent asked of the provider's cache."""
    options = base_kwargs.get("prompt_cache_options")
    if isinstance(options, dict) and options.get("mode") == "explicit":
        return "explicit" if "prompt_cache_breakpoint" in str(base_kwargs.get("messages")) else "off"
    if "x-session-affinity" in (base_kwargs.get("extra_headers") or {}):
        return "affinity"
    return "implicit"


def _content_block_count(
    system_blocks: list[dict[str, Any]] | None,
    messages: list[dict[str, Any]] | None,
    *,
    system_prompt: str = "",
) -> int:
    """Approximate Anthropic content-block count for the 20-block lookback."""
    if system_blocks:
        count = sum(1 for block in system_blocks if str(block.get("text") or "").strip())
    else:
        count = 1 if str(system_prompt or "").strip() else 0
    count += sum(1 for message in (messages or []) if _message_text(message))
    return count


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return "\n\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict)
        ).strip()
    return str(content or "")


def _anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip cache flags and attach cache_control to marked historical turns."""
    out: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "")
        text = _message_text(message)
        if message.get("cache"):
            out.append(
                {
                    "role": role,
                    "content": [
                        {
                            "type": "text",
                            "text": text,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                }
            )
        else:
            out.append({"role": role, "content": text})
    return out


def _openai_text_part(text: str, *, cache: bool) -> dict[str, Any]:
    part: dict[str, Any] = {"type": "text", "text": text}
    if cache:
        part["prompt_cache_breakpoint"] = {"mode": "explicit"}
    return part


def _openai_system_message(
    system_prompt: str,
    system_blocks: list[dict[str, Any]] | None,
    *,
    with_breakpoints: bool,
) -> dict[str, Any]:
    if with_breakpoints and system_blocks:
        parts: list[dict[str, Any]] = []
        for block in system_blocks:
            text = str(block.get("text") or "").strip()
            if not text:
                continue
            parts.append(_openai_text_part(text, cache=bool(block.get("cache"))))
        if parts:
            return {"role": "system", "content": parts}
    return {"role": "system", "content": system_prompt}


def _is_tool_protocol(message: dict[str, Any]) -> bool:
    """A tool result, or the assistant turn that asked for it."""
    return message.get("role") == "tool" or bool(message.get("tool_calls"))


def _openai_conversation_messages(
    messages: list[dict[str, Any]],
    *,
    with_breakpoints: bool,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for message in messages:
        if _is_tool_protocol(message):
            # Flattening to role + content would drop the call ids that pair
            # each tool result with its request.
            out.append({k: v for k, v in message.items() if k != "cache"})
            continue
        role = str(message.get("role") or "")
        text = _message_text(message)
        if with_breakpoints and message.get("cache"):
            out.append(
                {
                    "role": role,
                    "content": [_openai_text_part(text, cache=True)],
                }
            )
        else:
            out.append({"role": role, "content": text})
    return out


def _strip_openai_cache_fields(base_kwargs: dict[str, Any]) -> None:
    """Drop cache-only request fields after a provider rejection."""
    base_kwargs.pop("prompt_cache_options", None)
    base_kwargs.pop("prompt_cache_key", None)
    base_kwargs.pop("extra_headers", None)
    flattened: list[dict[str, Any]] = []
    for message in base_kwargs.get("messages") or []:
        if _is_tool_protocol(message):
            flattened.append(message)
            continue
        flattened.append(
            {"role": message.get("role"), "content": _message_text(message)}
        )
    base_kwargs["messages"] = flattened


def _openai_cache_usage(usage_obj: Any) -> tuple[int, int]:
    """Return (cache_read_tokens, cache_write_tokens) from Chat Completions usage."""
    if usage_obj is None:
        return 0, 0
    details = getattr(usage_obj, "prompt_tokens_details", None)
    if details is None and isinstance(usage_obj, dict):
        details = usage_obj.get("prompt_tokens_details")
    cache_read = 0
    cache_write = 0
    if isinstance(details, dict):
        cache_read = int(details.get("cached_tokens") or 0)
        cache_write = int(details.get("cache_write_tokens") or 0)
    elif details is not None:
        cache_read = int(getattr(details, "cached_tokens", 0) or 0)
        cache_write = int(getattr(details, "cache_write_tokens", 0) or 0)

    # Fireworks' OpenAI-compatible responses can expose the same values at the
    # top level instead of under ``prompt_tokens_details``. Prefer the standard
    # field when both are present, but never discard provider telemetry.
    if isinstance(usage_obj, dict):
        cache_read = cache_read or int(usage_obj.get("prompt_cache_hit_tokens") or 0)
        cache_write = cache_write or int(usage_obj.get("cache_write_tokens") or 0)
    else:
        cache_read = cache_read or int(
            getattr(usage_obj, "prompt_cache_hit_tokens", 0) or 0
        )
        cache_write = cache_write or int(
            getattr(usage_obj, "cache_write_tokens", 0) or 0
        )
    return cache_read, cache_write


def generate_reply(
    settings: Settings,
    *,
    system_prompt: str = "",
    messages: list[dict[str, str]],
    max_tokens: int | None = None,
    reasoning_max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    system_blocks: list[dict[str, Any]] | None = None,
    append_utc: bool = True,
    context_meta: dict[str, Any] | None = None,
    response_format: dict[str, Any] | None = None,
    prompt_cache: bool = False,
    prompt_cache_key: str | None = None,
    on_usage: UsageCallback | None = None,
    on_delta: DeltaCallback | None = None,
    reasoning_effort_explicit: bool = False,
) -> str:
    """One completion. ``reasoning_effort_explicit``: the effort is the agent
    operator's own choice, so it is sent even to a family whose generic effort
    is withheld (DeepSeek, see ``_accepted_reasoning_effort``)."""
    return _complete(
        settings,
        system_prompt=system_prompt,
        messages=messages,
        max_tokens=max_tokens,
        reasoning_max_tokens=reasoning_max_tokens,
        reasoning_effort=reasoning_effort,
        reasoning_effort_explicit=reasoning_effort_explicit,
        system_blocks=system_blocks,
        append_utc=append_utc,
        context_meta=context_meta,
        response_format=response_format,
        prompt_cache=prompt_cache,
        prompt_cache_key=prompt_cache_key,
        on_usage=on_usage,
        on_delta=on_delta,
    ).text


def generate_tool_step(
    settings: Settings,
    *,
    system_prompt: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    tool_choice: str = "auto",
    max_tokens: int | None = None,
    reasoning_max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    context_meta: dict[str, Any] | None = None,
    on_usage: UsageCallback | None = None,
) -> ToolStep:
    """One step of a tool loop: the reply, or the tool calls it wants first.

    ``tool_choice="none"`` keeps the tools declared (earlier steps' results
    refer to them) while making the model answer.
    """
    return _complete(
        settings,
        system_prompt=system_prompt,
        messages=messages,
        max_tokens=max_tokens,
        reasoning_max_tokens=reasoning_max_tokens,
        reasoning_effort=reasoning_effort,
        context_meta=context_meta,
        on_usage=on_usage,
        tools=tools,
        tool_choice=tool_choice,
    )


# What may follow a deployment name in the model a provider reports: a date
# ("gpt-6-sol-2026-09-22") or a numeric version ("-1017"). Nothing else, so a
# different model sharing the prefix ("gpt-6-sol-mini") is a mismatch.
_SERVED_SUFFIX = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d+)")


def model_served_matches(requested: str, served: str) -> bool | None:
    """Whether the provider served the deployment this call asked for.

    ``None`` when it cannot be judged: the provider named no model, or named
    an account path ("accounts/x/models/y") that is not comparable with a
    deployment name. Otherwise True only for the same name, optionally
    followed by a date or numeric version; a shorter or differently suffixed
    name is a mismatch.
    """
    want = str(requested or "").strip().lower()
    got = str(served or "").strip().lower()
    if not got or not want or "/" in got:
        return None
    if got == want:
        return True
    if not got.startswith(want):
        return False
    return _SERVED_SUFFIX.fullmatch(got[len(want):]) is not None

def _flag_served_model(requested: str, served: str, meta: dict[str, Any]) -> None:
    """Count and log a call the provider answered with a different model.

    Here rather than in one caller, so chat, voice and the orchestrator loop
    all raise the same alert when a deployment is repointed.
    """
    if model_served_matches(requested, served) is not False:
        return
    from core.telemetry import incr

    incr("llm_model_mismatch")
    logger.warning(
        "llm model mismatch requested=%s served=%s step=%s",
        requested,
        served,
        str(meta.get("loop_step") or ""),
    )


def _complete(
    settings: Settings,
    *,
    system_prompt: str = "",
    messages: list[dict[str, Any]],
    max_tokens: int | None = None,
    reasoning_max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    reasoning_effort_explicit: bool = False,
    system_blocks: list[dict[str, Any]] | None = None,
    append_utc: bool = True,
    context_meta: dict[str, Any] | None = None,
    response_format: dict[str, Any] | None = None,
    prompt_cache: bool = False,
    prompt_cache_key: str | None = None,
    on_usage: UsageCallback | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
    on_delta: DeltaCallback | None = None,
) -> ToolStep:
    if not _sends_explicit_breakpoints(settings.model, prompt_cache, system_blocks, messages):
        system_blocks = _without_output_contracts(system_blocks)
    joined = _join_system_blocks(system_blocks, system_prompt)
    if append_utc:
        joined = append_utc_time_context(joined)
    from core.telemetry import (
        Timer,
        record_exception,
        record_llm_invoke,
        traced_span,
    )

    meta = dict(context_meta or {})
    prefix_hash = _static_prefix_hash(system_blocks)
    if prefix_hash and "static_prefix_hash" not in meta:
        meta["static_prefix_hash"] = prefix_hash
    if prompt_cache_key and "prompt_cache_key" not in meta:
        meta["prompt_cache_key"] = prompt_cache_key
    meta.setdefault("prompt_cache_requested", bool(prompt_cache))
    meta.setdefault("prompt_cache_supported", _supports_prompt_cache(settings.model))
    meta.setdefault(
        "prompt_cache_provider",
        "fireworks" if _is_fireworks_model(settings.model) else "azure_openai",
    )
    meta.setdefault(
        "content_block_count",
        _content_block_count(system_blocks, messages, system_prompt=joined),
    )

    timer = Timer()
    attrs = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": settings.llm_provider,
        "gen_ai.request.model": settings.model,
    }
    stats = _CallStats(stall_s=_llm_stall_timeout_s(settings.model))
    observer = _call_observer.get()
    observed: dict[str, Any] | None = None
    if observer is not None:
        observer.call_opened()
    with traced_span("gen_ai.chat", attrs):
        try:
            text, tool_calls, usage = _generate_azure_foundry(
                settings,
                joined,
                messages,
                max_tokens=max_tokens,
                reasoning_max_tokens=reasoning_max_tokens,
                reasoning_effort=reasoning_effort,
                reasoning_effort_explicit=reasoning_effort_explicit,
                response_format=response_format,
                prompt_cache=prompt_cache,
                prompt_cache_key=prompt_cache_key,
                system_blocks=system_blocks,
                tools=tools,
                tool_choice=tool_choice,
                stats=stats,
                on_delta=on_delta,
                # The orchestrator says how long its wake has left and whether
                # its call budget covers a retry; other callers get the default.
                max_retries=int(meta.get("max_retries", LLM_MAX_RETRIES)),
                retry_window_s=(
                    float(meta["wake_seconds_left"])
                    if meta.get("wake_seconds_left") is not None
                    else None
                ),
            )
            observed = {**usage, "model": settings.model}
            record_llm_invoke(
                provider=settings.llm_provider,
                model=settings.model,
                system_prompt=joined,
                messages=messages,
                output=text
                or ", ".join(f"{call.name}({call.raw_arguments})" for call in tool_calls),
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                duration_ms=timer.ms(),
                cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
                cache_creation_tokens=int(usage.get("cache_creation_tokens") or 0),
                context_meta=meta or None,
            )
            _flag_served_model(settings.model, str(usage.get("model_served") or ""), meta)
            _notify_usage(
                on_usage,
                {
                    "provider": settings.llm_provider,
                    "model": settings.model,
                    "input_tokens": int(usage.get("input_tokens") or 0),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                    "reasoning_tokens": int(usage.get("reasoning_tokens") or 0),
                    "cache_read_tokens": int(usage.get("cache_read_tokens") or 0),
                    "cache_creation_tokens": int(usage.get("cache_creation_tokens") or 0),
                    "cache_miss_tokens": int(usage.get("cache_miss_tokens") or 0),
                    "cache_requested": bool(prompt_cache),
                    "cache_supported": _supports_prompt_cache(settings.model),
                    "response_id": str(usage.get("response_id") or ""),
                    "model_served": str(usage.get("model_served") or ""),
                    "duration_ms": timer.ms(),
                    "retries": int(usage.get("retries") or 0),
                    "retry_errors": list(usage.get("retry_errors") or []),
                    "prompt_cache_mode": str(usage.get("prompt_cache_mode") or ""),
                    "response_format_mode": str(usage.get("response_format_mode") or ""),
                },
            )
            return ToolStep(text=text, tool_calls=tool_calls)
        except Exception as exc:
            steered = isinstance(exc, StreamSteered)
            if steered:
                # A deliberate correction, not a provider failure: no error on
                # the span, no error string on the usage row. ``failure_kind``
                # still says what happened.
                stats.failure_kind = "steered"
            else:
                record_exception(exc)
            # A steered call was cancelled, so the provider never sent its
            # usage chunk, yet it billed what it had read and written.
            real_usage = exc.usage if steered else None
            if real_usage:
                input_est = int(real_usage.get("input_tokens") or 0)
                output_est = int(real_usage.get("output_tokens") or 0)
            else:
                input_est, output_est = (
                    _estimate_steered_tokens(
                        joined, messages, max(len(exc.partial_text), exc.streamed_chars)
                    )
                    if steered
                    else (0, 0)
                )
            cache_read_est = int((real_usage or {}).get("cache_read_tokens") or 0)
            cache_write_est = int((real_usage or {}).get("cache_creation_tokens") or 0)
            cache_estimated = False
            if steered and not real_usage and input_est:
                # No usage chunk, so no measured cache share: apply the lane's
                # last one, which the caller put in the call's context.
                cache_read_est = int(input_est * _cache_share_hint(meta))
                cache_estimated = cache_read_est > 0
            if input_est or output_est:
                observed = {
                    "model": settings.model,
                    "input_tokens": input_est,
                    "output_tokens": output_est,
                    "cache_read_tokens": cache_read_est,
                    "usage_estimated": not real_usage,
                }
            record_llm_invoke(
                provider=settings.llm_provider,
                model=settings.model,
                system_prompt=joined,
                messages=messages,
                output=exc.partial_text if steered else "",
                input_tokens=input_est,
                output_tokens=output_est,
                duration_ms=timer.ms(),
                error="" if steered else str(exc),
                cache_read_tokens=cache_read_est,
                cache_creation_tokens=cache_write_est,
                context_meta=meta or None,
            )
            _notify_usage(
                on_usage,
                {
                    "provider": settings.llm_provider,
                    "model": settings.model,
                    "input_tokens": input_est,
                    "output_tokens": output_est,
                    "usage_estimated": steered and not real_usage,
                    "cache_read_tokens": cache_read_est,
                    "cache_creation_tokens": cache_write_est,
                    "cache_estimated": cache_estimated,
                    "cache_miss_tokens": int((real_usage or {}).get("cache_miss_tokens") or 0),
                    "reasoning_tokens": int((real_usage or {}).get("reasoning_tokens") or 0),
                    "cache_requested": bool(prompt_cache),
                    "cache_supported": _supports_prompt_cache(settings.model),
                    "duration_ms": timer.ms(),
                    # Retries sent before the call failed were provider calls
                    # too; the orchestrator charges them to the wake budget.
                    "retries": len(stats.retries),
                    "retry_errors": list(stats.retries),
                    "failure_kind": stats.failure_kind,
                    "error": "" if steered else str(exc),
                },
            )
            raise
        finally:
            # Closed whatever the steps before it do: a call left open keeps the
            # turn's meter from ever going idle.
            try:
                _record_call_stats(stats)
            finally:
                if observer is not None:
                    observer.call_closed(observed)


def _usage(
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
) -> dict[str, Any]:
    return {
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "cache_read_tokens": int(cache_read_tokens or 0),
        "cache_creation_tokens": int(cache_creation_tokens or 0),
        "cache_miss_tokens": max(
            0, int(input_tokens or 0) - int(cache_read_tokens or 0)
        ),
    }


def _anthropic_system_arg(
    system_prompt: str,
    system_blocks: list[dict[str, Any]] | None,
) -> Any:
    if not system_blocks:
        return system_prompt
    blocks: list[dict[str, Any]] = []
    for block in system_blocks:
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        entry: dict[str, Any] = {"type": "text", "text": text}
        if block.get("cache"):
            entry["cache_control"] = {"type": "ephemeral"}
        blocks.append(entry)
    return blocks or system_prompt


_foundry_clients: dict[tuple[str, str], Any] = {}
_foundry_clients_lock = threading.Lock()


def _foundry_client_key(settings: Settings) -> tuple[str, str]:
    return (settings.azure_endpoint.rstrip("/"), settings.azure_api_key or "")


def _record_model_http_clocks(
    *, client_cached: bool, client_setup_ms: float, request_ms: float
) -> None:
    """Surface client-setup vs model-request time on the active ``gen_ai.chat`` span.

    Steady state is ``client_cached=True`` with setup≈0 — proof the httpx
    pool under the OpenAI client was reused. A cold client's first request
    pays TCP+TLS inside ``request_ms``; the flag is what separates that from
    a slow model. No-op when no span is active.
    """
    try:
        from core.telemetry import set_span_attrs
    except Exception:  # noqa: BLE001
        return
    set_span_attrs(
        {
            "gen_ai.client_cached": bool(client_cached),
            "gen_ai.client_setup_ms": round(client_setup_ms, 3),
            "gen_ai.request_ms": round(request_ms, 3),
        }
    )


def _foundry_client(settings: Settings):
    """OpenAI-compatible client against the shared Foundry ``/openai/v1`` endpoint.

    One base URL for every catalog model. Only ``model`` (the deployment
    name) changes per request.

    Cached per (endpoint, key). Rebuilding this per call threw away the
    underlying httpx connection pool every time, so every model call paid a
    fresh TCP+TLS handshake. ``OpenAI`` wraps ``httpx.Client``, which is
    thread-safe, so one instance is safe to share across the ``to_thread``
    workers that call generate/stream.
    """
    from openai import OpenAI

    key = _foundry_client_key(settings)
    base_url = key[0]
    client = _foundry_clients.get(key)
    if client is not None:
        return client
    with _foundry_clients_lock:
        # Re-check: another thread may have built it while we waited.
        client = _foundry_clients.get(key)
        if client is None:
            # Do not retry timeouts: a second identical wait doubles the wall
            # clock without recovering a hung Foundry completion, and masks the
            # configured per-attempt budget in LangSmith (30s×2 looked like 60s).
            client = OpenAI(
                base_url=base_url,
                api_key=settings.azure_api_key,
                max_retries=0,
            )
            _foundry_clients[key] = client
    return client


_CACHE_FIELD_ERRORS = (
    "prompt_cache_options",
    "prompt_cache_key",
    "prompt_cache_breakpoint",
    "x-session-affinity",
)


def _rejected_fields(client: Any) -> set[tuple[str, str]]:
    """Request fields this client's deployment has refused, by (model, field).

    Kept on the pooled client, so a refused field costs one extra request per
    process instead of one on every call.
    """
    rejected = getattr(client, "_conduence_rejected_fields", None)
    if rejected is None:
        rejected = set()
        try:
            setattr(client, "_conduence_rejected_fields", rejected)
        except AttributeError:
            pass
    return rejected


def _apply_rejected_fields(
    model: str, base_kwargs: dict[str, Any], rejected: set[tuple[str, str]]
) -> None:
    """Leave out what this model already refused before sending the request."""
    if (model, "reasoning_effort=minimal") in rejected and base_kwargs.get(
        "reasoning_effort"
    ) == "minimal":
        base_kwargs["reasoning_effort"] = "low"
    if (model, "reasoning_effort") in rejected:
        base_kwargs.pop("reasoning_effort", None)
    if (model, "prompt_cache") in rejected and (
        "prompt_cache_options" in base_kwargs or "prompt_cache_key" in base_kwargs
    ):
        _strip_openai_cache_fields(base_kwargs)
    if (model, "tools+reasoning_effort") in rejected and "tools" in base_kwargs:
        base_kwargs["reasoning_effort"] = "none"


def _refuses_tools_with_reasoning(error: str, base_kwargs: dict[str, Any]) -> bool:
    """gpt-6-sol on chat completions takes function tools only with
    reasoning_effort "none"; any other effort, or none sent, is refused."""
    return (
        "tools" in base_kwargs
        and "function tools" in error.lower()
        and "reasoning_effort" in error
        and base_kwargs.get("reasoning_effort") != "none"
    )


def _drop_rejected_field(
    model: str,
    base_kwargs: dict[str, Any],
    error: str,
    rejected: set[tuple[str, str]],
) -> bool:
    """After a refusal, drop the refused field and remember it. True when the
    request is worth sending again without it."""
    if _refuses_tools_with_reasoning(error, base_kwargs):
        # Only tool requests are refused. Filed as a plain reasoning_effort
        # refusal, it would strip the effort from every later call on the model.
        rejected.add((model, "tools+reasoning_effort"))
        base_kwargs["reasoning_effort"] = "none"
        return True
    if "reasoning_effort" in error and "reasoning_effort" in base_kwargs:
        if base_kwargs["reasoning_effort"] == "minimal":
            rejected.add((model, "reasoning_effort=minimal"))
            base_kwargs["reasoning_effort"] = "low"
        else:
            rejected.add((model, "reasoning_effort"))
            base_kwargs.pop("reasoning_effort", None)
        return True
    if any(token in error for token in _CACHE_FIELD_ERRORS) and (
        "prompt_cache_options" in base_kwargs or "prompt_cache_key" in base_kwargs
    ):
        # Remembered on the pooled client, so every later call this process
        # makes on the model goes out implicit. Say so: it is otherwise visible
        # only as cache reads that quietly stop.
        logger.warning(
            "prompt cache fields refused; explicit caching is off for model=%s "
            "for the rest of this process: %s",
            model,
            error[:300],
        )
        rejected.add((model, "prompt_cache"))
        _strip_openai_cache_fields(base_kwargs)
        return True
    return False


def _foundry_chat_kwargs(
    base_kwargs: dict[str, Any],
    token_kwargs: dict[str, int],
    *,
    stream: bool = False,
) -> dict[str, Any]:
    extras: dict[str, Any] = {}
    kwargs: dict[str, Any] = {
        "messages": base_kwargs["messages"],
        "model": base_kwargs["model"],
        **token_kwargs,
    }
    if "response_format" in base_kwargs:
        kwargs["response_format"] = base_kwargs["response_format"]
    if "reasoning_effort" in base_kwargs:
        kwargs["reasoning_effort"] = base_kwargs["reasoning_effort"]
    if "prompt_cache_key" in base_kwargs:
        kwargs["prompt_cache_key"] = base_kwargs["prompt_cache_key"]
    if "prompt_cache_options" in base_kwargs:
        extras["prompt_cache_options"] = base_kwargs["prompt_cache_options"]
    if extras:
        kwargs["extra_body"] = extras
    if "extra_headers" in base_kwargs:
        kwargs["extra_headers"] = dict(base_kwargs["extra_headers"])
    for key in ("tools", "tool_choice"):
        if key in base_kwargs:
            kwargs[key] = base_kwargs[key]
    if stream:
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}
    return kwargs


def _choice_text(choice: Any) -> str:
    message = getattr(choice, "message", None)
    content = getattr(message, "content", None) if message is not None else None
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or getattr(part, "text", "") or "")
            for part in content
        ).strip()
    return str(content or "").strip()


def _choice_tool_calls(choice: Any) -> tuple[ToolCall, ...]:
    message = getattr(choice, "message", None)
    calls: list[ToolCall] = []
    for raw in getattr(message, "tool_calls", None) or []:
        function = getattr(raw, "function", None)
        name = str(getattr(function, "name", "") or "").strip()
        if not name:
            continue
        raw_arguments = str(getattr(function, "arguments", "") or "{}")
        try:
            parsed = json.loads(raw_arguments)
        except ValueError:
            parsed = None
        calls.append(
            ToolCall(
                id=str(getattr(raw, "id", "") or ""),
                name=name,
                arguments=parsed if isinstance(parsed, dict) else {},
                raw_arguments=raw_arguments,
            )
        )
    return tuple(calls)


#: Retries per model call. A retry is sent only for a failure that resending
#: can fix -- a 5xx, a 429, or a connection that dropped before any response
#: byte (see ``_classify_failure``) -- and only while the caller's window
#: allows it (``retry_window_s``). A stall is never retried: resending a
#: request the provider went silent on doubled the wall clock (120s + 120s
#: killed every grok-4.6 wake). Every retry is reported in the usage record
#: so the caller's budget counts it.
LLM_MAX_RETRIES = 1
#: A retry needs at least this much of the caller's window left to be sent.
_MIN_RETRY_WINDOW_S = 10.0
#: The longest ``Retry-After`` honoured; past it the call fails instead.
_MAX_RETRY_AFTER_S = 20.0
_CONNECTION_RETRY_PAUSE_S = 1.0
_retry_sleep = time.sleep
_monotonic = time.monotonic


def _retry_after_s(exc: BaseException) -> float | None:
    """``retry-after-ms`` or ``Retry-After`` (seconds) from an HTTP error."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        raw = headers.get(name) if hasattr(headers, "get") else None
        if raw in (None, ""):
            continue
        try:
            return max(0.0, float(raw) * scale)
        except (TypeError, ValueError):
            continue
    return None


def _classify_failure(
    exc: BaseException, *, phase: str
) -> tuple[str, int | None, float | None]:
    """Name a failed model call and say whether resending it can help.

    Returns ``(kind, http_status, pause_s)``; ``pause_s`` is ``None`` when
    the call must not be resent. ``phase`` is ``"request"`` until response
    headers arrive and ``"stream"`` after; a stream that has started is
    never resent. A 2xx never reaches here.

    - 5xx: the provider failed -- resend.
    - 429: the provider is over capacity -- resend after its Retry-After.
    - any other 4xx, 408 and 409 included: our request is wrong -- fail.
    - no response at all (connect failed, a pooled connection closed before
      replying): the request never reached the model -- resend.
    - silence for the whole stall budget: the call stalled -- fail.
    """
    import httpx
    import openai

    if phase == "stream":
        if isinstance(exc, httpx.TimeoutException):
            return "stall", None, None
        if isinstance(exc, httpx.TransportError):
            return "stream_dropped", None, None
        if isinstance(exc, openai.APIError):
            return "stream_error", None, None
        return "unknown", None, None
    # APITimeoutError subclasses APIConnectionError, so it goes first.
    if isinstance(exc, openai.APITimeoutError):
        if isinstance(exc.__cause__, (httpx.ConnectTimeout, httpx.WriteTimeout)):
            return "connection", None, _CONNECTION_RETRY_PAUSE_S
        return "stall", None, None
    if isinstance(exc, openai.APIConnectionError):
        return "connection", None, _CONNECTION_RETRY_PAUSE_S
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        return "unknown", None, None
    if status == 429:
        after = _retry_after_s(exc)
        pause = 2.0 if after is None else after
        return "rate_limited", status, (pause if pause <= _MAX_RETRY_AFTER_S else None)
    if status >= 500:
        after = _retry_after_s(exc)
        return "server_5xx", status, min(1.0 if after is None else after, _MAX_RETRY_AFTER_S)
    if 400 <= status < 500:
        return "client_4xx", status, None
    return "unknown", status, None


@dataclass
class _CallStats:
    """What one model call's stream did, for its span and its usage record.

    Times are milliseconds from the start of the attempt that opened the
    stream, on ``_monotonic``.
    """

    stall_s: float
    headers_ms: float | None = None
    first_chunk_ms: float | None = None
    first_output_ms: float | None = None
    max_gap_ms: float = 0.0
    chunks: int = 0
    retries: list[str] = field(default_factory=list)
    failure_kind: str = ""
    http_status: int | None = None
    finish_reason: str = ""
    opened_at: float = 0.0
    last_at: float = 0.0

    def opened(self, attempt_started: float, now: float) -> None:
        self.opened_at = attempt_started
        self.last_at = now
        self.headers_ms = (now - attempt_started) * 1000.0
        self.failure_kind, self.http_status = "", None

    def chunk(self, now: float, *, output: bool) -> None:
        since = (now - self.opened_at) * 1000.0
        self.max_gap_ms = max(self.max_gap_ms, (now - self.last_at) * 1000.0)
        self.last_at = now
        self.chunks += 1
        if self.first_chunk_ms is None:
            self.first_chunk_ms = since
        if output and self.first_output_ms is None:
            self.first_output_ms = since

    def span_attrs(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "gen_ai.stall_timeout_s": self.stall_s,
            "gen_ai.stream.chunks": self.chunks,
            "gen_ai.stream.max_gap_ms": round(self.max_gap_ms, 3),
            "gen_ai.retries": len(self.retries),
        }
        for key, value in (
            ("gen_ai.stream.headers_ms", self.headers_ms),
            ("gen_ai.stream.first_chunk_ms", self.first_chunk_ms),
            ("gen_ai.stream.first_output_ms", self.first_output_ms),
        ):
            if value is not None:
                attrs[key] = round(value, 3)
        if self.finish_reason:
            attrs["gen_ai.finish_reason"] = self.finish_reason
        if self.failure_kind:
            attrs["gen_ai.failure_kind"] = self.failure_kind
        if self.http_status is not None:
            attrs["gen_ai.http_status"] = self.http_status
        return attrs


def _record_call_stats(stats: _CallStats) -> None:
    """Put one call's stream liveness on the active ``gen_ai.chat`` span."""
    try:
        from core.telemetry import set_span_attrs
    except Exception:  # noqa: BLE001
        return
    set_span_attrs(stats.span_attrs())


def _open_foundry_stream(
    client: Any,
    model: str,
    base_kwargs: dict[str, Any],
    token_kwargs: dict[str, int],
    *,
    stats: _CallStats,
    max_retries: int,
    retry_window_s: float | None,
) -> Any:
    """Send the request; return the stream once response headers arrive.

    The only place a model call is resent. A failure after this returns
    happens mid-stream and is never resent, so a stream that has started
    cannot be retried by construction.
    """
    rejected = _rejected_fields(client)
    _apply_rejected_fields(model, base_kwargs, rejected)
    window_started = _monotonic()
    while True:
        attempt_started = _monotonic()
        try:
            stream = client.chat.completions.create(
                **_foundry_chat_kwargs(base_kwargs, token_kwargs, stream=True),
                timeout=_foundry_timeout(stats.stall_s),
            )
        except Exception as exc:  # noqa: BLE001
            # A refused field is negotiated, not retried: the request changes.
            if _drop_rejected_field(model, base_kwargs, str(exc), rejected):
                continue
            kind, status, pause = _classify_failure(exc, phase="request")
            stats.failure_kind, stats.http_status = kind, status
            if kind == "stall":
                raise LLMCallStalled(
                    f"{model} sent no response for {stats.stall_s:.0f}s"
                ) from exc
            if pause is None or len(stats.retries) >= max(0, max_retries):
                raise
            if retry_window_s is not None:
                left = float(retry_window_s) - (_monotonic() - window_started) - pause
                if left < _MIN_RETRY_WINDOW_S:
                    raise
            stats.retries.append(type(exc).__name__)
            logger.warning(
                "model call retry %d model=%s after %s (%s, pause %.1fs)",
                len(stats.retries),
                model,
                type(exc).__name__,
                kind,
                pause,
            )
            if pause:
                _retry_sleep(pause)
            continue
        stats.opened(attempt_started, _monotonic())
        return stream


class _StreamAccumulator:
    """Folds streamed chunks back into the one completion a blocking call got.

    Reads every field with ``getattr`` so SDK chunks and test fakes look
    alike. Azure's first chunk carries only ``prompt_filter_results``
    (``choices=[]``, ``id=""``) and content-filter chunks may have no
    ``delta``; neither adds anything. The SDK's ``ChatCompletionStreamState``
    is not used: it raises on ``finish_reason="length"``, and a capped Shape
    or Discussion reply must keep its text as it did before streaming.
    """

    def __init__(self) -> None:
        self.id = ""
        # The model the provider says served the call. Azure's first chunk
        # (prompt filter results only) can carry an empty name, so keep the
        # first non-empty one.
        self.model = ""
        self.text: list[str] = []
        self.tool_calls: dict[int, dict[str, str]] = {}
        self.finish_reason = ""
        self.usage: Any = None

    def add(self, chunk: Any) -> tuple[str, bool]:
        """Fold one chunk in; return its text and whether it carried output."""
        if not self.id:
            self.id = str(getattr(chunk, "id", "") or "")
        if not self.model:
            self.model = str(getattr(chunk, "model", "") or "")
        usage = getattr(chunk, "usage", None)
        if usage is not None:
            self.usage = usage
        text = ""
        output = False
        for choice in getattr(chunk, "choices", None) or []:
            reason = getattr(choice, "finish_reason", None)
            if reason:
                self.finish_reason = str(reason)
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue
            content = getattr(delta, "content", None)
            if content:
                text += str(content)
                output = True
            # Some providers stream their reasoning; it is progress, not text.
            if getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None):
                output = True
            for position, part in enumerate(getattr(delta, "tool_calls", None) or []):
                index = getattr(part, "index", None)
                slot = self.tool_calls.setdefault(
                    index if isinstance(index, int) else position,
                    {"id": "", "name": "", "arguments": ""},
                )
                function = getattr(part, "function", None)
                # The id and name arrive once; arguments arrive in fragments.
                slot["id"] = slot["id"] or str(getattr(part, "id", "") or "")
                slot["name"] = slot["name"] or str(getattr(function, "name", "") or "")
                slot["arguments"] += str(getattr(function, "arguments", "") or "")
                output = True
        if text:
            self.text.append(text)
        return text, output

    def completion(self) -> Any:
        tool_calls = [
            SimpleNamespace(
                id=slot["id"],
                function=SimpleNamespace(name=slot["name"], arguments=slot["arguments"]),
            )
            for _index, slot in sorted(self.tool_calls.items())
        ]
        message = SimpleNamespace(content="".join(self.text), tool_calls=tool_calls)
        return SimpleNamespace(
            id=self.id,
            model=self.model,
            choices=[SimpleNamespace(message=message, finish_reason=self.finish_reason)],
            usage=self.usage,
        )


def _stream_chunks(
    stream: Any, model: str, folded: _StreamAccumulator, stats: _CallStats
) -> Iterator[str]:
    """Fold each chunk of an open stream into ``folded``; yield its text.

    httpx cuts the stream after ``stats.stall_s`` with no bytes. A stream
    that keeps delivering is cut only at ``LLM_CALL_CEILING_TIMEOUT_S``. The
    stream is always closed here, on the thread that reads it.
    """
    ceiling_s = _llm_call_ceiling_s()
    try:
        for chunk in stream:
            text, output = folded.add(chunk)
            now = _monotonic()
            stats.chunk(now, output=output)
            if now - stats.opened_at > ceiling_s:
                stats.failure_kind = "deadline"
                raise LLMCallCeilingExceeded(
                    f"{model} was still streaming after {ceiling_s:.0f}s"
                )
            if text:
                yield text
    except LLMCallCeilingExceeded:
        raise
    except Exception as exc:
        kind, status, _pause = _classify_failure(exc, phase="stream")
        stats.failure_kind, stats.http_status = kind, status
        if kind == "stall":
            raise LLMCallStalled(
                f"{model} went silent mid-stream for {stats.stall_s:.0f}s"
            ) from exc
        raise
    finally:
        stats.finish_reason = folded.finish_reason
        close = getattr(stream, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - the call's outcome is already decided
                pass


def _drain_stream(
    stream: Any,
    model: str,
    folded: _StreamAccumulator,
    stats: _CallStats,
    on_delta: DeltaCallback | None,
) -> None:
    """Read the stream to its end, showing each piece of text to ``on_delta``.

    ``StreamSteered`` from the callback cancels the call: the generator is
    closed here, which closes the stream on this thread. Anything else the
    callback raises drops it for the rest of the call.
    """
    chunks = _stream_chunks(stream, model, folded, stats)
    seen = ""
    watcher = on_delta
    try:
        for text in chunks:
            if watcher is None or not text:
                continue
            seen += text
            try:
                watcher(text, seen)
            except StreamSteered as steered:
                steered.streamed_chars = len(seen)
                raise
            except Exception:  # noqa: BLE001 - a watcher never breaks the reply
                logger.exception("stream watcher failed; dropped for this call")
                watcher = None
    finally:
        chunks.close()
    finish = getattr(watcher, "finish", None)
    if callable(finish):
        try:
            finish(seen)
        except StreamSteered as steered:
            steered.streamed_chars = len(seen)
            raise
        except Exception:  # noqa: BLE001
            logger.exception("stream watcher failed at the end of the stream")


def _folded_usage(folded: _StreamAccumulator, model: str) -> dict[str, Any] | None:
    """The provider's usage if the stream already delivered its usage chunk."""
    usage_obj = folded.usage
    if usage_obj is None:
        return None
    cache_read, cache_write = _openai_cache_usage(usage_obj)
    usage = _usage(
        getattr(usage_obj, "prompt_tokens", 0) or 0,
        _billable_output_tokens(model, usage_obj),
        cache_read,
        cache_write,
    )
    usage["reasoning_tokens"] = _reasoning_tokens(usage_obj)
    return usage


def _cache_share_hint(meta: dict[str, Any]) -> float:
    """The share of a prompt the caller expects to be cache hits, 0 to 1."""
    try:
        return min(1.0, max(0.0, float(meta.get("cache_share_hint") or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _estimate_steered_tokens(
    system_prompt: str, messages: list[dict[str, Any]], streamed_chars: int
) -> tuple[int, int]:
    """Rough (input, output) tokens a cancelled call cost: ~4 characters each.

    Hidden reasoning is not in ``streamed_chars``, so this is a floor.
    """
    sent = len(system_prompt) + sum(len(str(m.get("content") or "")) for m in messages)
    return max(1, sent // 4), max(0, streamed_chars // 4)


def _generate_azure_foundry(
    settings: Settings,
    system_prompt: str,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int | None = None,
    reasoning_max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    reasoning_effort_explicit: bool = False,
    response_format: dict[str, Any] | None = None,
    prompt_cache: bool = False,
    prompt_cache_key: str | None = None,
    system_blocks: list[dict[str, Any]] | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
    stats: _CallStats,
    on_delta: DeltaCallback | None = None,
    max_retries: int = LLM_MAX_RETRIES,
    retry_window_s: float | None = None,
) -> tuple[str, tuple[ToolCall, ...], dict[str, Any]]:
    """One model call, streamed so only a stall can time it out.

    A blocking request sends no bytes until the whole completion is done, so
    a fixed timeout could not tell a model still reasoning from a hung
    connection and cut both. Streamed, the call lives as long as bytes keep
    arriving; the result is folded back into the shape a blocking call had.
    """
    client_cached = _foundry_client_key(settings) in _foundry_clients
    setup_t0 = time.monotonic()
    client = _foundry_client(settings)
    client_setup_ms = (time.monotonic() - setup_t0) * 1000.0
    base_kwargs = _openai_base_kwargs(
        settings,
        system_prompt,
        messages,
        reasoning_effort=reasoning_effort,
        reasoning_effort_explicit=reasoning_effort_explicit,
        response_format=response_format,
        prompt_cache=prompt_cache,
        prompt_cache_key=prompt_cache_key,
        system_blocks=system_blocks,
    )
    if tools:
        base_kwargs["tools"] = tools
        if tool_choice:
            base_kwargs["tool_choice"] = tool_choice
    token_kwargs = _openai_token_limit_kwargs(
        settings.model,
        max_tokens=max_tokens,
        reasoning_max_tokens=reasoning_max_tokens,
    )
    # Time to response headers, retries included; the stream's own clocks
    # are on ``stats``.
    request_t0 = time.monotonic()
    stream = _open_foundry_stream(
        client,
        settings.model,
        base_kwargs,
        token_kwargs,
        stats=stats,
        max_retries=max_retries,
        retry_window_s=retry_window_s,
    )
    _record_model_http_clocks(
        client_cached=client_cached,
        client_setup_ms=client_setup_ms,
        request_ms=(time.monotonic() - request_t0) * 1000.0,
    )
    folded = _StreamAccumulator()
    try:
        _drain_stream(stream, settings.model, folded, stats, on_delta)
    except StreamSteered as steered:
        steered.usage = _folded_usage(folded, settings.model)
        raise
    response = folded.completion()
    choice = response.choices[0]
    content = _choice_text(choice)
    tool_calls = _choice_tool_calls(choice) if tools else ()
    if (
        not content
        and not tool_calls
        and getattr(choice, "finish_reason", None) == "length"
    ):
        raise RuntimeError(
            "Azure AI Foundry returned no text: the completion token budget "
            "was exhausted (likely by reasoning). Increase "
            "REASONING_MAX_COMPLETION_TOKENS or use a non-reasoning model."
        )
    usage_obj = getattr(response, "usage", None)
    cache_read, cache_write = _openai_cache_usage(usage_obj)
    usage = _usage(
        getattr(usage_obj, "prompt_tokens", 0) or 0,
        _billable_output_tokens(settings.model, usage_obj),
        cache_read,
        cache_write,
    )
    usage["reasoning_tokens"] = _reasoning_tokens(usage_obj)
    # A chat-completion id is audit metadata only. The endpoint has no
    # previous-response parameter, so it must never be treated as a portable
    # continuation handle between calls or providers.
    usage["response_id"] = str(getattr(response, "id", "") or "")
    # What the provider reports it ran. Compared with the requested deployment
    # by the caller; the request itself always names ``settings.model``.
    usage["model_served"] = str(getattr(response, "model", "") or "")
    # Each retry is a provider call: the caller adds these to its budget, and
    # the audit row shows them instead of one call that "took" twice as long.
    usage["retries"] = len(stats.retries)
    usage["retry_errors"] = list(stats.retries)
    # Read after the call: a refused field strips the request in place.
    usage["prompt_cache_mode"] = _prompt_cache_mode(base_kwargs)
    usage["response_format_mode"] = str((base_kwargs.get("response_format") or {}).get("type") or "")
    return content, tool_calls, usage


# Families that take max_completion_tokens, reasoning_effort and explicit
# cache mode. gpt-6 400s on max_tokens exactly like gpt-5 does.
_GPT_REASONING_FAMILIES = ("gpt-5", "gpt-6")


def _is_openai_reasoning_model(model: str) -> bool:
    """o-series and gpt-5+ use max_completion_tokens and spend reasoning tokens."""
    return model.startswith(("o1", "o3", "o4", *_GPT_REASONING_FAMILIES))


def _accepted_reasoning_effort(
    model: str, effort: str | None, *, explicit: bool = False
) -> str | None:
    """The ``reasoning_effort`` to send ``model``, or None to send none.

    Each family refuses a different value (checked 2026-10-29), and a refusal
    costs a rejected request before the retry settles, on every call:
    gpt-6 has no "minimal", grok has no "none". DeepSeek accepts every value,
    but any of them switches on thinking (6.5k-8.2k tokens, 80-120s a call),
    so callers' generic efforts are never forwarded to it. ``explicit`` is an
    agent operator's own choice of effort: DeepSeek gets that one, and the
    caller caps its thinking with ``reasoning_max_tokens``.
    """
    if not effort:
        return None
    m = str(model or "").strip().lower()
    if _is_openai_reasoning_model(m):
        return "low" if effort == "minimal" and m.startswith("gpt-6") else effort
    if m.startswith("grok-"):
        return "low" if effort == "none" else effort
    if explicit and m.startswith("deepseek"):
        return effort
    return None


def _reasoning_tokens(usage_obj: Any) -> int:
    """Hidden reasoning tokens from ``completion_tokens_details``, or 0."""
    details = getattr(usage_obj, "completion_tokens_details", None)
    if isinstance(details, dict):
        return int(details.get("reasoning_tokens") or 0)
    return int(getattr(details, "reasoning_tokens", 0) or 0)


def _billable_output_tokens(model: str, usage_obj: Any) -> int:
    """Output tokens the provider bills: the answer plus hidden reasoning.

    OpenAI and DeepSeek count reasoning inside ``completion_tokens``. xAI
    reports it only in ``completion_tokens_details`` (grok-4.7, 2026-10-29:
    completion_tokens=215 with 1,132 reasoning tokens), so the meter charged
    Grok for its visible answer alone.
    """
    completion = int(getattr(usage_obj, "completion_tokens", 0) or 0)
    if str(model or "").strip().lower().startswith("grok-"):
        completion += _reasoning_tokens(usage_obj)
    return completion


def _is_fireworks_model(model: str) -> bool:
    """Whether ``model`` is a Fireworks deployment on the shared Foundry endpoint."""
    return str(model or "").strip().lower().startswith("fw-")


def _is_foundry_reasoning_model(model: str) -> bool:
    """Models that spend hidden reasoning tokens and take max_completion_tokens."""
    m = model.strip().lower()
    return _is_openai_reasoning_model(m) or m.startswith(("deepseek", "fw-deepseek"))


def _supports_explicit_prompt_cache(model: str) -> bool:
    """gpt-5.6+ bills cache writes at 1.25x the input rate on every implicit-
    breakpoint miss. Explicit mode with no breakpoints turns caching off
    entirely (no writes, no reads, no premium). Pre-gpt-5.6 models reject
    this param outright, so only gate it on for the gpt-5 family and later."""
    return model.startswith(_GPT_REASONING_FAMILIES)


def _supports_prompt_cache(model: str) -> bool:
    """Whether this Foundry deployment has a documented cache-control path."""
    normalized = str(model or "").strip().lower()
    return _is_fireworks_model(normalized) or normalized.startswith(
        ("gpt-", "o1", "o3", "o4")
    )


def _openai_token_limit_kwargs(
    model: str,
    max_tokens: int | None = None,
    reasoning_max_tokens: int | None = None,
) -> dict[str, int]:
    """Pick the token-limit param + budget supported by this OpenAI model family."""
    # Reasoning models reject max_tokens and need headroom for hidden reasoning;
    # older chat models reject max_completion_tokens.
    if _is_foundry_reasoning_model(model) or model.startswith("gpt-4.1"):
        if _is_foundry_reasoning_model(model):
            budget = reasoning_max_tokens or max_tokens or REASONING_MAX_COMPLETION_TOKENS
        else:
            budget = max_tokens or MAX_TOKENS
        return {"max_completion_tokens": budget}
    return {"max_tokens": max_tokens or MAX_TOKENS}


def _openai_base_kwargs(
    settings: Settings,
    system_prompt: str,
    messages: list[dict[str, Any]],
    *,
    reasoning_effort: str | None,
    response_format: dict[str, Any] | None,
    prompt_cache: bool,
    prompt_cache_key: str | None = None,
    system_blocks: list[dict[str, Any]] | None = None,
    reasoning_effort_explicit: bool = False,
) -> dict[str, Any]:
    """Shared request kwargs for the blocking and streaming OpenAI paths.

    GPT-5 family: ``prompt_cache=False`` sends explicit mode with no
    breakpoints, which disables caching. ``prompt_cache=True`` with cache
    markers sends explicit mode plus those breakpoints and an optional key.
    ``prompt_cache=True`` without markers keeps implicit caching so callers
    that have not yet planted breakpoints are not broken in isolation.
    """
    with_breakpoints = _sends_explicit_breakpoints(
        settings.model, prompt_cache, system_blocks, messages
    )
    if with_breakpoints and _schema_travels_as_text(response_format):
        if not any(block.get("output_contract") for block in system_blocks or []):
            # After every breakpoint, so the cached prefix is untouched.
            system_blocks = [*(system_blocks or []), output_contract_block(response_format)]
        response_format = {"type": "json_object"}
    else:
        system_blocks = _without_output_contracts(system_blocks)
    system_message = _openai_system_message(
        system_prompt, system_blocks, with_breakpoints=with_breakpoints
    )
    full_messages = [
        system_message,
        *_openai_conversation_messages(messages, with_breakpoints=with_breakpoints),
    ]
    base_kwargs: dict[str, Any] = {"model": settings.model, "messages": full_messages}
    if response_format is not None:
        base_kwargs["response_format"] = response_format
    effort = _accepted_reasoning_effort(
        settings.model, reasoning_effort, explicit=reasoning_effort_explicit
    )
    if effort:
        base_kwargs["reasoning_effort"] = effort
    if _is_fireworks_model(settings.model):
        # Fireworks on Foundry caches matching prefixes automatically. Its
        # documented affinity controls are ordinary OpenAI-compatible request
        # metadata rather than GPT cache breakpoints, so never send the latter.
        if prompt_cache and prompt_cache_key:
            base_kwargs["prompt_cache_key"] = prompt_cache_key
            base_kwargs["extra_headers"] = {
                "x-session-affinity": prompt_cache_key,
            }
    elif _supports_explicit_prompt_cache(settings.model):
        if with_breakpoints:
            base_kwargs["prompt_cache_options"] = {"mode": "explicit"}
            if prompt_cache_key:
                base_kwargs["prompt_cache_key"] = prompt_cache_key
        elif not prompt_cache:
            base_kwargs["prompt_cache_options"] = {"mode": "explicit"}
        elif prompt_cache_key:
            base_kwargs["prompt_cache_key"] = prompt_cache_key
    return base_kwargs


# --------------------------------------------------------------------------
# Streaming
# --------------------------------------------------------------------------
# `generate_reply` blocks until the whole completion lands, which makes a
# Brainstorm turn feel like a 20-40s stall. `stream_reply` yields text deltas
# as the provider emits them so the caller can forward them over SSE. It is a
# *synchronous* generator on purpose: the SDK stream objects are sync, and the
# callers already run this inside a worker thread.


def _streamed_usage(
    model: str,
    usage: dict[str, int],
    system_prompt: str,
    messages: list[dict[str, Any]],
    chunks: list[str],
) -> dict[str, Any] | None:
    """A streamed call's usage; estimated when it was cut off before the
    provider sent it, and ``None`` when it failed before any text."""
    if int(usage.get("input_tokens") or 0) or int(usage.get("output_tokens") or 0):
        return {**usage, "model": model}
    if not chunks:
        return None
    input_est, output_est = _estimate_steered_tokens(
        system_prompt, messages, sum(len(chunk) for chunk in chunks)
    )
    return {
        "model": model,
        "input_tokens": input_est,
        "output_tokens": output_est,
        "usage_estimated": True,
    }


def stream_reply(
    settings: Settings,
    *,
    system_prompt: str = "",
    messages: list[dict[str, str]],
    max_tokens: int | None = None,
    reasoning_max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    system_blocks: list[dict[str, Any]] | None = None,
    append_utc: bool = True,
    context_meta: dict[str, Any] | None = None,
    prompt_cache: bool = False,
    prompt_cache_key: str | None = None,
) -> Iterator[str]:
    """Yield reply text deltas. Falls back to one whole-text chunk if unsupported.

    Telemetry is recorded once at completion with the assembled text, so a
    streamed turn shows up in traces exactly like a blocking one.
    """
    if not _sends_explicit_breakpoints(settings.model, prompt_cache, system_blocks, messages):
        system_blocks = _without_output_contracts(system_blocks)
    joined = _join_system_blocks(system_blocks, system_prompt)
    if append_utc:
        joined = append_utc_time_context(joined)

    from core.telemetry import (
        Timer,
        record_exception,
        record_llm_invoke,
        traced_span,
    )

    meta = dict(context_meta or {})
    prefix_hash = _static_prefix_hash(system_blocks)
    if prefix_hash and "static_prefix_hash" not in meta:
        meta["static_prefix_hash"] = prefix_hash
    if prompt_cache_key and "prompt_cache_key" not in meta:
        meta["prompt_cache_key"] = prompt_cache_key
    meta.setdefault(
        "content_block_count",
        _content_block_count(system_blocks, messages, system_prompt=joined),
    )
    meta.setdefault("streamed", True)

    timer = Timer()
    attrs = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": settings.llm_provider,
        "gen_ai.request.model": settings.model,
    }
    chunks: list[str] = []
    usage: dict[str, int] = _usage()
    stats = _CallStats(stall_s=_llm_stall_timeout_s(settings.model))
    observer = _call_observer.get()
    with traced_span("gen_ai.chat", attrs):
        stream = _stream_azure_foundry(
            settings,
            joined,
            messages,
            max_tokens=max_tokens,
            reasoning_max_tokens=reasoning_max_tokens,
            reasoning_effort=reasoning_effort,
            prompt_cache=prompt_cache,
            prompt_cache_key=prompt_cache_key,
            system_blocks=system_blocks,
            stats=stats,
        )
        if observer is not None:
            observer.call_opened()
        try:
            for delta, delta_usage in stream:
                if delta_usage:
                    usage = delta_usage
                if delta:
                    chunks.append(delta)
                    yield delta

            record_llm_invoke(
                provider=settings.llm_provider,
                model=settings.model,
                system_prompt=joined,
                messages=messages,
                output="".join(chunks),
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                duration_ms=timer.ms(),
                cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
                cache_creation_tokens=int(usage.get("cache_creation_tokens") or 0),
                context_meta=meta or None,
            )
        except Exception as exc:
            record_exception(exc)
            record_llm_invoke(
                provider=settings.llm_provider,
                model=settings.model,
                system_prompt=joined,
                messages=messages,
                output="".join(chunks),
                duration_ms=timer.ms(),
                error=str(exc),
                context_meta=meta or None,
            )
            raise
        finally:
            # A consumer that stops early (a closed Brainstorm socket) must
            # still release the provider stream, on this thread. The call is
            # closed on the meter whatever the steps before it do.
            try:
                stream.close()
                _record_call_stats(stats)
            finally:
                if observer is not None:
                    observer.call_closed(
                        _streamed_usage(settings.model, usage, joined, messages, chunks)
                    )


def _stream_azure_foundry(
    settings: Settings,
    system_prompt: str,
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None,
    reasoning_max_tokens: int | None,
    reasoning_effort: str | None,
    prompt_cache: bool,
    prompt_cache_key: str | None = None,
    system_blocks: list[dict[str, Any]] | None = None,
    stats: _CallStats,
) -> Iterator[tuple[str, dict[str, int] | None]]:
    client_cached = _foundry_client_key(settings) in _foundry_clients
    setup_t0 = time.monotonic()
    client = _foundry_client(settings)
    client_setup_ms = (time.monotonic() - setup_t0) * 1000.0
    base_kwargs = _openai_base_kwargs(
        settings,
        system_prompt,
        messages,
        reasoning_effort=reasoning_effort,
        response_format=None,
        prompt_cache=prompt_cache,
        prompt_cache_key=prompt_cache_key,
        system_blocks=system_blocks,
    )
    token_kwargs = _openai_token_limit_kwargs(
        settings.model,
        max_tokens=max_tokens,
        reasoning_max_tokens=reasoning_max_tokens,
    )
    # For a stream this covers handshake + time-to-first-response-headers,
    # not full-stream completion — the setup cost is what Budget B needs.
    request_t0 = time.monotonic()
    # Same stall budget and retry rules as a blocking call. Every retry
    # happens before the first delta reaches the caller.
    stream = _open_foundry_stream(
        client,
        settings.model,
        base_kwargs,
        token_kwargs,
        stats=stats,
        max_retries=LLM_MAX_RETRIES,
        retry_window_s=None,
    )
    _record_model_http_clocks(
        client_cached=client_cached,
        client_setup_ms=client_setup_ms,
        request_ms=(time.monotonic() - request_t0) * 1000.0,
    )
    folded = _StreamAccumulator()
    deltas = _stream_chunks(stream, settings.model, folded, stats)
    try:
        for delta in deltas:
            yield delta, None
    finally:
        deltas.close()
    usage_obj = folded.usage
    if usage_obj is not None:
        cache_read, cache_write = _openai_cache_usage(usage_obj)
        yield "", _usage(
            getattr(usage_obj, "prompt_tokens", 0) or 0,
            _billable_output_tokens(settings.model, usage_obj),
            cache_read,
            cache_write,
        )
