"""Blaxel / OpenTelemetry traceability for Conduence orchestrator workloads.

Import ``enable_traceability`` as early as possible in every Blaxel entrypoint
(unified MCP, trigger ingestion, orchestrator sandbox worker).

Safe when ``blaxel[telemetry]`` / OpenTelemetry is not installed (local/dev).
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager
from typing import Any, Callable, Iterator, Mapping, Sequence

logger = logging.getLogger(__name__)

_ENABLED = False
_LOCK = threading.Lock()


def _ensure_blaxel_otel_compat() -> bool:
    """Restore the type-only LogData name removed by OTel 1.39.

    Blaxel 0.3.0 imports this name in the same try block as its HTTP
    exporters.  On newer OTel versions that import failure makes the Blaxel
    span, metric, and log exporters inherit from ``object``.  The resulting
    exporters then fail with missing ``_session`` / ``_preferred_temporality``
    attributes.  Blaxel only uses LogData as an annotation, so an object alias
    is sufficient until its SDK removes the stale import.
    """
    try:
        from opentelemetry.sdk import _logs as sdk_logs

        if not hasattr(sdk_logs, "LogData"):
            sdk_logs.LogData = object
            return True
    except (ImportError, ModuleNotFoundError):
        pass
    return False


# Last-seen wall time per prompt-cache key. Providers have no purge API;
# a new fingerprint is a new key. This only measures reuse cadence.
_CACHE_LAST_SEEN: dict[str, float] = {}
_CACHE_LAST_SEEN_CAP = 4096

# Test seam for NewsLiquid latency histograms. Production leaves this None
# and records through OpenTelemetry when telemetry is enabled.
_histogram_sink: Callable[[str, int, dict[str, Any]], None] | None = None
_NEWSLIQUID_HISTOGRAMS: dict[str, Any] = {}
_NEWSLIQUID_HISTOGRAM_LOCK = threading.Lock()
_NEWSLIQUID_LATENCY_INSTRUMENTS: dict[str, str] = {
    "conduence.newsliquid.event_to_wake_start_ms": (
        "NewsLiquid declared event time to orchestrator wake start"
    ),
    "conduence.newsliquid.event_to_wake_accept_ms": (
        "NewsLiquid declared event time to sandbox /wake accept"
    ),
}

# Process-local counters (also mirrored onto active spans when possible).
_STATS: dict[str, int] = {
    "wake_received": 0,
    "wake_duplicate": 0,
    "wake_completed": 0,
    "wake_failed": 0,
    "events_received": 0,
    "llm_invokes": 0,
    "llm_cache_reads": 0,
    "llm_cache_writes": 0,
    "tool_calls": 0,
    "sandbox_provisions": 0,
    "sandbox_wakes": 0,
    "dispatch_retries": 0,
}

# Rough USD / 1M tokens. Override with CONDUENCE_LLM_PRICE_JSON:
# {"anthropic:claude-sonnet-4-6":{"input":3,"output":15}, ...}
_DEFAULT_PRICES_PER_M: dict[str, tuple[float, float]] = {
    "anthropic:claude-sonnet": (3.0, 15.0),
    "anthropic:claude-opus": (15.0, 75.0),
    "anthropic:claude-haiku": (0.80, 4.0),
    "openai:gpt-4o": (2.50, 10.0),
    "openai:gpt-4.1": (2.0, 8.0),
    "openai:gpt-5": (1.25, 10.0),
    "openai:o3": (2.0, 8.0),
    "gemini:gemini-2": (0.35, 1.05),
    "gemini:gemini-1.5": (0.35, 1.05),
}

# Provider cache multipliers against the uncached input rate.
# Anthropic bills input / cache_read / cache_creation as separate classes.
# OpenAI cached_tokens and cache_write_tokens are subsets of prompt_tokens.
_CACHE_READ_MULT = 0.10
_CACHE_WRITE_MULT = 1.25


def enable_traceability(*, service_name: str = "") -> bool:
    """Enable Blaxel automatic telemetry. Idempotent."""
    global _ENABLED
    if _ENABLED:
        return True
    if os.getenv("CONDUENCE_DISABLE_TELEMETRY", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }:
        return False
    try:
        compatibility_applied = _ensure_blaxel_otel_compat()
        import blaxel.telemetry  # noqa: F401

        _ENABLED = True
        name = service_name or os.getenv("BL_SERVICE_NAME") or "conduence"
        if service_name:
            os.environ.setdefault("BL_SERVICE_NAME", service_name)
            os.environ.setdefault("OTEL_SERVICE_NAME", service_name)
        logger.info(
            "blaxel telemetry enabled service=%s otel_compat=%s",
            name,
            compatibility_applied,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("blaxel telemetry unavailable: %s", exc)
        return False


def telemetry_enabled() -> bool:
    return _ENABLED


def _telemetry_disabled() -> bool:
    return os.getenv("CONDUENCE_DISABLE_TELEMETRY", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _langsmith_api_key() -> str:
    return (
        os.getenv("LANGSMITH_API_KEY") or os.getenv("LANGCHAIN_API_KEY") or ""
    ).strip()


def langsmith_enabled() -> bool:
    """True when a LangSmith key is set, telemetry is not disabled, and the SDK imports.

    Missing package or missing key is a silent no-op — same contract as
    ``enable_traceability`` for Blaxel OTel. Accepts ``LANGSMITH_API_KEY`` or
    the SDK's ``LANGCHAIN_API_KEY`` alias.
    """
    if _telemetry_disabled() or not _langsmith_api_key():
        return False
    try:
        import langsmith  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def _ls_project() -> str:
    return (
        os.getenv("LANGSMITH_PROJECT")
        or os.getenv("LANGCHAIN_PROJECT")
        or "conduence-orchestrator"
    )


def _ls_run_type(name: str) -> str:
    if name.startswith("gen_ai."):
        return "llm"
    if name.startswith("conduence.tool.") or name.startswith("conduence.zep."):
        return "tool"
    return "chain"


_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
_HEX_RE = re.compile(r"\b(?:0x)?[0-9a-fA-F]{64,}\b")


def _redact(text: str) -> str:
    """Scrub JWT-shaped strings, Bearer tokens, and long hex runs.

    Applied to every string that reaches LangSmith (prompts, completions,
    tool arguments/results). A known secret-shaped substring must never
    appear in the redacted output.
    """
    if not text:
        return text
    out = _JWT_RE.sub("[redacted-jwt]", text)
    out = _BEARER_RE.sub("Bearer [redacted]", out)
    out = _HEX_RE.sub("[redacted-hex]", out)
    return out


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact_value(item) for key, item in value.items()}
    return value


def _truncate_leaves(value: Any, *, limit: int) -> Any:
    if isinstance(value, str):
        return truncate(value, limit=limit)
    if isinstance(value, list):
        return [_truncate_leaves(item, limit=limit) for item in value]
    if isinstance(value, dict):
        return {str(key): _truncate_leaves(item, limit=limit) for key, item in value.items()}
    return value


#: Slack kept past ``limit`` before redacting, so a secret straddling the cut
#: is still whole when the patterns run (a JWT is well under this).
_REDACT_MARGIN = 4096


def _redact_then_truncate(value: Any, *, limit: int = 4000) -> Any:
    # Cut, redact, cut again. Redacting first ran the patterns over every
    # character of a ~230K-char prompt (~10 ms per model call, the largest
    # single CPU cost in a wake) to keep 4,000 of them.
    rough = _truncate_leaves(value, limit=limit + _REDACT_MARGIN)
    return _truncate_leaves(_redact_value(rough), limit=limit)


def _ls_safe_attrs(attrs: Mapping[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in _stringify_attrs(attrs).items():
        if isinstance(value, str):
            out[key] = truncate(_redact(value), limit=1500)
        else:
            out[key] = value
    return out


def _current_ls_run() -> Any:
    """Current LangSmith run tree, or None when disabled / no active parent."""
    if not langsmith_enabled():
        return None
    try:
        from langsmith.run_helpers import get_current_run_tree

        return get_current_run_tree()
    except Exception:  # noqa: BLE001
        return None


def _ls_root_run(run: Any) -> Any:
    current = run
    seen: set[int] = set()
    while current is not None:
        ident = id(current)
        if ident in seen:
            break
        seen.add(ident)
        parent = getattr(current, "parent_run", None)
        if parent is None:
            return current
        current = parent
    return run


def _ls_iter_runs() -> Iterator[Any]:
    """Current LangSmith run plus its root ancestor (if different)."""
    run = _current_ls_run()
    if run is None:
        return
    yield run
    root = _ls_root_run(run)
    if root is not None and root is not run:
        yield root


def _ls_write_metadata(run: Any, attrs: Mapping[str, Any]) -> None:
    if not attrs:
        return
    payload = dict(attrs)
    try:
        adder = getattr(run, "add_metadata", None)
        if callable(adder):
            adder(payload)
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        meta = getattr(run, "metadata", None)
        if isinstance(meta, dict):
            meta.update(payload)
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        extra = getattr(run, "extra", None)
        if extra is None:
            extra = {}
            run.extra = extra
        extra.setdefault("metadata", {}).update(payload)
    except Exception:  # noqa: BLE001
        pass


def _ls_mark_error(run: Any, message: str) -> None:
    try:
        run.error = message
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def _ls_child_run(
    name: str,
    attributes: Mapping[str, Any] | None = None,
) -> Iterator[Any]:
    """Open a nested LangSmith run only when a parent wake trace is already active."""
    parent = _current_ls_run()
    if parent is None:
        yield None
        return
    try:
        from langsmith.run_helpers import trace as ls_trace

        ctx = ls_trace(
            name=name,
            run_type=_ls_run_type(name),
            metadata=_ls_safe_attrs(attributes),
            parent=parent,
            project_name=_ls_project(),
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("langsmith child span skipped: %s", exc)
        yield None
        return
    stack = ExitStack()
    try:
        run = stack.enter_context(ctx)
    except Exception as exc:  # noqa: BLE001
        logger.debug("langsmith child span skipped: %s", exc)
        yield None
        return
    with stack:
        yield run


@asynccontextmanager
async def ls_trace_root(
    name: str = "orchestrator.wake",
    metadata: Mapping[str, Any] | None = None,
    inputs: Mapping[str, Any] | None = None,
    tags: Sequence[str] | None = None,
):
    """Open the LangSmith root run for one orchestrator wake.

    Inputs and tags are deliberately redacted and bounded before export.  A
    caller can provide ``thread_id`` in ``metadata`` to group every wake for
    one agent in LangSmith's Threads view.
    """
    if not langsmith_enabled():
        yield None
        return
    try:
        from langsmith.run_helpers import trace as ls_trace

        ctx = ls_trace(
            name=name,
            run_type="chain",
            metadata=_ls_safe_attrs(metadata),
            inputs=_redact_then_truncate(dict(inputs or {}), limit=4000),
            tags=[_redact(str(tag))[:256] for tag in (tags or []) if str(tag)],
            project_name=_ls_project(),
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("langsmith root trace unavailable: %s", exc)
        yield None
        return
    stack = ExitStack()
    try:
        run = stack.enter_context(ctx)
    except Exception as exc:  # noqa: BLE001
        logger.debug("langsmith root trace unavailable: %s", exc)
        yield None
        return
    with stack:
        yield run


def set_ls_outputs(run: Any, outputs: Mapping[str, Any] | None) -> None:
    """Attach bounded, redacted output to an already-open LangSmith run.

    ``RunTree.end`` queues the output for the context manager's final patch;
    the attribute fallback keeps tracing a strict no-op with lightweight test
    doubles or older SDKs.
    """
    if run is None:
        return
    payload = _redact_then_truncate(dict(outputs or {}), limit=4000)
    try:
        end = getattr(run, "end", None)
        if callable(end):
            end(outputs=payload)
        else:
            run.outputs = payload
    except Exception:  # noqa: BLE001
        pass


def agent_trace_attrs(
    *,
    agent_id: str = "",
    user_id: str = "",
    event_id: str = "",
    sandbox_name: str = "",
    kind: str = "",
    source: str = "",
) -> dict[str, str]:
    """Correlation attributes for logs / OTel spans."""
    attrs: dict[str, str] = {}
    if agent_id:
        attrs["conduence.agent_id"] = agent_id
    if user_id:
        attrs["conduence.user_id"] = user_id
    if event_id:
        attrs["conduence.event_id"] = event_id
    if sandbox_name:
        attrs["conduence.sandbox_name"] = sandbox_name
    if kind:
        attrs["conduence.event_kind"] = kind
    if source:
        attrs["conduence.event_source"] = source
    return attrs


def truncate(value: Any, *, limit: int = 2000) -> str:
    """Safe string truncation for span attributes (avoid huge payloads / secrets)."""
    try:
        if value is None:
            text = ""
        elif isinstance(value, str):
            text = value
        else:
            text = json.dumps(value, default=str, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        text = str(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 12)] + "…[truncated]"


def get_trace_stats() -> dict[str, int]:
    with _LOCK:
        return dict(_STATS)


def incr(stat: str, amount: int = 1) -> int:
    with _LOCK:
        _STATS[stat] = int(_STATS.get(stat, 0)) + amount
        return _STATS[stat]


def _stringify_attrs(attrs: Mapping[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not attrs:
        return out
    for key, value in attrs.items():
        if value is None:
            continue
        if isinstance(value, (bool, int, float, str)):
            out[str(key)] = value
        else:
            out[str(key)] = truncate(value, limit=1500)
    return out


def _get_tracer():
    try:
        from opentelemetry import trace

        return trace.get_tracer("conduence.orchestrator")
    except Exception:  # noqa: BLE001
        return None


def _current_span():
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if span is not None and span.is_recording():
            return span
    except Exception:  # noqa: BLE001
        pass
    return None


def set_span_attrs(attrs: Mapping[str, Any] | None) -> None:
    payload = _stringify_attrs(attrs)
    span = _current_span()
    if span is not None:
        for key, value in payload.items():
            try:
                span.set_attribute(key, value)
            except Exception:  # noqa: BLE001
                pass
    ls_payload = _ls_safe_attrs(payload)
    for run in _ls_iter_runs():
        _ls_write_metadata(run, ls_payload)


def record_exception(exc: BaseException) -> None:
    span = _current_span()
    message = str(exc)[:500]
    if span is not None:
        try:
            span.record_exception(exc)
            from opentelemetry.trace import Status, StatusCode

            span.set_status(Status(StatusCode.ERROR, message))
        except Exception:  # noqa: BLE001
            try:
                span.set_attribute("error", True)
                span.set_attribute("error.message", message)
            except Exception:  # noqa: BLE001
                pass
    for run in _ls_iter_runs():
        _ls_mark_error(run, message)


@contextmanager
def traced_span(
    name: str,
    attributes: Mapping[str, Any] | None = None,
) -> Iterator[Any]:
    """Sync span; no-ops cleanly when OTel is unavailable.

    When a LangSmith parent run is already in context (a wake's
    ``ls_trace_root``), also opens a nested LangSmith child. With no parent,
    LangSmith is a no-op so dispatcher / sandbox spans stay out of the
    LangSmith project.
    """
    tracer = _get_tracer()
    attrs = _stringify_attrs(attributes)
    with _ls_child_run(name, attrs):
        if tracer is None:
            yield None
            return
        with tracer.start_as_current_span(name, attributes=attrs) as span:
            yield span


@asynccontextmanager
async def traced_span_async(
    name: str,
    attributes: Mapping[str, Any] | None = None,
):
    """Async-friendly span wrapper (same as sync; OTel spans are sync)."""
    with traced_span(name, attributes) as span:
        yield span


def _note_cache_key(cache_key: str) -> float | None:
    """Record last-seen time for ``cache_key``; return seconds since prior use."""
    key = str(cache_key or "").strip()
    if not key:
        return None
    now = time.time()
    with _LOCK:
        previous = _CACHE_LAST_SEEN.get(key)
        if len(_CACHE_LAST_SEEN) >= _CACHE_LAST_SEEN_CAP and key not in _CACHE_LAST_SEEN:
            oldest = next(iter(_CACHE_LAST_SEEN), None)
            if oldest is not None:
                _CACHE_LAST_SEEN.pop(oldest, None)
        _CACHE_LAST_SEEN[key] = now
    if previous is None:
        return None
    return max(0.0, now - previous)


def estimate_llm_cost_usd(
    *,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
) -> float | None:
    """Best-effort USD estimate from token counts. Not a billing invoice.

    Anthropic: ``input_tokens`` is the uncached class; cache read/write are
    billed separately. OpenAI: ``cached_tokens`` and ``cache_write_tokens``
    are subsets of ``prompt_tokens`` — do not add them on top.
    """
    reads = max(0, int(cache_read_tokens or 0))
    writes = max(0, int(cache_creation_tokens or 0))
    prompt = max(0, int(input_tokens or 0))
    completion = max(0, int(output_tokens or 0))
    if prompt <= 0 and completion <= 0 and reads <= 0 and writes <= 0:
        return None
    provider_l = (provider or "").strip().lower()
    model_l = (model or "").strip().lower()
    prices = dict(_DEFAULT_PRICES_PER_M)
    raw = (os.getenv("CONDUENCE_LLM_PRICE_JSON") or "").strip()
    if raw:
        try:
            override = json.loads(raw)
            if isinstance(override, dict):
                for key, val in override.items():
                    if isinstance(val, dict):
                        prices[str(key).lower()] = (
                            float(val.get("input") or 0),
                            float(val.get("output") or 0),
                        )
        except Exception:  # noqa: BLE001
            pass

    key = f"{provider_l}:{model_l}"
    pair = prices.get(key)
    if pair is None:
        for prefix, candidate in prices.items():
            p, _, m = prefix.partition(":")
            if p == provider_l and m and m in model_l:
                pair = candidate
                break
    if pair is None:
        # Conservative unknown-model fallback so charge is never blank when tokens exist.
        pair = (5.0, 15.0)
    inp_rate, out_rate = pair
    if provider_l == "openai":
        uncached = max(0, prompt - reads - writes)
    else:
        uncached = prompt
    usd = (
        (uncached / 1_000_000.0) * inp_rate
        + (reads / 1_000_000.0) * inp_rate * _CACHE_READ_MULT
        + (writes / 1_000_000.0) * inp_rate * _CACHE_WRITE_MULT
        + (completion / 1_000_000.0) * out_rate
    )
    return round(usd, 8)


def record_llm_invoke(
    *,
    provider: str,
    model: str,
    system_prompt: str = "",
    messages: list[dict[str, str]] | None = None,
    output: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    duration_ms: float = 0.0,
    error: str = "",
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    research_static_version: str = "",
    context_meta: dict[str, Any] | None = None,
) -> None:
    """Attach GenAI-style attributes to the current LLM span."""
    incr("llm_invokes")
    total = int(input_tokens or 0) + int(output_tokens or 0)
    cost = estimate_llm_cost_usd(
        provider=provider,
        model=model,
        input_tokens=int(input_tokens or 0),
        output_tokens=int(output_tokens or 0),
        cache_read_tokens=int(cache_read_tokens or 0),
        cache_creation_tokens=int(cache_creation_tokens or 0),
    )
    msg_list = messages or []
    estimated_chars = len(system_prompt or "") + sum(
        len(str(m.get("content") or "")) for m in msg_list
    )
    attrs: dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": provider,
        "gen_ai.request.model": model,
        # LangSmith uses these canonical keys, rather than the OTel GenAI
        # attributes above, to map token usage to a model price entry.
        "ls_provider": provider,
        "ls_model_name": model,
        "gen_ai.usage.input_tokens": int(input_tokens or 0),
        "gen_ai.usage.output_tokens": int(output_tokens or 0),
        "gen_ai.usage.total_tokens": total,
        "conduence.llm.duration_ms": round(duration_ms, 3),
        "conduence.llm.estimated_input_chars": estimated_chars,
        "conduence.llm.estimated_input_tokens": max(0, (estimated_chars + 3) // 4),
        "conduence.llm.message_count": len(msg_list),
        "conduence.llm.input": truncate(
            {"system": system_prompt, "messages": msg_list},
            limit=4000,
        ),
        "conduence.llm.output": truncate(output, limit=4000),
    }
    if cache_read_tokens:
        attrs["gen_ai.usage.cache_read_input_tokens"] = int(cache_read_tokens)
        incr("llm_cache_reads")
    if cache_creation_tokens:
        attrs["gen_ai.usage.cache_creation_input_tokens"] = int(cache_creation_tokens)
        incr("llm_cache_writes")
    if research_static_version:
        attrs["conduence.research.static_version"] = research_static_version
    if context_meta:
        loop_step = str(context_meta.get("loop_step") or "").strip()
        if loop_step:
            attrs["conduence.llm.loop_step"] = loop_step[:64]
        if context_meta.get("loop_round") is not None:
            attrs["conduence.llm.loop_round"] = int(context_meta["loop_round"])
        cache_key = str(context_meta.get("prompt_cache_key") or "").strip()
        if cache_key:
            attrs["conduence.llm.prompt_cache_key"] = cache_key[:128]
            gap = _note_cache_key(cache_key)
            if gap is not None:
                attrs["conduence.llm.cache_gap_s"] = round(gap, 3)
        if context_meta.get("static_prefix_hash"):
            attrs["conduence.llm.static_prefix_hash"] = str(
                context_meta["static_prefix_hash"]
            )[:64]
        if context_meta.get("content_block_count") is not None:
            attrs["conduence.llm.content_block_count"] = int(
                context_meta["content_block_count"]
            )
        if context_meta.get("history_window"):
            attrs["conduence.llm.history_window"] = str(
                context_meta["history_window"]
            )[:32]
        if context_meta.get("dropped_history_messages") is not None:
            attrs["conduence.llm.dropped_history_messages"] = int(
                context_meta["dropped_history_messages"]
            )
        if context_meta.get("truncation_reason"):
            attrs["conduence.llm.truncation_reason"] = str(
                context_meta["truncation_reason"]
            )[:200]
        if context_meta.get("retained_message_count") is not None:
            attrs["conduence.llm.retained_message_count"] = int(
                context_meta["retained_message_count"]
            )
        if context_meta.get("dropped_observation_rounds") is not None:
            attrs["conduence.llm.dropped_observation_rounds"] = int(
                context_meta["dropped_observation_rounds"]
            )
        if context_meta.get("selected_graph_count") is not None:
            attrs["conduence.llm.selected_graph_count"] = int(
                context_meta["selected_graph_count"]
            )
    if cost is not None:
        attrs["conduence.llm.cost_usd_estimate"] = cost
    if error:
        attrs["error"] = True
        attrs["error.message"] = truncate(error, limit=500)
    set_span_attrs(attrs)
    _ls_record_llm_io(
        system_prompt=system_prompt,
        messages=msg_list,
        output=output,
        input_tokens=int(input_tokens or 0),
        output_tokens=int(output_tokens or 0),
        total_tokens=total,
        cache_read_tokens=int(cache_read_tokens or 0),
        cache_creation_tokens=int(cache_creation_tokens or 0),
        cost=cost,
        error=error,
    )


def record_tool_call(
    *,
    tool: str,
    success: bool,
    duration_ms: float,
    arguments: Any = None,
    error: str = "",
    transport: str = "",
    agent_id: str = "",
) -> None:
    incr("tool_calls")
    attrs: dict[str, Any] = {
        "conduence.tool.name": tool,
        "conduence.tool.success": bool(success),
        "conduence.tool.duration_ms": round(duration_ms, 3),
    }
    if transport:
        attrs["conduence.tool.transport"] = transport
    if agent_id:
        attrs["conduence.agent_id"] = agent_id
    if arguments is not None:
        attrs["conduence.tool.arguments"] = truncate(arguments, limit=1500)
    if error:
        attrs["error"] = True
        attrs["error.message"] = truncate(error, limit=500)
    set_span_attrs(attrs)
    _ls_record_tool_io(arguments=arguments, success=bool(success), error=error)


def _ls_record_llm_io(
    *,
    system_prompt: str,
    messages: list[dict[str, str]],
    output: str,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    cost: float | None,
    error: str,
) -> None:
    run = _current_ls_run()
    if run is None:
        return
    try:
        inputs = _redact_then_truncate(
            {"system": system_prompt or "", "messages": messages},
            limit=4000,
        )
        outputs = {"output": truncate(_redact(output or ""), limit=4000)}
        usage: dict[str, Any] = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
        }
        details: dict[str, int] = {}
        if cache_read_tokens:
            details["cache_read"] = cache_read_tokens
        if cache_creation_tokens:
            details["cache_creation"] = cache_creation_tokens
        if details:
            usage["input_token_details"] = details
        if cost is not None:
            # This is our explicitly-labelled best-effort estimate. Sending it
            # in canonical usage metadata makes the LangSmith Cost column work
            # even for a deployment-specific model absent from its price table.
            usage["total_cost"] = cost
        try:
            setter = getattr(run, "set", None)
            if callable(setter):
                setter(inputs=inputs, outputs=outputs, usage_metadata=usage)
            else:
                run.inputs = inputs
                run.outputs = outputs
                run.usage_metadata = usage
        except Exception:  # noqa: BLE001
            run.inputs = inputs
            run.outputs = outputs
            try:
                run.usage_metadata = usage
            except Exception:  # noqa: BLE001
                pass
        meta: dict[str, Any] = {"usage_metadata": usage}
        if cost is not None:
            meta["cost_usd_estimate"] = cost
        _ls_write_metadata(run, meta)
        if error:
            _ls_mark_error(run, truncate(_redact(error), limit=500))
    except Exception:  # noqa: BLE001
        pass


def _ls_record_tool_io(*, arguments: Any, success: bool, error: str) -> None:
    run = _current_ls_run()
    if run is None:
        return
    try:
        run.inputs = {"arguments": _redact_then_truncate(arguments, limit=1500)}
        preview = truncate(_redact(error), limit=500) if error else ""
        run.outputs = {"success": bool(success), "result_preview": preview}
        if not success:
            _ls_mark_error(run, preview or "tool call failed")
    except Exception:  # noqa: BLE001
        pass


class Timer:
    """Simple perf timer for span attributes."""

    __slots__ = ("_start",)

    def __init__(self) -> None:
        self._start = time.perf_counter()

    def ms(self) -> float:
        return (time.perf_counter() - self._start) * 1000.0


def _newsliquid_histogram(name: str) -> Any | None:
    """Lazy-create an OTel histogram. None when telemetry/OTel is unavailable."""
    if name not in _NEWSLIQUID_LATENCY_INSTRUMENTS or not telemetry_enabled():
        return None
    with _NEWSLIQUID_HISTOGRAM_LOCK:
        cached = _NEWSLIQUID_HISTOGRAMS.get(name)
        if cached is not None:
            return cached
        try:
            from opentelemetry import metrics

            meter = metrics.get_meter("conduence.newsliquid")
            hist = meter.create_histogram(
                name,
                unit="ms",
                description=_NEWSLIQUID_LATENCY_INSTRUMENTS[name],
            )
        except Exception:  # noqa: BLE001
            return None
        _NEWSLIQUID_HISTOGRAMS[name] = hist
        return hist


def record_newsliquid_latency_ms(
    name: str,
    value_ms: int | float,
    *,
    source: str = "",
    wake_role: str = "",
    service: str = "",
    event_time_valid: bool = True,
) -> None:
    """Record a NewsLiquid event-to-wake latency sample.

    No-ops when telemetry is off and no test recorder is installed. Only
    low-cardinality dimensions are attached: ``source``, ``wake_role``,
    ``service``, ``event_time_valid``.
    """
    if name not in _NEWSLIQUID_LATENCY_INSTRUMENTS:
        return
    try:
        numeric = float(value_ms)
    except (TypeError, ValueError):
        return
    if not math.isfinite(numeric):
        return
    sample = int(numeric)
    service_name = (
        str(service or "").strip()
        or os.getenv("OTEL_SERVICE_NAME")
        or os.getenv("BL_SERVICE_NAME")
        or ""
    )
    attrs: dict[str, Any] = {
        "source": str(source or ""),
        "wake_role": str(wake_role or ""),
        "service": str(service_name),
        "event_time_valid": bool(event_time_valid),
    }
    sink = _histogram_sink
    if sink is not None:
        try:
            sink(name, sample, attrs)
        except Exception:  # noqa: BLE001
            pass
        return
    hist = _newsliquid_histogram(name)
    if hist is None:
        return
    try:
        hist.record(sample, attrs)
    except Exception:  # noqa: BLE001
        pass
