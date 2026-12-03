"""SimulatedPosition — one agent position as it crosses between processes.

The control plane writes it (``agents.settlement`` books every open and close)
and pushes the open book to the dispatcher; the sandbox holds the
``decision_view`` projection of it between wakes and decides from that. One
definition, so a column one side writes is a column the other can read.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from contracts.markets import optional_float, simulate_pnl

DEFAULT_STAKE_USD = 100.0  # fallback only when Kelly stake is unavailable


def _now_ms() -> int:
    return int(time.time() * 1000)


# What the sandbox's in-memory book actually needs to decide on. Everything
# else a SimulatedPosition carries (P&L history, provenance, decision ids, the
# now-vestigial last_mark_price/last_checked_at — the worker's book check
# prices every open position itself every wake) lives only in the DB, which
# the control plane writes. Kept as a
# module-level constant, not a class attribute, so the worker and the control
# plane can share one definition without importing the dataclass itself.
DECISION_FIELDS: frozenset[str] = frozenset(
    {
        "position_id",
        "condition_id",
        "slug",
        "status",
        "side",
        "entry_price",
        "stake_usd",
        "entry_at",
        "entry_thesis",
        # The position's opening context belongs to the book, too.  A later
        # headline may be unrelated, so the reserved worker needs to see the
        # headline that originally caused this entry alongside its rationale.
        "entry_event_headline",
        "title",
        "exit_plan",
        "trigger_id",
        "token_id",
        "exchange_order_id",
        "target_sell_order_id",
        "live_order_status",
        "shares",
        "idempotency_key",
        # What the agent believed when it opened this. Not "state the agent
        # decides on" in the narrow sense — it decides nothing by reading them
        # — but without them the book gives it no anchor to its own prior
        # judgement, so every wake re-derives p and confidence from scratch.
        # That re-derivation is the churn: a fresh draw of a noisy estimate,
        # re-tested against the entry bar. See prompts.open_book_block.
        "entry_estimated_probability",
        "entry_confidence",
        # ``current_conviction`` starts at the entry confidence and is revised
        # by a book-worker adjustment when the agent's view changes.
        "current_conviction",
        # Conviction is the *reason* the agent is in this position, not only a
        # number. ``entry_thesis`` is frozen at entry for the audit;
        # ``current_thesis`` is the live one the reserved book worker revises,
        # and it has to be in DECISION_FIELDS or the sandbox's slim book never
        # carries the revision back and every wake re-argues from the original.
        "current_thesis",
        "conviction_updated_at",
        "conviction_run_id",
        # The memory entity and path the entry was scoped by (see
        # ``memory_path_condition``). A book wake re-checks it against the
        # memory as it is now, so a position whose path broke is flagged.
        "memory_path",
    }
)

MEMORY_PATH_CONDITION = "memory_path"


def memory_path_condition(memory_path: Any) -> dict[str, Any] | None:
    """The ``entry_conditions`` element that books an entry's memory path.

    Booked inside the existing ``entry_conditions`` list, not a new column, so
    positions persist the same way before and after a schema change. A path
    marked ``outside_memory`` (an entry a medium or high memory temperature let
    through outside memory) is booked too, so it is not read as missing.
    """
    if not _is_booked_path(memory_path):
        return None
    return {"type": MEMORY_PATH_CONDITION, **memory_path}


def _is_booked_path(memory_path: Any) -> bool:
    return isinstance(memory_path, dict) and bool(
        memory_path.get("scope_node") or memory_path.get("outside_memory")
    )


def memory_path_of(row: dict[str, Any]) -> dict[str, Any] | None:
    """A row's booked memory path, from either shape it may arrive in."""
    direct = row.get("memory_path")
    if _is_booked_path(direct):
        return dict(direct)
    for condition in row.get("entry_conditions") or []:
        if isinstance(condition, dict) and condition.get("type") == MEMORY_PATH_CONDITION:
            return {k: v for k, v in condition.items() if k != "type"}
    return None


