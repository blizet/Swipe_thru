"""Re-read one agent's config after the dispatch path found none.

The dispatcher holds every agent in memory and refills it from Supabase at
boot and on the reconcile tick. Between those ticks an agent can be routed
and unconfigured at once -- a provisioning race, a lost push, a chunk of a
hydrate read that failed. ``handle_trigger`` sees that pair and calls
``request``; this module decides when to go and look again, and what to
conclude when looking again does not help.

**Nothing here is on the wake path.** ``request`` claims a cooldown slot and
returns; the hydrate runs in a background task. A healthy agent never touches
this module at all.

**The hydrate is fleet-wide, so the single flight is fleet-wide too.** Four
hundred events for forty broken agents must produce one read, not forty. The
same gate serves the reconcile tick and the operator's ``action=reload``,
because ``load_into`` ends in two wholesale map swaps and two of those
interleaving is last-writer-wins over every tenant.

**Concluding that an agent is unservable is the dangerous part.** A database
that will not answer looks exactly like nine hundred agents that lost their
config, and the consequence of getting it wrong is pausing a fleet that was
fine. Four independent gates have to agree before one report goes out:

1. the hydrate that observed the miss actually *read* -- ``read_ok``;
2. the miss is not fleet-wide -- see ``_blast_radius_ok``;
3. the same agent missed twice, across two reads a cooldown apart;
4. the process has been up longer than the boot grace.

Any one of them is enough to hold a report back, and holding one back costs
nothing: the agent is already out of memory and the next tick re-adds it the
moment its config returns.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_flag(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes"}


#: Strikes needed before an agent is reported. Two, so a single bad read can
#: never pause anything -- and because the per-agent cooldown guarantees the
#: two strikes came from reads at least that far apart.
STRIKES_TO_REPORT = 2


class ConfigRepair:
    """Coalesces config re-reads and decides when a miss is real."""

    def __init__(
        self,
        *,
        state: Any,
        hydrate: Callable[[], Awaitable[dict[str, Any]]],
        drain: Callable[[str], Any] | None = None,
        reporter: Callable[[str, str], Awaitable[bool]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._state = state
        self._hydrate = hydrate
        self._drain = drain
        self._reporter = reporter
        self._clock = clock if clock is not None else time.time

        self._pending: set[str] = set()
        self._inflight: asyncio.Task[None] | None = None
        self._generation = 0
        self._last_run_s = 0.0
        self._started_at = self._clock()

        self._cooldown: dict[str, float] = {}
        self._strikes: dict[str, int] = {}
        self._reported: dict[str, float] = {}

        self.runs = 0
        self.requests = 0
        self.repaired = 0
        self.dropped = 0
        self.reports_sent = 0
        self.reports_suppressed = 0

        self.cooldown_s = _env_float("CONFIG_REPAIR_COOLDOWN_S", 60.0)
        self.min_interval_s = _env_float("CONFIG_REPAIR_MIN_INTERVAL_S", 5.0)
        self.timeout_s = _env_float("CONFIG_REPAIR_TIMEOUT_S", 20.0)
        self.boot_grace_s = _env_float("CONFIG_REPAIR_BOOT_GRACE_S", 120.0)
        self.report_cooldown_s = _env_float("AGENT_UNSERVABLE_REPORT_COOLDOWN_S", 900.0)
        self.max_reports_per_run = _env_int("AGENT_UNSERVABLE_MAX_PER_RUN", 3)
        self.max_report_fraction = _env_float("AGENT_UNSERVABLE_MAX_FRACTION", 0.10)
        self.report_enabled = _env_flag("AGENT_UNSERVABLE_REPORT_ENABLED", True)

    # --- the wake path's entry point -------------------------------------

    def request(self, agent_id: str) -> None:
        """Ask for ``agent_id``'s config to be re-read. Never blocks, never raises.

        The cooldown is claimed here rather than in the run, so four hundred
        frames for one agent in one second leave one pending entry.
        """
        aid = str(agent_id or "").strip()
        if not aid:
            return
        now = self._clock()
        if now < self._cooldown.get(aid, 0.0):
            return
        self._cooldown[aid] = now + self.cooldown_s
        self._pending.add(aid)
        self.requests += 1
        try:
            self._schedule()
        except RuntimeError:
            # No running loop (a synchronous test, or shutdown). The reconcile
            # tick remains the backstop; the request is already pending.
            logger.debug("repair requested for %s with no running loop", aid)

    def _schedule(self) -> None:
        if self._inflight is not None and not self._inflight.done():
            return
        self._inflight = asyncio.get_running_loop().create_task(self._run_soon())

    async def _run_soon(self) -> None:
        wait = (self._last_run_s + self.min_interval_s) - self._clock()
        if wait > 0:
            await asyncio.sleep(wait)
        await self.run()

    # --- the read --------------------------------------------------------

    async def run(self) -> dict[str, Any]:
        """One hydrate, then resolve whatever was pending when it started."""
        claimed = set(self._pending)
        self._pending.clear()
        self._last_run_s = self._clock()
        self.runs += 1
        self._generation += 1
        try:
            summary = await asyncio.wait_for(self._hydrate(), timeout=self.timeout_s)
        except Exception as exc:  # noqa: BLE001
            # A failed read is not evidence about any agent. Put the requests
            # back so the next tick can try, and conclude nothing.
            logger.warning("config repair hydrate failed: %s", exc)
            self._pending.update(claimed)
            return {"read_ok": False}
        if not isinstance(summary, dict):
            summary = {}
        await self._resolve(claimed, summary)
        return summary

    async def _resolve(self, claimed: set[str], summary: dict[str, Any]) -> None:
        read_ok = bool(summary.get("read_ok", True))
        still_missing: list[str] = []
        for aid in sorted(claimed):
            config = self._state.config_for(aid)
            if config is not None and config.get("config_snapshot"):
                self._strikes.pop(aid, None)
                self.repaired += 1
                if self._drain is not None:
                    try:
                        self._drain(aid)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("drain after repair failed agent=%s: %s", aid, exc)
                continue
            still_missing.append(aid)

        if not still_missing:
            return

        allowed = self._blast_radius_ok(summary, len(still_missing))
        for aid in still_missing:
            strikes = self._strikes.get(aid, 0) + 1
            self._strikes[aid] = strikes
            # Drop on the first strike regardless: holding a config-less agent
            # in memory buys nothing, and the next successful hydrate re-adds
            # it. Reporting is the part that waits for corroboration.
            self._state.drop_agent(aid)
            self.dropped += 1
            if strikes < STRIKES_TO_REPORT:
                logger.info(
                    "agent=%s has no config (strike %d/%d); dropped, not reported",
                    aid,
                    strikes,
                    STRIKES_TO_REPORT,
                )
                continue
            if not read_ok:
                self.reports_suppressed += 1
                logger.warning(
                    "agent=%s has no config but the read did not complete; "
                    "not reporting",
                    aid,
                )
                continue
            if not allowed:
                self.reports_suppressed += 1
                continue
            await self._report(aid)

    def _blast_radius_ok(self, summary: dict[str, Any], missing_now: int) -> bool:
        """False when this looks like one infrastructure fault, not N agent faults."""
        if not self.report_enabled:
            return False
        if self._clock() - self._started_at < self.boot_grace_s:
            logger.info("within boot grace; not reporting %d agent(s)", missing_now)
            return False
        routed = int(summary.get("bindings") or 0)
        declared = int(summary.get("agents_missing_config") or missing_now)
        ceiling = max(self.max_reports_per_run, int(routed * self.max_report_fraction))
        if declared > ceiling:
            logger.error(
                "mass_config_loss: %d of %d routed agents have no config "
                "(ceiling %d) — this is one fault, not %d. Reporting none.",
                declared,
                routed,
                ceiling,
                declared,
            )
            return False
        return True

    async def _report(self, agent_id: str) -> None:
        now = self._clock()
        if now < self._reported.get(agent_id, 0.0):
            self.reports_suppressed += 1
            return
        if self._reporter is None:
            logger.error(
                "agent=%s is unservable (no config after %d reads) and no "
                "reporter is configured",
                agent_id,
                STRIKES_TO_REPORT,
            )
            return
        self._reported[agent_id] = now + self.report_cooldown_s
        try:
            sent = await self._reporter(agent_id, "config_snapshot_missing")
        except Exception as exc:  # noqa: BLE001
            logger.warning("unservable report failed agent=%s: %s", agent_id, exc)
            return
        if sent:
            self.reports_sent += 1
            logger.error(
                "agent=%s reported unservable: no config across %d reads",
                agent_id,
                STRIKES_TO_REPORT,
            )

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "runs": self.runs,
            "requests": self.requests,
            "repaired": self.repaired,
            "dropped": self.dropped,
            "reports_sent": self.reports_sent,
            "reports_suppressed": self.reports_suppressed,
            "pending": len(self._pending),
            "report_enabled": self.report_enabled,
        }


__all__ = ["ConfigRepair", "STRIKES_TO_REPORT"]
