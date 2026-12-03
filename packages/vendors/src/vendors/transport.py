"""What every vendor request shares: failure classes, breakers, observation.

Both the control plane and Unified MCP import this package, so nothing here
may read an ``app/`` module. Each vendor module keeps its own request shape
and error wording (those reach tool envelopes an agent reads); it routes the
request itself through :func:`observed`, which is where timing, the failure
class, the circuit breaker and the telemetry hook live.

Breakers and concurrency caps are off until a process opts in with
:func:`configure`. The control plane does, from the ownership table; Unified
MCP does not, so agent tools keep their existing failure behaviour.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import httpx

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: Every sanitized way a vendor request can end badly.
FAILURE_CLASSES: frozenset[str] = frozenset(
    {
        "invalid_input",  # 4xx other than auth/rate limit, or a request we refused to send
        "not_configured",  # this process holds no credential for the vendor
        "auth",  # 401 / 403
        "rate_limited",  # 429
        "timeout",
        "upstream",  # 5xx, or a failure the vendor SDK did not explain
        "transport",  # connect/read failure with no HTTP status
        "invalid_json",
        "circuit_open",  # refused locally: the vendor just failed repeatedly
    }
)

#: Failures that say the vendor is unwell, as opposed to the request being wrong.
_TRIPPING: frozenset[str] = frozenset({"timeout", "upstream", "transport", "rate_limited"})

_ID_SEGMENT = re.compile(r"/(?:0x[0-9a-fA-F]{8,}|\d{4,})(?=/|$)")


class ProviderError(RuntimeError):
    """A vendor failure whose message is safe to log and to hand a tool caller."""

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        operation: str = "",
        failure_class: str = "upstream",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.operation = operation
        self.failure_class = failure_class if failure_class in FAILURE_CLASSES else "upstream"
        self.status_code = status_code

    def as_payload(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "provider": self.provider,
            "code": self.failure_class,
            "endpoint": self.operation,
            "status_code": self.status_code,
        }


def classify_status(status_code: int) -> str:
    if status_code == 429:
        return "rate_limited"
    if status_code in (401, 403):
        return "auth"
    if 400 <= status_code < 500:
        return "invalid_input"
    return "upstream"


def classify_exception(exc: BaseException) -> str:
    if isinstance(exc, ProviderError):
        return exc.failure_class
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_status(exc.response.status_code)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(exc, httpx.HTTPError):
        return "transport"
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json"
    return "upstream"


def _status_of(exc: BaseException) -> int | None:
    if isinstance(exc, ProviderError):
        return exc.status_code
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    return None


def is_retryable(exc: BaseException) -> bool:
    """Whether one more attempt, moments later, could succeed.

    A timeout, a dropped connection or a 5xx can clear on its own. A request
    we sent wrong, a missing key, an open breaker or bad JSON fails the same
    way twice, and so does an unexplained "upstream" with no status: that is
    usually a vendor-module bug. A 429 needs a longer wait than one chat turn
    should spend, so it is left to the breaker.
    """
    failure = classify_exception(exc)
    if failure in ("timeout", "transport"):
        return True
    status = _status_of(exc)
    return failure == "upstream" and status is not None and status >= 500


#: Pause before the one retry, drawn per call so failures that land together
#: do not retry in lockstep.
RETRY_PAUSE_S = (0.15, 0.4)


async def pause_before_retry() -> None:
    await asyncio.sleep(random.uniform(*RETRY_PAUSE_S))


def operation_name(path: str) -> str:
    """A URL path with market ids, wallets and numeric ids folded to ``{id}``,
    so one endpoint is one operation in telemetry and in the breaker."""
    return _ID_SEGMENT.sub("/{id}", str(path or "").split("?", 1)[0]) or "/"


# -- observation -------------------------------------------------------------


@dataclass(frozen=True)
class ProviderCall:
    """One finished vendor request (or one answered from a local cache)."""

    provider: str
    operation: str
    latency_ms: float
    failure_class: str | None
    status_code: int | None
    request_id: str
    #: ``miss`` (went to the vendor), ``hit`` (answered from a local cache),
    #: ``coalesced`` (joined an identical in-flight request).
    cache_state: str = "miss"

    @property
    def ok(self) -> bool:
        return self.failure_class is None


Observer = Callable[[ProviderCall], None]
_observers: list[Observer] = []


def add_observer(observer: Observer) -> None:
    if observer not in _observers:
        _observers.append(observer)


def remove_observer(observer: Observer) -> None:
    if observer in _observers:
        _observers.remove(observer)


def _emit(call: ProviderCall) -> None:
    if call.failure_class is not None:
        # Class, status and id only: never a body, a URL query, or a credential.
        logger.warning(
            "vendor call failed provider=%s operation=%s class=%s status=%s request_id=%s",
            call.provider,
            call.operation,
            call.failure_class,
            call.status_code,
            call.request_id,
        )
    for observer in list(_observers):
        try:
            observer(call)
        except Exception:  # noqa: BLE001 - telemetry must never fail a request
            logger.debug("vendor observer failed", exc_info=True)


def record_cache_hit(provider: str, operation: str, *, cache_state: str = "hit") -> None:
    """Report a request answered without reaching the vendor."""
    _emit(
        ProviderCall(
            provider=provider,
            operation=operation,
            latency_ms=0.0,
            failure_class=None,
            status_code=None,
            request_id="",
            cache_state=cache_state,
        )
    )


# -- breakers and caps (opt-in per process) ----------------------------------


@dataclass
class CircuitBreaker:
    """Opens after ``failure_threshold`` consecutive vendor-side failures and
    refuses calls for ``cooldown_s``. After the cooldown the next call is let
    through: a success closes the breaker, a failure re-opens it at once."""

    failure_threshold: int = 5
    cooldown_s: float = 30.0
    clock: Callable[[], float] = time.monotonic
    _consecutive: int = field(default=0, init=False)
    _opened_at: float | None = field(default=None, init=False)

    def allow(self) -> bool:
        if self._opened_at is None:
            return True
        return self.clock() - self._opened_at >= self.cooldown_s

    def record(self, failure_class: str | None) -> None:
        if failure_class not in _TRIPPING:
            # A success, or a failure that is the caller's fault, proves the
            # vendor is answering.
            self._consecutive = 0
            self._opened_at = None
            return
        self._consecutive += 1
        if self._consecutive >= self.failure_threshold:
            self._opened_at = self.clock()

    @property
    def is_open(self) -> bool:
        return self._opened_at is not None and not self.allow()


@dataclass(frozen=True)
class ProcessLimits:
    """What :func:`configure` installs for one vendor."""

    concurrency: int = 0  # 0 = uncapped
    breaker_failures: int = 0  # 0 = no breaker
    breaker_cooldown_s: float = 30.0


_breakers: dict[str, CircuitBreaker] = {}
_limits: dict[str, ProcessLimits] = {}
_gates: dict[tuple[str, int], asyncio.Semaphore] = {}


def configure(limits: dict[str, ProcessLimits], *, clock: Callable[[], float] | None = None) -> None:
    """Install breakers and concurrency caps for this process. Replaces any
    earlier configuration; ``configure({})`` turns every one of them off."""
    _limits.clear()
    _limits.update(limits)
    _breakers.clear()
    _gates.clear()
    for provider, limit in limits.items():
        if limit.breaker_failures > 0:
            _breakers[provider] = CircuitBreaker(
                failure_threshold=limit.breaker_failures,
                cooldown_s=limit.breaker_cooldown_s,
                clock=clock or time.monotonic,
            )


def breaker(provider: str) -> CircuitBreaker | None:
    return _breakers.get(provider)


def _gate(provider: str) -> asyncio.Semaphore | None:
    limit = _limits.get(provider)
    if limit is None or limit.concurrency <= 0:
        return None
    # A semaphore binds to the loop it first waits on; key by loop so tests
    # and worker threads that run their own loops each get their own.
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return None
    key = (provider, loop_id)
    gate = _gates.get(key)
    if gate is None:
        gate = asyncio.Semaphore(limit.concurrency)
        _gates[key] = gate
    return gate


#: Builds the exception an open breaker raises, from (message, operation), so
#: a vendor's callers see their own error type for a refusal too.
Refusal = Callable[[str, str], BaseException]


def _circuit_open_error(message: str, operation: str, provider: str) -> ProviderError:
    return ProviderError(
        message, provider=provider, operation=operation, failure_class="circuit_open"
    )


async def observed(
    provider: str,
    operation: str,
    request: Callable[[str], Awaitable[T]],
    *,
    refusal: Refusal | None = None,
) -> T:
    """Run one vendor request under this process's breaker and cap, and report it.

    ``request`` receives a fresh request id for its own logging. Whatever it
    raises propagates unchanged — callers keep their own error wording — but
    its failure class is what the breaker and the observers see. An open
    breaker raises ``refusal(message, operation)`` (a ``circuit_open``
    ``ProviderError`` when no ``refusal`` is given) without calling ``request``.
    """
    guard = _breakers.get(provider)
    if guard is not None and not guard.allow():
        message = f"{provider} is temporarily unavailable (repeated failures); retry shortly"
        _emit(ProviderCall(provider, operation, 0.0, "circuit_open", None, ""))
        if refusal is not None:
            raise refusal(message, operation)
        raise _circuit_open_error(message, operation, provider)
    request_id = uuid.uuid4().hex[:16]
    gate = _gate(provider)
    started = time.monotonic()
    failure: str | None = None
    status: int | None = None
    cancelled = False
    try:
        if gate is None:
            return await request(request_id)
        async with gate:
            return await request(request_id)
    except asyncio.CancelledError:
        cancelled = True
        raise
    except BaseException as exc:
        failure = classify_exception(exc)
        status = _status_of(exc)
        raise
    finally:
        if not cancelled:
            if guard is not None:
                guard.record(failure)
            _emit(
                ProviderCall(
                    provider=provider,
                    operation=operation,
                    latency_ms=(time.monotonic() - started) * 1000.0,
                    failure_class=failure,
                    status_code=status,
                    request_id=request_id,
                )
            )


# -- default observer: one OTel span per vendor call --------------------------


def _otel_observer() -> Observer | None:
    try:
        from opentelemetry import trace
    except Exception:  # noqa: BLE001 - the package works without OTel installed
        return None
    tracer = trace.get_tracer("conduence.vendors")

    def observe(call: ProviderCall) -> None:
        # Recorded after the fact so the span carries the measured latency
        # without holding a span open across the await.
        end_ns = time.time_ns()
        start_ns = end_ns - int(call.latency_ms * 1_000_000)
        span = tracer.start_span("vendor.call", start_time=start_ns)
        span.set_attributes(
            {
                "vendor.provider": call.provider,
                "vendor.operation": call.operation,
                "vendor.cache_state": call.cache_state,
                "vendor.latency_ms": round(call.latency_ms, 3),
                "vendor.failure_class": call.failure_class or "",
                "vendor.status_code": call.status_code or 0,
                "vendor.request_id": call.request_id,
            }
        )
        span.end(end_time=end_ns)

    return observe


_default_otel = _otel_observer()
if _default_otel is not None:
    add_observer(_default_otel)


def record_span(name: str, duration_ms: float, attributes: dict[str, Any]) -> None:
    """One after-the-fact span for a composite operation built from several
    vendor calls (each of those already has its own ``vendor.call`` span).

    A no-op without OTel, and never raises: telemetry must not fail a tool.
    """
    try:
        from opentelemetry import trace
    except Exception:  # noqa: BLE001 - the package works without OTel installed
        return
    try:
        end_ns = time.time_ns()
        span = trace.get_tracer("conduence.vendors").start_span(
            name, start_time=end_ns - int(duration_ms * 1_000_000)
        )
        span.set_attributes(attributes)
        span.end(end_time=end_ns)
    except Exception:  # noqa: BLE001
        logger.debug("vendor span failed", exc_info=True)