def decision_view(row: dict[str, Any]) -> dict[str, Any]:
    """Project a position row down to :data:`DECISION_FIELDS`.

    Always returns exactly these keys, defaulting an absent one to
    ``None`` rather than dropping it — the book's shape should be uniform
    regardless of which upstream row (a full DTO dump, an already-slim local
    row, a patch) it was built from.
    """
    view = {key: row.get(key) for key in DECISION_FIELDS}
    view["memory_path"] = memory_path_of(row)
    return view


#: ``lifecycle_events`` type of one linked reasoning version of a position.
#: v1 is the run that opened it; every later version is a book-worker revision
#: that changed the thesis, conviction or exit plan. Other consumers of
#: ``lifecycle_events`` filter on their own ``type``/keys, so these ride along.
THESIS_REVISION = "thesis_revision"


def thesis_revisions(events: Any) -> list[dict[str, Any]]:
    """The reasoning versions in a position's ``lifecycle_events``, oldest first."""
    return [
        e for e in events or []
        if isinstance(e, dict) and e.get("type") == THESIS_REVISION
    ]


def _revision(
    version: int, *, run_id: str, at: Any, thesis: str, conviction: Any, exit_plan: Any
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "type": THESIS_REVISION,
        "version": version,
        "run_id": str(run_id or ""),
        "at": at,
        "thesis": str(thesis or ""),
        "conviction": conviction,
    }
    if exit_plan is not None:
        entry["exit_plan"] = list(exit_plan)
    return entry


