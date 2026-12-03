"""What one chat turn cost: every model call and paid tool call it made.

A turn installs a ``TurnMeter`` (``metering``); the model calls report through
``core.llm.observe_calls`` and Brainstorm's tool gateway through
``record_tool``. Context variables reach tasks and ``asyncio.to_thread``
workers, so nothing on the way down takes a parameter for it.

Measuring is separate from charging: the signed-in route only logs what it
measured, the guest route charges it (``chat.guest_budget``).
"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from billing.meter import tool_call_millicp
from billing.rates import RATE_CARD_VERSION, millicp_for_tokens
from core.llm import observe_calls


class TurnMeter:
    """Thread-safe tally of one turn. Implements ``core.llm.CallObserver``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open = 0
        self._calls: list[dict[str, Any]] = []
        self._tools: list[dict[str, Any]] = []

    # -- core.llm.CallObserver -------------------------------------------------

    def call_opened(self) -> None:
        with self._lock:
            self._open += 1

    def call_closed(self, usage: dict[str, Any] | None) -> None:
        with self._lock:
            if usage:
                self._calls.append(dict(usage))
            self._open -= 1

    # -- tools -----------------------------------------------------------------

    def add_tool(self, name: str, arguments: dict[str, Any] | None) -> None:
        millicp = tool_call_millicp(tool_name=name, arguments=arguments or {})
        with self._lock:
            self._tools.append({"tool": name, "millicp": millicp})

    # -- totals ----------------------------------------------------------------

    def idle(self) -> bool:
        """No model call is running. A reply whose reader left still finishes on
        its worker thread, and its usage arrives only then."""
        with self._lock:
            return self._open <= 0

    def millicp(self) -> int:
        with self._lock:
            calls = list(self._calls)
            tools = list(self._tools)
        return sum(_call_millicp(call) for call in calls) + sum(
            int(tool["millicp"]) for tool in tools
        )

    def summary(self) -> dict[str, Any]:
        """The turn's usage, for a log line or the ledger's ``usage`` column."""
        with self._lock:
            calls = list(self._calls)
            tools = list(self._tools)
        return {
            "millicp": sum(_call_millicp(call) for call in calls)
            + sum(int(tool["millicp"]) for tool in tools),
            "rate_card_version": RATE_CARD_VERSION,
            "model_calls": len(calls),
            "input_tokens": sum(int(c.get("input_tokens") or 0) for c in calls),
            "output_tokens": sum(int(c.get("output_tokens") or 0) for c in calls),
            "cache_read_tokens": sum(int(c.get("cache_read_tokens") or 0) for c in calls),
            "estimated_calls": sum(1 for c in calls if c.get("usage_estimated")),
            "tools": [tool["tool"] for tool in tools],
            "tool_millicp": sum(int(tool["millicp"]) for tool in tools),
        }


def _call_millicp(usage: dict[str, Any]) -> int:
    return millicp_for_tokens(
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
    )


_meter: ContextVar[TurnMeter | None] = ContextVar("chat_turn_meter", default=None)


@contextmanager
def metering(meter: TurnMeter) -> Iterator[TurnMeter]:
    token = _meter.set(meter)
    try:
        with observe_calls(meter):
            yield meter
    finally:
        _meter.reset(token)


def current_meter() -> TurnMeter | None:
    """The meter of the turn in progress, if it is metered."""
    return _meter.get()


@contextmanager
def unmetered() -> Iterator[None]:
    """Run work that outlives the turn with no meter, so it is neither charged to
    the turn nor waited on by its settle (a slow background call must not hold
    the settle open until its deadline)."""
    token = _meter.set(None)
    try:
        with observe_calls(None):
            yield
    finally:
        _meter.reset(token)


def record_tool(name: str, arguments: dict[str, Any] | None) -> None:
    """Count one paid tool call against the turn in progress, if it is metered."""
    meter = _meter.get()
    if meter is not None:
        meter.add_tool(name, arguments)
