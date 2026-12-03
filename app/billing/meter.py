"""Reserve/finalize CP metering for paid platform usage."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from billing.cp_wallet import (
    InsufficientCpError,
    apply_debit,
    finalize_reservation,
    release_reservation,
    reserve,
)
from billing.rates import (
    INCOMING_EVENT_MILLICP,
    is_unbilled_tool,
    millicp_for_tokens,
    millicp_for_voice_seconds,
    millicp_for_pool_slot_seconds,
    MILLICP_PER_CP,
    price_for_mcp_memory_seconds,
    price_for_pool_slot_seconds,
    RATE_CARD_VERSION,
    SANDBOX_BASE_MEMORY_MB,
    tool_provider_price,
    units_payload,
)
from billing.store import get_cp_store
from core.telemetry import incr

logger = logging.getLogger(__name__)

_cp_context: ContextVar[dict[str, str] | None] = ContextVar(
    "cp_meter_context", default=None
)

CHAT_RESERVE_MILLICP = 5_000


def _ledger_price_metadata(millicp: int) -> dict[str, float | int]:
    """Expose the final token debit at raw CP and micro-CP precision."""
    raw_cp = max(0, int(millicp)) / MILLICP_PER_CP
    return {
        "raw_cp": raw_cp,
        "raw_usd": raw_cp * 0.005,
        "microcp": max(0, int(millicp)) * 1_000,
    }


def _enforced() -> bool:
    from billing.service import is_billing_enforced

    return is_billing_enforced()


@contextmanager
def cp_context(
    *,
    user_id: str,
    agent_id: str = "",
    surface: str = "",
    run_id: str = "",
    reserved: bool = False,
) -> Iterator[None]:
    token = _cp_context.set(
        {
            "user_id": str(user_id or ""),
            "agent_id": str(agent_id or ""),
            "surface": str(surface or ""),
            "run_id": str(run_id or ""),
            "reserved": "1" if reserved else "",
        }
    )
    try:
        yield
    finally:
        _cp_context.reset(token)


def current_cp_context() -> dict[str, str]:
    return dict(_cp_context.get() or {})


def _after_debit(user_id: str, available_millicp: int) -> None:
    try:
        from billing.service import maybe_pause_for_balance, schedule_lifecycle_jobs

        maybe_pause_for_balance(user_id, available_millicp)
        schedule_lifecycle_jobs(user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("post-debit pause evaluation failed user=%s: %s", user_id, exc)


def _charge(
    *,
    user_id: str,
    millicp: int,
    meter_key: str,
    idempotency_key: str,
    agent_id: str = "",
    units: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    allow_negative: bool = False,
) -> None:
    if not user_id:
        return
    store = get_cp_store()
    if store is None:
        return
    enforce = _enforced()
    try:
        wallet, row, inserted = apply_debit(
            store,
            user_id=user_id,
            millicp=int(millicp),
            meter_key=meter_key,
            idempotency_key=idempotency_key,
            agent_id=agent_id,
            units=units,
            metadata={**(metadata or {}), "rate_card_version": RATE_CARD_VERSION},
            # Neither flag gates a debit any more: apply_debit posts the true
            # cost and clamps the wallet at zero either way, and the spend
            # stops at the floor before work starts (reserve, can_run_agent).
            # ``allow_negative`` survives because cp_finalize still reads it.
            #
            # ``enforce`` stays wired to the flag on purpose. The SQL twin in
            # the init schema no longer refuses a debit, but an environment
            # still running the older function would raise into a live wake if
            # we hardcoded True. Do not hardcode this True.
            allow_negative=allow_negative,
            enforce=enforce and millicp > 0,
        )
    except InsufficientCpError:
        raise
    except Exception as exc:  # noqa: BLE001
        # Deliberately fail open: a CP-store outage must not kill an in-flight
        # wake. But failing open silently is unmetered usage, so this is a
        # counter as well as a log line — ``cp_debit_failed`` climbing is the
        # alert seam. The idempotency key is stable and unique, so replaying
        # this debit later is safe by construction.
        incr("cp_debit_failed")
        logger.warning("CP debit failed user=%s meter=%s: %s", user_id, meter_key, exc)
        return
    if inserted:
        # A clamped debit is revenue we chose not to collect. Writing it off
        # silently would make the wallet invariant look free, so it gets the
        # same counter-plus-log treatment as a dropped debit above.
        row_metadata = (row or {}).get("metadata")
        if not isinstance(row_metadata, dict):
            row_metadata = {}
        uncollected = int(row_metadata.get("uncollected_millicp") or 0)
        if uncollected > 0:
            incr("cp_uncollected_millicp")
            logger.warning(
                "CP write-off user=%s meter=%s uncollected_millicp=%s",
                user_id,
                meter_key,
                uncollected,
            )
    # Evaluated on a duplicate too: a replayed debit still reports a wallet
    # that may be under the floor, and the pause is idempotent.
    _after_debit(user_id, wallet.available_millicp)


def pause_after_durable_debit(user_id: str) -> None:
    """Follow-up profile read after a durable RPC debit; pause at <= 0 millicp.

    This is the load-bearing floor that replaced per-wake ``can_run_agent``
    reads on the dispatcher path.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return
    store = get_cp_store()
    if store is None:
        return
    available: int | None = None
    reader = getattr(store, "get_profile_balance", None)
    if callable(reader):
        try:
            balance = reader(uid)
            if isinstance(balance, dict) and "available_millicp" in balance:
                available = int(balance["available_millicp"] or 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("profile CP follow-up failed user=%s: %s", uid, exc)
    if available is None:
        getter = getattr(store, "get_wallet", None)
        if callable(getter):
            try:
                wallet = getter(uid)
                if wallet is not None:
                    available = int(getattr(wallet, "available_millicp", 0) or 0)
            except Exception as exc:  # noqa: BLE001
                logger.warning("wallet CP follow-up failed user=%s: %s", uid, exc)
    if available is None:
        return
    _after_debit(uid, available)


def charge_incoming_event(
    *,
    user_id: str,
    agent_id: str,
    event_id: str,
) -> None:
    """Debit the configured CP price once for an accepted NewsLiquid event."""
    uid = str(user_id or "").strip()
    event = str(event_id or "").strip()
    if not uid or not event:
        return
    millicp = int(INCOMING_EVENT_MILLICP)
    _charge(
        user_id=uid,
        millicp=millicp,
        meter_key="incoming_event",
        idempotency_key=f"incoming-event:{event}",
        agent_id=str(agent_id or ""),
        units=units_payload(events=1),
        metadata={
            "surface": "agent",
            "category": "incoming_event",
            "provider": "newsliquid",
            "event_id": event,
            "price_source": "configured_newsliquid_event_rate",
            **_ledger_price_metadata(millicp),
        },
    )


def tool_call_millicp(
    *,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    resource_usage: dict[str, Any] | None = None,
) -> int:
    """CP debited for one tool call, using the same components as the ledger."""
    if is_unbilled_tool(tool_name):
        return 0
    provider = tool_provider_price(tool_name, arguments or {})
    total = (
        int(provider["millicp"])
        if provider["pricing_status"] != "not_applicable"
        else 0
    )
    usage = resource_usage if isinstance(resource_usage, dict) else {}
    if usage.get("active_wall_ms") is not None:
        seconds = max(0.0, float(usage.get("active_wall_ms") or 0.0) / 1000.0)
        compute = price_for_mcp_memory_seconds(seconds, SANDBOX_BASE_MEMORY_MB)
        total += int(compute["millicp"])
    return total


def attach_tool_call_cp(tool: dict[str, Any]) -> dict[str, Any]:
    """Stamp the millicp this call debits onto ``resource_usage``.

    The trace reads ``cp_millicp``. Skipped calls are 0. A value already
    stored is kept. Otherwise the same components as ``charge_completed_run``
    are applied, including 0 for unbilled market-data tools.
    """
    row = dict(tool)
    usage_raw = row.get("resource_usage")
    usage = dict(usage_raw) if isinstance(usage_raw, dict) else {}
    if str(row.get("skip_reason") or "").strip():
        usage["cp_millicp"] = 0
        row["resource_usage"] = usage
        return row
    existing = usage.get("cp_millicp")
    if existing not in (None, ""):
        try:
            usage["cp_millicp"] = int(existing)
            row["resource_usage"] = usage
            return row
        except (TypeError, ValueError):
            pass
    name = str(row.get("tool_name") or row.get("tool") or row.get("name") or "")
    arguments = row.get("arguments") if isinstance(row.get("arguments"), dict) else {}
    usage["cp_millicp"] = tool_call_millicp(
        tool_name=name,
        arguments=arguments,
        resource_usage=usage,
    )
    row["resource_usage"] = usage
    return row


def attach_tool_call_cp_list(tools: Any) -> list[Any]:
    if not isinstance(tools, list):
        return []
    return [attach_tool_call_cp(tool) if isinstance(tool, dict) else tool for tool in tools]


def reserve_chat_turn(
    *,
    user_id: str,
    surface: str,
    turn_id: str,
    agent_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> Any | None:
    store = get_cp_store()
    if store is None:
        return None
    try:
        return reserve(
            store,
            user_id=user_id,
            millicp=CHAT_RESERVE_MILLICP,
            meter_key="tokens",
            idempotency_key=f"chat-reserve:{surface}:{turn_id}",
            # Unconditional: everything stops at the 10 CP floor, chat
            # included. Leaving this on the enforcement flag let chat drain the
            # very reserve the floor exists to hold back for work in flight.
            # Callers surface the refusal as a top-up prompt.
            enforce=True,
            agent_id=agent_id,
            metadata={"surface": surface, **(metadata or {})},
        )
    except InsufficientCpError:
        raise


def _measured_turn_metadata(usage: dict[str, Any], charged_millicp: int) -> dict[str, Any]:
    """What a measured turn's amount is made of, so a row can be reconciled.

    The units carry the tokens only; paid tool calls are priced into the same
    amount, and say so here. ``measured_millicp`` differs from the amount when a
    turn that never finished was charged the whole hold.
    """
    tool_millicp = max(0, int(usage.get("tool_millicp") or 0))
    return {
        "price_source": "measured_turn",
        "tool_millicp": tool_millicp,
        "token_millicp": max(0, int(charged_millicp) - tool_millicp),
        "measured_millicp": int(usage.get("millicp") or 0),
        "tools": list(usage.get("tools") or []),
        "model_calls": int(usage.get("model_calls") or 0),
    }


def finalize_chat_turn(
    reservation: Any,
    usage: dict[str, Any] | None,
    *,
    metadata: dict[str, Any] | None = None,
    actual_millicp: int | None = None,
) -> None:
    """Settle a chat turn's hold.

    The amount is priced from ``usage`` tokens unless the caller measured the
    whole turn (model calls plus paid tools, as a streamed turn does) and passes
    ``actual_millicp``.
    """
    store = get_cp_store()
    if store is None or reservation is None:
        return
    usage = usage or {}
    if actual_millicp is None:
        actual = millicp_for_tokens(
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
        )
    else:
        actual = max(0, int(actual_millicp))
    try:
        wallet, _ = finalize_reservation(
            store,
            reservation,
            actual_millicp=actual,
            units=units_payload(
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
            ),
            metadata={
                **(reservation.metadata if reservation.metadata else {}),
                **(metadata or {}),
                "category": "llm_reasoning",
                "price_source": "configured_legacy_token_rate",
                **(_measured_turn_metadata(usage, actual) if actual_millicp is not None else {}),
                **_ledger_price_metadata(actual),
            },
            enforce=_enforced(),
        )
        _after_debit(reservation.user_id, wallet.available_millicp)
    except InsufficientCpError:
        release_reservation(store, reservation)
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("chat CP finalize failed: %s", exc)
        try:
            release_reservation(store, reservation)
        except Exception:  # noqa: BLE001
            pass


def release_chat_turn(reservation: Any) -> None:
    store = get_cp_store()
    if store is None or reservation is None:
        return
    try:
        release_reservation(store, reservation)
    except Exception as exc:  # noqa: BLE001
        logger.warning("chat CP release failed: %s", exc)


LANGSMITH_READ_TIMEOUT_S = 5.0


def _payload_run(payload: Any) -> Any:
    if isinstance(payload, dict):
        run = payload.get("run")
        return run if isinstance(run, dict) else payload
    return getattr(payload, "run", payload)


def _payload_field(payload: Any, name: str, default: Any = None) -> Any:
    run = _payload_run(payload)
    if isinstance(payload, dict) and payload.get(name) not in (None, ""):
        return payload.get(name)
    if isinstance(run, dict) and run.get(name) not in (None, ""):
        return run.get(name)
    value = getattr(payload, name, None)
    if value not in (None, ""):
        return value
    value = getattr(run, name, None)
    if value not in (None, ""):
        return value
    return default


def _context_snapshot(payload: Any) -> dict[str, Any]:
    run = _payload_run(payload)
    snap = _payload_field(payload, "context_snapshot", None)
    if isinstance(snap, dict):
        return snap
    if isinstance(run, dict):
        nested = run.get("context_snapshot")
        return nested if isinstance(nested, dict) else {}
    nested = getattr(run, "context_snapshot", None)
    return nested if isinstance(nested, dict) else {}


def _llm_call_trail(payload: Any) -> list[dict[str, Any]]:
    trail = _payload_field(payload, "llm_call_trail", None)
    if not isinstance(trail, list):
        trail = _context_snapshot(payload).get("llm_call_trail")
    if not isinstance(trail, list):
        return []
    return [item for item in trail if isinstance(item, dict)]


def _langsmith_trace_id(payload: Any) -> str:
    direct = str(_payload_field(payload, "langsmith_trace_id", "") or "").strip()
    if direct:
        return direct
    return str(_context_snapshot(payload).get("langsmith_trace_id") or "").strip()


def _int_tokens(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _sum_trail_tokens(trail: list[dict[str, Any]]) -> dict[str, int]:
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    for item in trail:
        input_tokens += _int_tokens(item.get("input_tokens"))
        output_tokens += _int_tokens(item.get("output_tokens"))
        cache_read_tokens += _int_tokens(item.get("cache_read_tokens"))
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
    }


def _usage_from_langsmith_run(run: Any) -> dict[str, int]:
    extra = getattr(run, "extra", None)
    if not isinstance(extra, dict):
        extra = {}
    usage_meta = getattr(run, "usage_metadata", None)
    if not isinstance(usage_meta, dict):
        usage_meta = extra.get("usage_metadata") if isinstance(extra.get("usage_metadata"), dict) else {}
    if not usage_meta and isinstance(extra.get("token_usage"), dict):
        usage_meta = extra["token_usage"]
    details = usage_meta.get("input_token_details")
    cache_from_details = 0
    if isinstance(details, dict):
        cache_from_details = _int_tokens(details.get("cache_read") or details.get("cache_read_tokens"))
    prompt = getattr(run, "prompt_tokens", None)
    completion = getattr(run, "completion_tokens", None)
    return {
        "input_tokens": _int_tokens(
            prompt
            if prompt is not None
            else usage_meta.get("input_tokens") or usage_meta.get("prompt_tokens")
        ),
        "output_tokens": _int_tokens(
            completion
            if completion is not None
            else usage_meta.get("output_tokens") or usage_meta.get("completion_tokens")
        ),
        "cache_read_tokens": _int_tokens(
            usage_meta.get("cache_read_tokens") or cache_from_details
        ),
    }


def _fetch_langsmith_usage(trace_id: str) -> dict[str, int] | None:
    """Bounded LangSmith read on the control plane after a run report.

    Returns None when the read fails so the caller can fall back to the
    sandbox ``llm_call_trail``. Never called from dispatch or wake HTTP.
    """
    tid = str(trace_id or "").strip()
    if not tid:
        return None
    try:
        from concurrent.futures import ThreadPoolExecutor

        def _read() -> Any:
            from langsmith import Client

            return Client().read_run(tid)

        pool = ThreadPoolExecutor(max_workers=1)
        try:
            run = pool.submit(_read).result(timeout=LANGSMITH_READ_TIMEOUT_S)
        finally:
            # Not ``with``: leaving that block joins the thread, so a hung read
            # held the run-persist request for its full duration and the
            # timeout bounded nothing.
            pool.shutdown(wait=False)
        return _usage_from_langsmith_run(run)
    except Exception as exc:  # noqa: BLE001
        logger.warning("LangSmith usage read failed trace=%s: %s", tid, exc)
        return None


def _occupancy_seconds(payload: Any) -> float:
    run = _payload_run(payload)
    wake_ms = _payload_field(payload, "wake_duration_ms", 0) or 0
    try:
        wake_ms = float(wake_ms)
    except (TypeError, ValueError):
        wake_ms = 0.0
    usage = _payload_field(payload, "resource_usage", None)
    if not isinstance(usage, dict):
        usage = getattr(run, "resource_usage", None) if not isinstance(run, dict) else run.get("resource_usage")
    if not isinstance(usage, dict):
        usage = {}
    try:
        wall_ms = float(usage.get("active_wall_ms") or 0)
    except (TypeError, ValueError):
        wall_ms = 0.0
    return max(wake_ms, wall_ms) / 1000.0


def _record_billable_wake(
    *,
    user_id: str,
    agent_id: str,
    run_id: str,
    millicp: int,
    sandbox_usage: dict[str, Any] | None = None,
    billing_breakdown: dict[str, Any] | None = None,
    langsmith_trace_id: str = "",
    langsmith_usage: dict[str, Any] | None = None,
) -> None:
    """Option A: one finalized cp_usage row per run.

    The RPC appends the row and debits the user_profiles running balance in
    one transaction; a replayed run id is a no-op. Fail-open like every other
    metering call — a wake must never die on a billing outage. After a
    successful debit, a profile follow-up drives the pause floor.
    """
    try:
        store = get_cp_store()
        recorder = getattr(store, "rpc_record_billable_wake", None)
        if not callable(recorder):
            if millicp or billing_breakdown:
                _charge(
                    user_id=user_id,
                    millicp=int(millicp),
                    meter_key="wake",
                    idempotency_key=f"wake:{run_id}",
                    agent_id=agent_id,
                    metadata=dict(billing_breakdown or {}),
                )
            return
        recorder(
            p_user_id=user_id,
            p_agent_id=agent_id,
            p_run_id=run_id,
            p_charge_millicp=int(millicp),
            p_sandbox_usage=dict(sandbox_usage or {}),
            p_billing_breakdown=dict(billing_breakdown or {}),
            p_langsmith_trace_id=str(langsmith_trace_id or "") or None,
            p_langsmith_usage=dict(langsmith_usage or {}),
            p_rate_card_version=RATE_CARD_VERSION,
        )
        pause_after_durable_debit(user_id)
    except Exception as exc:  # noqa: BLE001
        incr("cp_wake_record_failed")
        logger.warning(
            "CP durable wake record failed user=%s run=%s: %s", user_id, run_id, exc
        )


def charge_completed_run(payload: Any) -> None:
    """Meter one wake: LangSmith/trail tokens, tools, and occupancy.

    One ``record_billable_wake`` row carries the total. Pool-slot occupancy
    uses ``max(wake_duration_ms, resource_usage.active_wall_ms)``. Token
    millicp prefers a bounded LangSmith read and falls back to
    ``llm_call_trail``. An unbilled tool (``rates.UNBILLED_TOOLS``) adds
    nothing: no provider price, no MCP compute, no breakdown entry.
    """
    run = _payload_run(payload)
    user_id = str(_payload_field(payload, "user_id", "") or "")
    agent_id = str(_payload_field(payload, "agent_id", "") or "")
    run_id = str(_payload_field(payload, "run_id", "") or "")
    if not user_id or not run_id:
        return

    wake_tool_millicp = 0
    wake_compute_millicp = 0
    wake_tools: list[dict[str, Any]] = []

    tool_calls = list(
        getattr(payload, "tool_calls", None)
        or _payload_field(payload, "tool_calls", None)
        or getattr(run, "tool_calls", None)
        or []
    )
    for index, tool in enumerate(tool_calls):
        if isinstance(tool, dict):
            raw_tool = tool
            name = str(tool.get("tool") or tool.get("tool_name") or tool.get("name") or "")
            tool_id = str(tool.get("tool_call_id") or tool.get("id") or index)
        else:
            raw_tool = getattr(tool, "to_dict", lambda: {})()
            if not isinstance(raw_tool, dict):
                raw_tool = {}
            name = str(
                getattr(tool, "tool", "")
                or getattr(tool, "tool_name", "")
                or getattr(tool, "name", "")
                or ""
            )
            tool_id = str(
                getattr(tool, "tool_call_id", "") or getattr(tool, "id", "") or index
            )
        skip_reason = str(raw_tool.get("skip_reason") or "")
        if skip_reason or is_unbilled_tool(name):
            continue
        arguments = raw_tool.get("arguments") if isinstance(raw_tool.get("arguments"), dict) else {}
        provider = tool_provider_price(name, arguments)
        tool_millicp = (
            int(provider["millicp"])
            if provider["pricing_status"] != "not_applicable"
            else 0
        )
        if provider["pricing_status"] != "not_applicable":
            wake_tool_millicp += tool_millicp
            wake_tools.append(
                {
                    "tool": name,
                    "provider": provider["provider"],
                    "millicp": tool_millicp,
                    "pricing_status": provider["pricing_status"],
                    "tool_call_id": tool_id,
                }
            )
        usage = raw_tool.get("resource_usage")
        if isinstance(usage, dict) and usage.get("active_wall_ms") is not None:
            seconds = max(0.0, float(usage.get("active_wall_ms") or 0.0) / 1000.0)
            compute = price_for_mcp_memory_seconds(seconds, SANDBOX_BASE_MEMORY_MB)
            wake_compute_millicp += int(compute["millicp"])

    occupancy_s = _occupancy_seconds(payload)
    occupancy_millicp = millicp_for_pool_slot_seconds(occupancy_s)

    trace_id = _langsmith_trace_id(payload)
    langsmith_usage = _fetch_langsmith_usage(trace_id) if trace_id else None
    if langsmith_usage is not None:
        token_usage = dict(langsmith_usage)
        token_source = "langsmith"
        # The running guardrail's judge calls run on their own threads, outside
        # the wake's trace, so LangSmith never sees them; the trail does.
        judged = _sum_trail_tokens(
            [row for row in _llm_call_trail(payload) if row.get("step") == "guard_judge"]
        )
        for key, value in judged.items():
            token_usage[key] = int(token_usage.get(key) or 0) + value
    else:
        token_usage = _sum_trail_tokens(_llm_call_trail(payload))
        token_source = "trail_fallback" if token_usage["input_tokens"] or token_usage["output_tokens"] or token_usage["cache_read_tokens"] or trace_id else "none"
    token_millicp = millicp_for_tokens(
        input_tokens=int(token_usage.get("input_tokens") or 0),
        output_tokens=int(token_usage.get("output_tokens") or 0),
        cache_read_tokens=int(token_usage.get("cache_read_tokens") or 0),
    )

    resource_usage = _payload_field(payload, "resource_usage", None)
    if not isinstance(resource_usage, dict):
        resource_usage = {}
    total_millicp = token_millicp + wake_tool_millicp + wake_compute_millicp + occupancy_millicp
    _record_billable_wake(
        user_id=user_id,
        agent_id=agent_id,
        run_id=run_id,
        millicp=total_millicp,
        sandbox_usage=dict(resource_usage),
        billing_breakdown={
            "token_millicp": token_millicp,
            "tool_provider_millicp": wake_tool_millicp,
            "mcp_compute_millicp": wake_compute_millicp,
            "occupancy_millicp": occupancy_millicp,
            "occupancy_seconds": round(occupancy_s, 6),
            "token_source": token_source,
            "tools": wake_tools,
        },
        langsmith_trace_id=trace_id,
        langsmith_usage=dict(token_usage) if token_usage else {},
    )


def metered_generate_reply(
    settings: Any,
    *,
    user_id: str,
    surface: str,
    generate: Any | None = None,
    **kwargs: Any,
) -> str:
    """Reserve, call generate_reply, then finalize actual token millicp."""
    from core.llm import generate_reply as default_generate
    from billing.cp_wallet import new_entry_id

    run = generate or default_generate
    captured: dict[str, Any] = {}
    inner = kwargs.get("on_usage")

    def _on_usage(usage: dict[str, Any]) -> None:
        captured.update(usage)
        if callable(inner):
            inner(usage)

    kwargs = {**kwargs, "on_usage": _on_usage}
    with cp_context(user_id=user_id, surface=surface, reserved=True):
        reservation = reserve_chat_turn(
            user_id=user_id,
            surface=surface,
            turn_id=new_entry_id("turn"),
        )
        try:
            text = run(settings, **kwargs)
        except InsufficientCpError:
            release_chat_turn(reservation)
            raise
        except Exception:
            if captured and not captured.get("error"):
                finalize_chat_turn(reservation, captured)
            else:
                release_chat_turn(reservation)
            raise
        finalize_chat_turn(reservation, captured)
        return text


def charge_pool_slot_seconds(
    *,
    user_id: str,
    seconds: float,
    pool_index: int,
    slot_index: int,
    event_id: str,
    agent_id: str = "",
    role: str = "research",
    sequence: int = 0,
) -> None:
    """Debit one pool slot's occupancy.

    Every account is pooled, and this is the only compute meter left: a
    whole-node active-wall-time interval charged to one owner would, on a
    shared node, charge every tenant for the same second. A slot-second is
    the unit a pooled customer actually buys.

    Slots are released three ways -- the worker's callback, the dispatcher's
    ``finally``, and the lease reaper -- and the idempotency key is what makes
    that safe to bill: only the first release of a given
    ``(pool, slot, event, sequence)`` posts.
    """
    uid = str(user_id or "").strip()
    held = max(0.0, float(seconds or 0))
    if not uid or held <= 0:
        return
    price = price_for_pool_slot_seconds(held)
    _charge(
        user_id=uid,
        millicp=int(price["millicp"]),
        meter_key="sandbox_active_compute",
        idempotency_key=(
            f"pool-slot:{int(pool_index)}:{int(slot_index)}:"
            f"{str(event_id or '')}:{int(sequence or 0)}"
        ),
        agent_id=str(agent_id or ""),
        units=units_payload(
            seconds=round(held, 3),
            memory_mb=SANDBOX_BASE_MEMORY_MB,
            gb_seconds=round(held * SANDBOX_BASE_MEMORY_MB / 1024.0, 6),
            capacity_slots=1,
        ),
        metadata={
            "surface": "agent",
            "category": "agent_sandbox_compute",
            "price_basis": "pool_slot_seconds",
            "pool_index": int(pool_index),
            "slot_index": int(slot_index),
            "wake_role": str(role or "research"),
            "agent_id": str(agent_id or ""),
            "raw_usd": price["raw_usd"],
            "raw_cp": price["raw_cp"],
            "microcp": price["microcp"],
            "price_source": "blaxel_sandbox_list_price",
        },
        allow_negative=True,
    )


def charge_voice_session(
    *,
    user_id: str,
    call_id: str,
    voiced_seconds: float,
    llm_usage: dict[str, Any] | None = None,
) -> int:
    """Charge one ended voice session; returns the millicp posted.

    Two components, each its own ledger row so the usage page can show them:
    voiced input seconds at the per-minute rate (``VOICE_MILLICP_PER_MINUTE``),
    and the voice model's tokens at the chat token rate. Connected time that
    carried no speech is not billed.
    """
    usage = llm_usage or {}
    failures: list[Exception] = []
    # Each component is posted on its own: one that raises (a wallet at the
    # floor, a store hiccup) must not drop the other, which is also real usage.
    try:
        charge_voice_seconds(user_id=user_id, seconds=voiced_seconds, call_id=call_id)
    except Exception as exc:  # noqa: BLE001
        failures.append(exc)
    token_millicp = millicp_for_tokens(
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
    )
    if token_millicp > 0:
        try:
            _charge(
                user_id=user_id,
                millicp=token_millicp,
                meter_key="tokens",
                idempotency_key=f"voice-tokens:{call_id}",
                units=units_payload(
                    input_tokens=int(usage.get("input_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or 0),
                    cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
                ),
                metadata={
                    "surface": "voice",
                    "category": "llm_reasoning",
                    "price_source": "configured_legacy_token_rate",
                    **_ledger_price_metadata(token_millicp),
                },
            )
        except Exception as exc:  # noqa: BLE001
            failures.append(exc)
    if failures:
        # Both were attempted; the caller logs the miss.
        raise failures[0]
    return millicp_for_voice_seconds(voiced_seconds) + token_millicp


def charge_voice_seconds(*, user_id: str, seconds: float, call_id: str) -> None:
    millicp = millicp_for_voice_seconds(seconds)
    _charge(
        user_id=user_id,
        millicp=millicp,
        meter_key="voice",
        idempotency_key=f"voice:{call_id}",
        units=units_payload(seconds=round(float(seconds), 3)),
        metadata={"surface": "voice"},
    )