@dataclass
class SimulatedPosition:
    user_id: str
    agent_id: str
    condition_id: str
    title: str = ""
    slug: str = ""
    market_url: str | None = None
    platform: str = "Polymarket"
    side: str = "yes"
    stake_usd: float = DEFAULT_STAKE_USD
    status: str = "open"  # open | closed
    entry_price: float | None = None
    entry_at: int = field(default_factory=_now_ms)
    entry_thesis: str = ""
    entry_event_headline: str = ""
    entry_conditions: list[dict[str, Any]] = field(default_factory=list)
    exit_plan: list[dict[str, Any]] = field(default_factory=list)
    exit_price: float | None = None
    exit_at: int | None = None
    exit_reason: str = ""
    exit_criteria_met: list[dict[str, Any]] = field(default_factory=list)
    lifecycle_events: list[dict[str, Any]] = field(default_factory=list)
    realized_pnl_usd: float | None = None
    realized_pnl_pct: float | None = None
    source_goal: str = ""
    last_mark_price: float | None = None
    last_checked_at: int | None = None
    position_id: str = field(default_factory=lambda: f"sim-{uuid.uuid4().hex[:12]}")
    trigger_id: str = ""
    entry_run_id: str = ""
    exit_run_id: str = ""
    current_conviction: float | None = None
    #: The live "why I am in this", revised by a book-worker adjustment.
    #: Seeded from ``entry_thesis`` so a fresh row is never blank.
    current_thesis: str = ""
    conviction_updated_at: str = ""
    conviction_run_id: str = ""
    position_version: int = 1
    # Entry-time snapshot for calibration tracking (analytics.calibration) —
    # never updated after open. Side-relative, same convention as
    # MarketEntry.estimated_probability (see loop.decision._fill_metrics).
    entry_estimated_probability: float | None = None
    entry_confidence: float | None = None
    tags: list[str] = field(default_factory=list)
    token_id: str = ""
    exchange_order_id: str = ""
    target_sell_order_id: str = ""
    live_order_status: str = ""
    shares: float | None = None
    idempotency_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def clear_target_sell(self) -> None:
        """Empty the take-profit order id, and say the next save means it.

        A stored row only changes in the columns a save names, and an empty id
        is normally left out: a snapshot read before another path placed a sell
        must not erase it. A caller that really emptied the id (it cancelled
        that sell) clears it here, so the save writes the empty value. Not a
        field: it is never stored or sent.
        """
        self.target_sell_order_id = ""
        self._target_cleared = True

    def reasoning_versions(self) -> list[dict[str, Any]]:
        """Linked reasoning versions, oldest first: v1 is the entry run.

        Rows revised before versions were recorded have none stored; they get
        v1 (the entry) and, when a later run revised the conviction, a v2 that
        names it, so the panel shows what the row can still prove.
        """
        stored = thesis_revisions(self.lifecycle_events)
        if stored:
            return stored
        if not self.conviction_run_id or self.conviction_run_id == self.entry_run_id:
            return []
        return [
            _revision(
                1, run_id=self.entry_run_id, at=self.entry_at, thesis=self.entry_thesis,
                conviction=self.entry_confidence, exit_plan=None,
            ),
            _revision(
                2, run_id=self.conviction_run_id, at=self.conviction_updated_at,
                thesis=self.current_thesis, conviction=self.current_conviction,
                exit_plan=self.exit_plan,
            ),
        ]

    def revised_events(
        self,
        *,
        run_id: str,
        at: Any,
        thesis: str | None = None,
        conviction: Any = None,
        exit_plan: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]] | None:
        """``lifecycle_events`` with this revision added, or ``None`` if it changes nothing.

        ``None`` for a field means "leave it alone". Two revisions by the same
        run (an adjust per position in one wake, or a replay) are one version.
        Call before the position's own fields are overwritten: the first
        revision seeds v1 from the entry values still on the row.
        """
        new_thesis = (thesis or "").strip() or self.current_thesis or self.entry_thesis
        new_conviction = self.current_conviction if conviction is None else conviction
        new_plan = self.exit_plan if exit_plan is None else list(exit_plan)
        if (
            new_thesis == (self.current_thesis or self.entry_thesis)
            and new_conviction == self.current_conviction
            and new_plan == self.exit_plan
        ):
            return None
        events = list(self.lifecycle_events or [])
        seen = thesis_revisions(events)
        if not seen:
            seen = self.reasoning_versions()
            if not seen:
                seen = [
                    _revision(
                        1, run_id=self.entry_run_id, at=self.entry_at,
                        thesis=self.entry_thesis, conviction=self.entry_confidence,
                        exit_plan=self.exit_plan,
                    )
                ]
            events.extend(seen)
        entry = _revision(
            len(seen) + 1, run_id=run_id, at=at, thesis=new_thesis,
            conviction=new_conviction, exit_plan=new_plan,
        )
        last = seen[-1]
        if run_id and last.get("run_id") == run_id and last.get("version", 0) > 1:
            entry["version"] = last["version"]
            events = [e for e in events if e is not last]
        events.append(entry)
        return events

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SimulatedPosition":
        return cls(
            position_id=str(raw.get("position_id") or raw.get("id") or f"sim-{uuid.uuid4().hex[:12]}"),
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            condition_id=str(raw.get("condition_id") or "").strip().lower(),
            title=str(raw.get("title") or ""),
            slug=str(raw.get("slug") or ""),
            market_url=(
                str(raw.get("market_url")).strip()
                if raw.get("market_url") not in (None, "")
                else None
            ),
            platform=str(raw.get("platform") or "Polymarket"),
            side=str(raw.get("side") or "yes"),
            stake_usd=float(raw.get("stake_usd") or DEFAULT_STAKE_USD),
            status=str(raw.get("status") or "open"),
            entry_price=raw.get("entry_price"),
            entry_at=int(raw.get("entry_at") or _now_ms()),
            entry_thesis=str(raw.get("entry_thesis") or ""),
            entry_event_headline=str(raw.get("entry_event_headline") or ""),
            entry_conditions=list(raw.get("entry_conditions") or []),
            exit_plan=list(raw.get("exit_plan") or []),
            exit_price=raw.get("exit_price"),
            exit_at=raw.get("exit_at"),
            exit_reason=str(raw.get("exit_reason") or ""),
            exit_criteria_met=list(raw.get("exit_criteria_met") or []),
            lifecycle_events=list(raw.get("lifecycle_events") or []),
            realized_pnl_usd=raw.get("realized_pnl_usd"),
            realized_pnl_pct=raw.get("realized_pnl_pct"),
            source_goal=str(raw.get("source_goal") or ""),
            last_mark_price=raw.get("last_mark_price"),
            last_checked_at=raw.get("last_checked_at"),
            trigger_id=str(raw.get("trigger_id") or ""),
            entry_run_id=str(raw.get("entry_run_id") or ""),
            exit_run_id=str(raw.get("exit_run_id") or ""),
            current_conviction=raw.get("current_conviction"),
            current_thesis=str(
                raw.get("current_thesis") or raw.get("entry_thesis") or ""
            ),
            conviction_updated_at=str(raw.get("conviction_updated_at") or ""),
            conviction_run_id=str(raw.get("conviction_run_id") or ""),
            position_version=int(raw.get("position_version") or 1),
            entry_estimated_probability=raw.get("entry_estimated_probability"),
            entry_confidence=raw.get("entry_confidence"),
            tags=list(raw.get("tags") or []),
            token_id=str(raw.get("token_id") or ""),
            exchange_order_id=str(raw.get("exchange_order_id") or ""),
            target_sell_order_id=str(raw.get("target_sell_order_id") or ""),
            live_order_status=str(raw.get("live_order_status") or ""),
            shares=optional_float(raw.get("shares")),
            idempotency_key=str(raw.get("idempotency_key") or ""),
        )

    def unrealized_pnl(self) -> tuple[float | None, float | None]:
        if self.status != "open" or self.entry_price is None or self.last_mark_price is None:
            return None, None
        return simulate_pnl(
            side=self.side,
            entry_price=self.entry_price,
            exit_price=self.last_mark_price,
            stake_usd=self.stake_usd,
        )

    def decision_view(self) -> dict[str, Any]:
        """Project this position down to what the agent decides on.

        This is the shape the sandbox's in-memory book holds between wakes —
        everything else (P&L history, provenance, exit_run_id, ...) lives
        in the DB, which the control plane writes, not in the book itself.
        See :data:`DECISION_FIELDS`.
        """
        return decision_view(self.to_dict())

    def to_market_panel_dict(self) -> dict[str, Any]:
        """Merge watchlist + simulation fields for the open-markets panel."""
        payload: dict[str, Any] = {
            "condition_id": self.condition_id,
            "title": self.title,
            "slug": self.slug,
            "market_url": self.market_url,
            "platform": self.platform,
            "last_price": self.last_mark_price,
            "last_checked_at": self.last_checked_at,
            "simulation": {
                "position_id": self.position_id,
                "status": self.status,
                "side": self.side,
                "stake_usd": self.stake_usd,
                "entry_price": self.entry_price,
                "entry_at": self.entry_at,
                "entry_thesis": self.entry_thesis,
                "entry_conditions": self.entry_conditions,
                "exit_plan": self.exit_plan,
                "exit_price": self.exit_price,
                "exit_at": self.exit_at,
                "exit_reason": self.exit_reason,
                "exit_criteria_met": self.exit_criteria_met,
                "realized_pnl_usd": self.realized_pnl_usd,
                "realized_pnl_pct": self.realized_pnl_pct,
                "entry_run_id": self.entry_run_id,
                "exit_run_id": self.exit_run_id,
                # Side-relative, frozen at entry: the panel's Estimated and
                # Edge when the entry run itself is not loaded.
                "entry_estimated_probability": self.entry_estimated_probability,
            },
        }
        upnl_usd, upnl_pct = self.unrealized_pnl()
        if upnl_usd is not None:
            payload["simulation"]["unrealized_pnl_usd"] = upnl_usd
            payload["simulation"]["unrealized_pnl_pct"] = upnl_pct
        # Live execution state, so the panel can distinguish a filled position
        # from an order that is still resting or awaiting settlement. Attached
        # only when set, which keeps a paper payload byte-identical.
        for key, value in (
            ("live_order_status", self.live_order_status),
            ("exchange_order_id", self.exchange_order_id),
            ("token_id", self.token_id),
            ("shares", self.shares),
        ):
            if value not in (None, "", 0):
                payload["simulation"][key] = value
        # Linked reasoning versions (v1 = entry run). Only once a revision exists,
        # so a position never revised keeps its payload byte-identical.
        versions = self.reasoning_versions()
        if len(versions) > 1:
            payload["simulation"]["thesis_revisions"] = versions
        return payload
