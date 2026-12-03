"""Process CPU accounting for agent and MCP execution spans.

The operating system exposes CPU counters per process, not per asyncio task.
This sampler takes a counter sample whenever the active-owner set changes and
splits the delta evenly between those owners.  That makes the sum of reported
CPU equal the process CPU used, even when a shared runtime serves concurrent
wakes or tool requests.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass

try:  # ``resource`` is unavailable on Windows development hosts.
    import resource
except ImportError:  # pragma: no cover - exercised on Windows only
    resource = None  # type: ignore[assignment]


@dataclass(frozen=True)
class CpuSnapshot:
    user_ms: float
    system_ms: float


def _snapshot() -> CpuSnapshot:
    """Read process CPU counters, returning zero only when unsupported."""
    if resource is None:
        return CpuSnapshot(0.0, 0.0)
    try:
        usage = resource.getrusage(resource.RUSAGE_SELF)
        return CpuSnapshot(usage.ru_utime * 1000.0, usage.ru_stime * 1000.0)
    except (AttributeError, OSError):  # pragma: no cover - non-POSIX dev hosts
        return CpuSnapshot(0.0, 0.0)


def _memory_kb() -> tuple[int | None, int | None]:
    """Process ``(current RSS, peak RSS)`` in kB, or ``(None, None)``.

    ``/proc/self/status`` first: Blaxel microVMs have no cgroup
    ``memory.current``, and ``VmHWM`` is the same high-water mark
    ``ru_maxrss`` reports. Memory, like CPU, is per process, so a wake's rows
    carry the process figures plus how many wakes shared them.
    """
    try:
        with open("/proc/self/status", encoding="ascii") as handle:
            fields = dict(
                line.split(":", 1) for line in handle if ":" in line
            )
        rss = int(fields["VmRSS"].split()[0])
        peak = int(fields["VmHWM"].split()[0])
        return rss, peak
    except (OSError, KeyError, ValueError, IndexError):
        pass
    if resource is None:
        return None, None
    try:
        return None, int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except (AttributeError, OSError):  # pragma: no cover - non-POSIX dev hosts
        return None, None


class ProcessUsageSampler:
    """Allocate one process's CPU usage across overlapping async spans."""

    def __init__(self, scope: str) -> None:
        self.scope = scope
        self._lock = asyncio.Lock()
        self._active: dict[str, dict[str, float]] = {}
        self._last = _snapshot()

    def _allocate_delta(self) -> None:
        now = _snapshot()
        user_delta = max(0.0, now.user_ms - self._last.user_ms)
        system_delta = max(0.0, now.system_ms - self._last.system_ms)
        self._last = now
        if not self._active:
            return
        share = float(len(self._active))
        for usage in self._active.values():
            usage["max_owners"] = max(float(usage.get("max_owners") or 0.0), share)
            usage["cpu_user_ms"] += user_delta / share
            usage["cpu_system_ms"] += system_delta / share

    async def begin(self) -> str:
        token = uuid.uuid4().hex
        async with self._lock:
            self._allocate_delta()
            rss_start, _peak = _memory_kb()
            self._active[token] = {
                "cpu_user_ms": 0.0,
                "cpu_system_ms": 0.0,
                "started_monotonic": time.perf_counter(),
                "was_shared": 1.0 if self._active else 0.0,
                "rss_start_kb": rss_start,
                "max_owners": float(len(self._active) + 1),
            }
        return token

    async def snapshot(self, token: str) -> dict[str, object]:
        """Return current ownership without closing the span."""
        async with self._lock:
            self._allocate_delta()
            usage = self._active.get(token)
            if usage is None:
                return self.unavailable()
            return self._render(usage, active_owners=len(self._active))

    async def end(self, token: str) -> dict[str, object]:
        async with self._lock:
            self._allocate_delta()
            usage = self._active.pop(token, None)
            if usage is None:
                return self.unavailable()
            return self._render(usage, active_owners=len(self._active) + 1)

    def unavailable(self) -> dict[str, object]:
        return {
            "measurement_scope": self.scope,
            "cpu_user_ms": None,
            "cpu_system_ms": None,
            "cpu_total_ms": None,
            "active_wall_ms": None,
            "allocation_method": "unavailable",
        }

    def _render(self, usage: dict[str, float], *, active_owners: int) -> dict[str, object]:
        if resource is None:  # pragma: no cover - local Windows development
            return self.unavailable()
        user_ms = max(0.0, usage["cpu_user_ms"])
        system_ms = max(0.0, usage["cpu_system_ms"])
        shared = bool(usage["was_shared"]) or active_owners > 1
        rss_now, rss_peak = _memory_kb()
        return {
            "measurement_scope": self.scope,
            "cpu_user_ms": round(user_ms, 3),
            "cpu_system_ms": round(system_ms, 3),
            "cpu_total_ms": round(user_ms + system_ms, 3),
            "active_wall_ms": round(
                max(0.0, time.perf_counter() - usage["started_monotonic"]) * 1000.0,
                3,
            ),
            "allocation_method": "equal_concurrent" if shared else "direct",
            # Process-wide memory, not this wake's alone: regress rss against
            # max_concurrent_wakes across runs to get the per-wake increment.
            "rss_start_kb": usage.get("rss_start_kb"),
            "rss_end_kb": rss_now,
            "rss_peak_kb": rss_peak,
            "max_concurrent_wakes": int(max(float(usage.get("max_owners") or 1.0), active_owners)),
        }


def proportional_stage_usage(
    stage_trace: list[dict[str, object]], run_usage: dict[str, object]
) -> list[dict[str, object]]:
    """Attach an explicitly labelled duration allocation to persisted stages.

    Stage code is not isolated into separate OS processes, so process CPU is
    direct at the wake level and duration-allocated within that wake.  The
    label prevents the UI from presenting this as a separate direct reading.
    """
    total_cpu = float(run_usage.get("cpu_total_ms") or 0.0)
    durations = [max(0.0, float(row.get("duration_ms") or 0.0)) for row in stage_trace]
    total_duration = sum(durations)
    if total_cpu <= 0 or total_duration <= 0:
        return stage_trace
    result: list[dict[str, object]] = []
    for row, duration in zip(stage_trace, durations):
        copied = dict(row)
        copied["resource_usage"] = {
            "measurement_scope": run_usage.get("measurement_scope", "orchestrator_sandbox"),
            "cpu_total_ms": round(total_cpu * duration / total_duration, 3),
            "allocation_method": "duration_proportional",
        }
        result.append(copied)
    return result
