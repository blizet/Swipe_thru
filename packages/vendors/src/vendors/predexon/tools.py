"""Predexon Data & Signals capability for the unified MCP.

Six separate tools — one per Predexon capability:

- ``find_markets``            keyword search, reverse-umbrella scoped -> cards by 24h volume
- ``get_market_snapshot``     Explore expand pack (card + context)
- ``get_smart_money_context`` smart-money positioning + top holders
- ``get_wallet_overview``     Explore wallet detail (incl. similar wallets)
- ``scan_smart_activity``     ranked smart-wallet market radar
- ``get_event_bundle``        event ladder with normalized child markets

Heavy lifting reuses Predexon helpers in ``predexon``; nothing here talks
HTTP directly.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Awaitable, Callable

from vendors.predexon.client import (
    _plausible_condition_id,
    enrich_market_from_charts,
    enrich_market_snapshot_metrics,
    fetch_normalized_polymarket_keyset,
    fetch_market_by_condition_id,
    filter_tradeable_open_markets,
    get_polymarket_event_bundles,
    get_polymarket_market_leaderboard,
    get_polymarket_smart_activity,
    get_polymarket_smart_money,
    get_polymarket_top_holders,
    markets_from_unified_search,
    normalize_raw_markets,
    polymarket_markets_keyset,
    polymarket_unified_search,
)
from vendors.predexon.reverse_umbrella import (
    dominant_observed_umbrella,
    market_query_candidates,
)
from vendors.predexon.smart_money_tools import fetch_market_context
from vendors.predexon.wallet_tools import fetch_wallet_detail

from vendors.envelope import err, ok, timed_out
from vendors.transport import classify_exception, record_cache_hit, record_span

_MAX_MARKETS = 50
_SAMPLE_LIMIT = 50
# Every candidate a 4-word query yields, its last word included.
_MAX_QUERY_CANDIDATES = 4
# Under this sort Predexon's keyset ``search`` is a literal, in-order title
# match that answers in ~0.5s. ``relevance`` tokenizes the words instead but
# takes 4-5s per multi-word query, which outlived every deadline in front of
# it and turned 3-4 word searches into empty successes.
_SEARCH_SORT = "volume_1d"
# Predexon's own condition_id-filter cap (see predexon.client._as_id_list).
_SNAPSHOT_CHUNK = 50
# Inner deadline must fire before the outer ones so a slow wave returns what it
# already holds instead of being cut down to nothing: inner 10s < heavy-band
# server deadline 11s (services/unified-mcp/src/main.py) < heavy-band worker
# client deadline 12s (unified_mcp/client.py). A keyset wave lands in about a
# second; the headroom is for the reserved unified-search fallback below. At
# 6/7/8s roughly one call in ten still came back empty, so the chain moved up
# together.
#
# Clamped to one second under that server deadline whatever the environment
# says: FIND_MARKETS_DEADLINE_S=12 once shipped to Unified MCP, so every search
# that ran past 7s was cut by the server to an empty timeout, and about one
# find_markets call in five came back with nothing at all.
def _env_seconds(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def find_markets_deadline_s() -> float:
    return max(
        1.0,
        min(
            _env_seconds("FIND_MARKETS_DEADLINE_S", 10.0),
            _env_seconds("MCP_SERVER_TIMEOUT_HEAVY_S", 11.0) - 1.0,
        ),
    )


_FIND_MARKETS_DEADLINE_S = find_markets_deadline_s()
# Past this, the most specific non-empty result already in hand is answer
# enough: a narrower candidate or an umbrella refinement still running is cut
# rather than waited on, and the answer is marked partial and says which.
_FIND_MARKETS_SOFT_DEADLINE_S = 3.0
# The tail of the one deadline that belongs to the unified-search fallback, so
# a slow keyset wave can never starve it. It starts once every keyset candidate
# came back empty, or at the latest here. One Predexon request's budget.
_FALLBACK_RESERVE_S = 2.5
# Discovery reads repeat across the agents of one wake burst. Prices are never
# read through this: snapshots and settlement fetch fresh.
_DISCOVERY_CACHE_TTL_S = 30.0


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _market_key(market: dict[str, Any]) -> str:
    return _clean(
        market.get("conditionId")
        or market.get("condition_id")
        or market.get("slug")
        or market.get("market_slug")
        or market.get("question")
    ).lower()


def _dedupe_markets(markets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for market in markets:
        if not isinstance(market, dict):
            continue
        key = _market_key(market)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(market)
    return out


def _volume_1d(market: dict[str, Any]) -> float:
    """What the market traded in the last day — never the lifetime fallback
    ``volume24hr`` borrows for thin markets."""
    metrics = market.get("rollingMetrics")
    try:
        return float((metrics.get("volume_1d") if isinstance(metrics, dict) else 0) or 0)
    except (TypeError, ValueError):
        return 0.0


class _Branch:
    """One candidate query against one endpoint, running as its own task.

    ``sample`` holds the literal-search rows the moment they land, before any
    umbrella refinement, so a refinement that errors or is still running when
    time is up never takes the sample down with it. ``sampled`` resolves at
    that moment, which is what lets the waiter react to it.
    """

    def __init__(
        self,
        candidate: str,
        kind: str,
        run: Callable[["_Branch"], Awaitable[list[dict[str, Any]]]],
    ) -> None:
        loop = asyncio.get_running_loop()
        self.candidate = candidate
        self.kind = kind
        self.sample: list[dict[str, Any]] = []
        # Why this branch's own answer is degraded ("" when it is not).
        self.reason = ""
        self.sampled: asyncio.Future[None] = loop.create_future()
        self._started = loop.time()
        self.elapsed_ms: float | None = None
        self.task = asyncio.ensure_future(run(self))
        self.task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Future) -> None:
        self.elapsed_ms = (task.get_loop().time() - self._started) * 1000.0

    def land(self, rows: list[dict[str, Any]]) -> None:
        self.sample = rows
        if not self.sampled.done():
            self.sampled.set_result(None)

    @property
    def error(self) -> BaseException | None:
        if not self.task.done() or self.task.cancelled():
            return None
        return self.task.exception()

    @property
    def rows(self) -> list[dict[str, Any]]:
        """Final rows; empty while running and after a failure."""
        if not self.task.done() or self.task.cancelled() or self.error is not None:
            return []
        return list(self.task.result() or [])

    def outcome(self) -> str:
        """``rows`` / ``empty`` / a failure class / ``cut`` (still running)."""
        if not self.task.done() or self.task.cancelled():
            return "cut"
        if self.error is not None:
            return classify_exception(self.error)
        return "rows" if self.rows else "empty"


async def _keyset_chain(branch: _Branch, *, limit: int) -> list[dict[str, Any]]:
    """Literal sample, then a scoped umbrella retry if a dominant tag is observed.

    The retry only sharpens an answer already in hand, so it is optional: when
    it fails, the sample stands and the branch says why.
    """
    raw = await fetch_normalized_polymarket_keyset(
        search=branch.candidate,
        sort=_SEARCH_SORT,
        limit=max(limit, _SAMPLE_LIMIT),
        min_trades_1d=0,
        cache_ttl_s=_DISCOVERY_CACHE_TTL_S,
    )
    if not raw:
        return []
    sample = _dedupe_markets(raw)
    branch.land(sample)
    umbrella = dominant_observed_umbrella(raw)
    if not umbrella:
        return sample
    try:
        scoped = await fetch_normalized_polymarket_keyset(
            tags=[umbrella],
            search=branch.candidate,
            sort=_SEARCH_SORT,
            limit=max(limit, _SAMPLE_LIMIT),
            min_trades_1d=0,
            cache_ttl_s=_DISCOVERY_CACHE_TTL_S,
        )
    except Exception as exc:  # noqa: BLE001 - the sample is still the answer
        timed = classify_exception(exc) == "timeout"
        branch.reason = "refinement_timeout" if timed else "refinement_failed"
        return sample
    return _dedupe_markets(scoped) or sample


async def _unified_chain(branch: _Branch) -> list[dict[str, Any]]:
    """Last-resort market discovery on Predexon's unified search API."""
    payload = await polymarket_unified_search(
        branch.candidate,
        types="markets",
        limit=_SAMPLE_LIMIT,
        cache_ttl_s=_DISCOVERY_CACHE_TTL_S,
    )
    return _dedupe_markets(
        filter_tradeable_open_markets(normalize_raw_markets(markets_from_unified_search(payload)))
    )


def _pick(branches: list[_Branch], *, cut: bool) -> tuple[list[dict[str, Any]], str] | None:
    """The answer the branches in hand already decide, most specific first.

    Before the soft deadline a running branch blocks every broader one: it may
    still answer. Once ``cut``, a running branch is passed over unless its
    literal sample has landed. Returns ``(rows, reason)``, where an empty
    reason is a complete answer, or None while the answer is still open.
    """
    passed_over = ""
    for branch in branches:
        if branch.task.done():
            if branch.error is not None:
                passed_over = passed_over or "candidate_failed"
                continue
            rows = branch.rows
            if rows:
                return rows, branch.reason or passed_over
            continue
        if not cut:
            return None
        if branch.sample:
            return branch.sample, "refinement_timeout"
        passed_over = "narrower_pending"
    return None


def _waitables(branches: list[_Branch]) -> set[asyncio.Future]:
    waiting: set[asyncio.Future] = set()
    for branch in branches:
        if branch.task.done():
            continue
        waiting.add(branch.task)
        if not branch.sampled.done():
            waiting.add(branch.sampled)
    return waiting


@dataclass
class _Search:
    """How one reverse-umbrella search ended, before it becomes an envelope."""

    status: str  # complete | empty | partial | timeout | error
    rows: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""
    exc: BaseException | None = None
    branches: list[_Branch] = field(default_factory=list)

    @classmethod
    def deadline(cls, branches: list[_Branch], *, fallback_ran: bool) -> "_Search":
        """The hard deadline: whatever landed travels as partial data."""
        picked = _pick(branches, cut=True)
        if picked is not None:
            rows, reason = picked
            return cls("timeout", rows, reason or "deadline", branches=branches)
        # Never silent: a fallback that could not run is named, not skipped.
        reason = "fallback_timeout" if fallback_ran else "fallback_skipped"
        return cls("timeout", [], reason, branches=branches)

    @classmethod
    def exhausted(cls, branches: list[_Branch], keyset: list[_Branch]) -> "_Search":
        """Every branch finished and none found a market."""
        failures = [b.error for b in branches if b.error is not None]
        if keyset and all(b.error is not None for b in keyset):
            # The primary search never answered; an empty fallback cannot stand
            # in for it, so this is the keyset's failure, class and all.
            return cls("error", exc=keyset[0].error, branches=branches)
        if failures:
            return cls("partial", [], "candidate_failed", branches=branches)
        return cls("empty", branches=branches)


async def _reverse_umbrella_search(
    query: str,
    *,
    limit: int,
    deadline_s: float,
) -> _Search:
    """Candidate waves under one deadline: keyset first, then unified search.

    Every candidate runs at once and is read most specific first, waking on
    whichever lands next: the most specific non-empty answer returns as soon
    as every narrower candidate came back empty. At the soft deadline the most
    specific non-empty result in hand returns, marked partial; until the hard
    deadline anything that lands returns the same way. The unified-search
    fallback runs only while no keyset candidate holds a market, in the tail
    of the deadline reserved for it, or earlier once every keyset candidate
    came back empty.
    """
    candidates = market_query_candidates(
        query,
        max_words=4,
        max_candidates=_MAX_QUERY_CANDIDATES,
    )
    if not candidates:
        return _Search("empty")
    loop = asyncio.get_running_loop()
    now = loop.time()
    hard = now + deadline_s
    soft = now + _FIND_MARKETS_SOFT_DEADLINE_S
    fallback_at = hard - min(_FALLBACK_RESERVE_S, deadline_s / 2)
    keyset = [
        _Branch(candidate, "keyset", partial(_keyset_chain, limit=limit))
        for candidate in candidates
    ]
    fallback: list[_Branch] = []
    try:
        while True:
            now = loop.time()
            branches = keyset + fallback
            picked = _pick(branches, cut=now >= soft)
            # A complete answer is never turned into a timeout; a degraded one
            # at the deadline is.
            if picked is not None and (not picked[1] or now < hard):
                rows, reason = picked
                return _Search("partial" if reason else "complete", rows, reason, branches=branches)
            if now >= hard:
                return _Search.deadline(branches, fallback_ran=bool(fallback))
            keyset_holds_markets = any(b.rows or b.sample for b in keyset)
            if not fallback and not keyset_holds_markets and (
                now >= fallback_at or all(b.task.done() for b in keyset)
            ):
                fallback = [_Branch(candidate, "unified", _unified_chain) for candidate in candidates]
                branches = keyset + fallback
            waiting = _waitables(branches)
            if not waiting:
                return _Search.exhausted(branches, keyset)
            wake = min(t for t in (soft, fallback_at, hard) if t > now)
            await asyncio.wait(waiting, timeout=wake - now, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for branch in keyset + fallback:
            if not branch.task.done():
                branch.task.cancel()
            elif not branch.task.cancelled():
                branch.task.exception()  # retrieved, so a passed-over failure is not logged as lost


def _find_markets_envelope(search: _Search, *, limit: int) -> dict[str, Any]:
    tool = "find_markets"
    # Keyset rows already arrive in this order; unified-search rows do not.
    rows = sorted(search.rows, key=lambda m: -_volume_1d(m))[:limit]
    if search.status == "timeout":
        return timed_out(tool, partial_data=rows, reason=search.reason)
    if search.status == "error" and search.exc is not None:
        return err(tool, str(search.exc), exc=search.exc)
    return ok(tool, rows, status=search.status, reason=search.reason or None)


def _record_find_markets_span(
    envelope: dict[str, Any],
    branches: list[_Branch],
    *,
    duration_ms: float,
    cache_state: str,
) -> None:
    """End-to-end duration, the outcome, and each branch's provider time."""
    rows = envelope.get("data") if envelope.get("success") else envelope.get("partial_data")
    record_span(
        "vendor.find_markets",
        duration_ms,
        {
            "vendor.provider": "predexon",
            "vendor.operation": "find_markets",
            "vendor.cache_state": cache_state,
            "find_markets.status": str(envelope.get("status") or ""),
            "find_markets.reason": str(envelope.get("reason") or ""),
            "find_markets.rows": len(rows) if isinstance(rows, list) else 0,
            "find_markets.branch_kinds": [b.kind for b in branches],
            "find_markets.branch_candidates": [b.candidate for b in branches],
            "find_markets.branch_outcomes": [b.outcome() for b in branches],
            "find_markets.branch_ms": [
                round(b.elapsed_ms, 3) if b.elapsed_ms is not None else -1.0 for b in branches
            ],
        },
    )


async def _find_markets_once(query: str, limit: int) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        search = await _reverse_umbrella_search(
            query,
            limit=limit,
            deadline_s=_FIND_MARKETS_DEADLINE_S,
        )
    except Exception as exc:  # noqa: BLE001
        return err("find_markets", str(exc), exc=exc)
    envelope = _find_markets_envelope(search, limit=limit)
    _record_find_markets_span(
        envelope,
        search.branches,
        duration_ms=(loop.time() - started) * 1000.0,
        cache_state="miss",
    )
    return envelope


# One running search per (event loop, normalized arguments). The key keeps word
# order: Predexon's search is a literal, in-order title match, so a reordered
# query is a different question upstream.
_find_markets_inflight: dict[tuple[int, str], asyncio.Task[dict[str, Any]]] = {}


async def find_markets(
    *,
    query: str = "",
    tags: list[str] | None = None,
    sort: str | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Search open Polymarket markets through reverse-umbrella retrieval,
    ordered by 24-hour volume.

    The default is deliberately broad. Callers overwhelmingly take it rather
    than choosing a number, so it sets the real discovery breadth of the whole
    system: a default of 8 produced wakes that considered four markets.

    Always answers within ``_FIND_MARKETS_DEADLINE_S``, so Unified MCP never
    has to cut it down to nothing. ``status`` says how complete the answer is;
    a deadline hit is a ``timeout`` failure whose ``partial_data`` holds the
    most specific rows that had landed. An identical call already running in
    this process is joined rather than repeated.
    """
    tool = "find_markets"
    q = _clean(query)
    # Legacy wire parameters, accepted so an older caller does not fail as bad
    # arguments: categories come from observed market matches, and the order is
    # always 24-hour volume.
    del tags, sort
    if len(q) < 3:
        return err(tool, "query must be at least 3 characters")
    try:
        bounded = max(1, min(int(limit), _MAX_MARKETS))
    except (TypeError, ValueError) as exc:
        return err(tool, str(exc), exc=exc)
    loop = asyncio.get_running_loop()
    key = (id(loop), f"{' '.join(q.lower().split())}|{bounded}")
    task = _find_markets_inflight.get(key)
    if task is not None and task.get_loop() is loop and not task.done():
        record_cache_hit("predexon", "find_markets", cache_state="coalesced")
    else:
        task = asyncio.ensure_future(_find_markets_once(q, bounded))
        _find_markets_inflight[key] = task

        def _forget(done: asyncio.Future, key: tuple[int, str] = key) -> None:
            if _find_markets_inflight.get(key) is done:
                del _find_markets_inflight[key]

        task.add_done_callback(_forget)
    # Shielded: one caller giving up must not cancel the search the others joined.
    return dict(await asyncio.shield(task))


async def get_market_snapshot(
    *,
    condition_id: str = "",
    slug: str = "",
    title: str = "",
) -> dict[str, Any]:
    """One market's own numbers: card, prices, open interest, liquidity, timing.

    Market data only. Smart-money positioning, top holders and the market
    leaderboard used to be bolted on here, which made this tool a near-duplicate
    of ``get_smart_money_context`` and cost four extra upstream requests per
    call — including a second fetch of the very market already resolved below.
    Who else is in the trade is a separate question from what the market is
    priced at; ask ``get_smart_money_context`` when that is the question.
    """
    tool = "get_market_snapshot"
    cid = _clean(condition_id)
    s = _clean(slug)
    t = _clean(title)
    if not _plausible_condition_id(cid):
        cid = ""
    if not cid and not s and not t:
        return err(tool, "condition_id, slug, or title is required")
    try:
        market = await fetch_market_by_condition_id(cid, slug=s, title=t)
        if market is None:
            label = cid or s or t
            return err(tool, f"market {label} not found")
        enrich_cid = str(
            market.get("conditionId") or market.get("condition_id") or cid
        ).strip()
        market = await enrich_market_from_charts(market, enrich_cid)
        market = await enrich_market_snapshot_metrics(market, enrich_cid)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)

    return ok(
        tool,
        {
            "condition_id": str(enrich_cid or cid or "").strip(),
            "market": market,
        },
    )


async def _snapshot_chunk_rows(chunk: list[str]) -> list[dict[str, Any]]:
    """Keyset fetch for one chunk, retrying misses as closed/resolved.

    Mirrors ``agent.live_marks._fetch_keyset_for_ids``: ``status="open"`` is
    the only status Predexon's keyset endpoint accepts by default, so a
    condition_id whose market has since resolved or closed needs a second and
    third pass under those statuses before it's genuinely unreadable.
    """
    raw = await polymarket_markets_keyset(condition_id=chunk, status="open", limit=len(chunk))
    found = {
        str(m.get("condition_id") or m.get("conditionId") or "").strip().lower()
        for m in (raw or [])
        if isinstance(m, dict)
    }
    missing = [cid for cid in chunk if cid not in found]
    for status in ("closed", "resolved"):
        if not missing:
            break
        try:
            extra = await polymarket_markets_keyset(
                condition_id=missing, status=status, limit=len(missing)
            )
        except Exception:  # noqa: BLE001
            continue
        raw = list(raw or []) + list(extra or [])
        found |= {
            str(m.get("condition_id") or m.get("conditionId") or "").strip().lower()
            for m in (extra or [])
            if isinstance(m, dict)
        }
        missing = [cid for cid in missing if cid not in found]
    return raw or []


async def get_market_snapshots(*, condition_ids: list[str]) -> dict[str, Any]:
    """Bulk market snapshots for settlement: many condition_ids, chunked 50 per
    request (Predexon's own cap) instead of one call per position.

    Server-only — not offered in any agent's own tool catalog (see
    ``UnifiedTool.server_only``). Settlement mints it into its own wake-local
    capability token without it ever entering the agent's prompt; see
    ``runtime.settlement.market_fetcher``.

    Returns normalized rows — the same shape ``get_market_snapshot`` nests
    under ``market`` — keyed by lowercased condition_id, under ``markets``.
    A condition_id absent from ``markets`` could not be read under any status;
    callers must treat that as "no mark," the same as a single failed
    ``get_market_snapshot`` call, not as a failure of the whole request.
    Per-chunk failures land in ``errors`` (one entry per affected
    condition_id) rather than failing every id in the request.
    """
    tool = "get_market_snapshots"
    ids: list[str] = []
    seen: set[str] = set()
    for raw_cid in condition_ids or []:
        cid = _clean(raw_cid).lower()
        if not cid or cid in seen or not _plausible_condition_id(cid):
            continue
        seen.add(cid)
        ids.append(cid)
    if not ids:
        return err(tool, "condition_ids must contain at least one valid condition_id")

    chunks = [ids[i : i + _SNAPSHOT_CHUNK] for i in range(0, len(ids), _SNAPSHOT_CHUNK)]
    results = await asyncio.gather(
        *(_snapshot_chunk_rows(chunk) for chunk in chunks), return_exceptions=True
    )

    markets: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for chunk, result in zip(chunks, results):
        if isinstance(result, BaseException):
            for cid in chunk:
                errors[cid] = str(result)
            continue
        for market in normalize_raw_markets(result):
            cid = str(market.get("conditionId") or "").strip().lower()
            if cid:
                markets[cid] = market

    return ok(tool, {"markets": markets, "errors": errors})


def _flatten_smart_money_positioning(raw: Any) -> dict[str, Any] | None:
    """Unwrap Predexon's ``{ window, positioning: {…stats} }`` nest for agents/UI."""
    if not isinstance(raw, dict):
        return None
    out = dict(raw)
    inner = out.pop("positioning", None)
    if isinstance(inner, dict):
        out = {**out, **inner}
    return out


def _normalize_top_holders_payload(raw: Any) -> dict[str, Any] | None:
    """Expose holder rows as ``holders`` (Predexon ships them as ``entries``)."""
    if not isinstance(raw, dict):
        return None
    out = dict(raw)
    entries = out.get("entries")
    if "holders" not in out and isinstance(entries, list):
        out["holders"] = entries
    return out


async def get_smart_money_context(
    *,
    condition_id: str,
    window: str = "all_time",
) -> dict[str, Any]:
    """Who is positioned in one market: smart money, top holders, leaderboard.

    Everything about *traders* in a market lives here, so that
    ``get_market_snapshot`` can be purely about the market's own numbers. The
    leaderboard moved here from that tool for the same reason — it describes
    people, not prices.
    """
    tool = "get_smart_money_context"
    cid = _clean(condition_id)
    if not _plausible_condition_id(cid):
        if not cid:
            return err(tool, "condition_id is required")
        return err(
            tool,
            "condition_id must be a full 0x hex id (not a truncated placeholder)",
        )
    positioning, holders, leaderboard = await asyncio.gather(
        get_polymarket_smart_money(cid, window=window),
        get_polymarket_top_holders(cid, limit=10),
        get_polymarket_market_leaderboard(cid, window=window, limit=10),
        return_exceptions=True,
    )
    if (
        isinstance(positioning, Exception)
        and isinstance(holders, Exception)
        and isinstance(leaderboard, Exception)
    ):
        if getattr(positioning, "failure_class", "") == "auth":
            # The key's plan refuses smart money. Polymarket's own leaderboard
            # and holder lists answer most of the question without it.
            from vendors.polymarket import smart as polymarket_smart

            try:
                public = await polymarket_smart.smart_money(cid)
            except Exception:  # noqa: BLE001 - report the plan refusal, the real cause
                public = None
            if public is not None:
                return ok(
                    tool,
                    {
                        "condition_id": cid,
                        "window": "month",
                        "source": "polymarket_public",
                        "positioning": public["positioning"],
                        "top_holders": public["top_holders"],
                        "market_leaderboard": None,
                    },
                )
        return err(tool, str(positioning), exc=positioning)
    return ok(
        tool,
        {
            "condition_id": cid,
            "window": window,
            "positioning": (
                _flatten_smart_money_positioning(positioning)
                if not isinstance(positioning, Exception)
                else None
            ),
            "top_holders": (
                _normalize_top_holders_payload(holders)
                if not isinstance(holders, Exception)
                else None
            ),
            "market_leaderboard": (
                leaderboard if not isinstance(leaderboard, Exception) else None
            ),
        },
    )


_SMART_ACTIVITY_WINDOWS = frozenset({"1d", "7d", "30d", "all_time"})
_SMART_ACTIVITY_SORTS = frozenset(
    {
        "smart_volume",
        "smart_wallet_count",
        "smart_realized_pnl",
        "smart_total_pnl",
        "avg_smart_roi",
    }
)


def _smart_activity_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "condition_id": _clean(row.get("condition_id") or row.get("conditionId")),
        "title": _clean(row.get("title") or row.get("question")),
        "market_slug": _clean(row.get("market_slug") or row.get("slug")),
        "smart_wallet_count": row.get("smart_wallet_count"),
        "smart_volume": row.get("smart_volume"),
        "smart_realized_pnl": row.get("smart_realized_pnl"),
        "smart_total_pnl": row.get("smart_total_pnl"),
        "avg_smart_roi": row.get("avg_smart_roi"),
        "avg_smart_win_rate": row.get("avg_smart_win_rate"),
        "net_buyers_pct": row.get("net_buyers_pct"),
    }


async def scan_smart_activity(
    *,
    window: str = "7d",
    min_realized_pnl: float = 10_000,
    sort_by: str = "smart_volume",
    limit: int = 25,
) -> dict[str, Any]:
    """Rank open markets by the activity of strongly profitable wallets."""
    tool = "scan_smart_activity"
    window_value = _clean(window).lower() or "7d"
    if window_value not in _SMART_ACTIVITY_WINDOWS:
        return err(tool, "window must be one of 1d, 7d, 30d, all_time")
    sort_value = _clean(sort_by).lower() or "smart_volume"
    if sort_value not in _SMART_ACTIVITY_SORTS:
        return err(
            tool,
            "sort_by must be smart_volume, smart_wallet_count, smart_realized_pnl, "
            "smart_total_pnl, or avg_smart_roi",
        )
    try:
        bounded = max(1, min(int(limit), _MAX_MARKETS))
        threshold = max(5_000.0, float(min_realized_pnl))
        payload = await get_polymarket_smart_activity(
            status="open",
            window=window_value,
            sort_by=sort_value,
            limit=bounded,
            min_realized_pnl=threshold,
        )
    except (TypeError, ValueError):
        return err(tool, "min_realized_pnl must be a number")
    except Exception as exc:  # noqa: BLE001
        # Rank by what this month's most profitable wallets hold on Polymarket
        # right now instead. Not only when the key's plan refuses the feed:
        # measured 2026-11-19, Predexon answers a 7d scan in ~18 s, 1d in
        # ~33 s and all_time with a 500, so with the 8 s request budget every
        # call failed and "what are smart wallets buying?" got nothing.
        from vendors.polymarket import smart as polymarket_smart

        try:
            markets = await polymarket_smart.smart_activity(limit=bounded)
        except Exception:  # noqa: BLE001 - report the plan refusal, the real cause
            return err(tool, str(exc), exc=exc)
        return ok(
            tool,
            {
                "window": "month",
                "requested_window": window_value,
                "note": "served from Polymarket's public leaderboard, which only has a month window"
                if window_value != "month"
                else None,
                "source": "polymarket_public",
                "smart_wallet_criteria": {
                    "definition": "among the 30 most profitable Polymarket wallets this month, by realized PnL",
                },
                "markets": markets,
                "pagination": {},
            },
        )

    rows = payload.get("markets") if isinstance(payload, dict) else []
    markets = [_smart_activity_row(row) for row in rows if isinstance(row, dict)]
    pagination = payload.get("pagination") if isinstance(payload, dict) else {}
    criteria = payload.get("smart_wallet_criteria") if isinstance(payload, dict) else {}
    return ok(
        tool,
        {
            "window": window_value,
            "smart_wallet_criteria": criteria if isinstance(criteria, dict) else {},
            "markets": markets[:bounded],
            "pagination": pagination if isinstance(pagination, dict) else {},
        },
    )


def _event_tags(raw_tags: Any) -> list[str]:
    if not isinstance(raw_tags, list):
        return []
    tags: list[str] = []
    for tag in raw_tags[:12]:
        if isinstance(tag, dict):
            label = _clean(tag.get("label") or tag.get("slug") or tag.get("name"))
        else:
            label = _clean(tag)
        if label:
            tags.append(label)
    return tags


def _event_bundle_row(event: dict[str, Any], *, markets_per_event: int) -> dict[str, Any]:
    raw_markets = event.get("markets")
    cards = normalize_raw_markets(raw_markets if isinstance(raw_markets, list) else [])
    cards = filter_tradeable_open_markets(cards)
    cards.sort(
        key=lambda market: (
            -float((market.get("rollingMetrics") or {}).get("volume_1d") or 0),
            -float(market.get("liquidity") or 0),
        )
    )
    image = _clean(event.get("image_url") or event.get("icon_url") or event.get("image") or event.get("icon"))
    if image:
        for card in cards:
            if not _clean(card.get("image")):
                card["image"] = image
    return {
        "event_id": _clean(event.get("id")),
        "event_slug": _clean(event.get("slug")),
        "title": _clean(event.get("title")),
        "image": image,
        "category": _clean(event.get("category")),
        "tags": _event_tags(event.get("tags")),
        "status": _clean(event.get("status")) or "open",
        "end_date": _clean(event.get("end_date")),
        "liquidity_usd": event.get("liquidity_usd"),
        "open_interest_usd": event.get("current_oi_usd"),
        "rolling_metrics": event.get("rolling_metrics")
        if isinstance(event.get("rolling_metrics"), dict)
        else {},
        "markets": cards[:markets_per_event],
    }


async def get_event_bundle(
    *,
    query: str = "",
    event_slug: str = "",
    tag: str = "",
    limit: int = 3,
    markets_per_event: int = 8,
) -> dict[str, Any]:
    """Find open events and return their liquid child-market ladders."""
    tool = "get_event_bundle"
    q = _clean(query)
    slug = _clean(event_slug)
    tag_value = _clean(tag)
    if not any((q, slug, tag_value)):
        return err(tool, "query, event_slug, or tag is required")
    if q and len(q) < 3:
        return err(tool, "query must be at least 3 characters")
    try:
        bounded = max(1, min(int(limit), 20))
        nested_limit = max(1, min(int(markets_per_event), _MAX_MARKETS))
        payload = await get_polymarket_event_bundles(
            query=q,
            event_slug=slug,
            tag=tag_value,
            limit=bounded,
            markets_per_event=nested_limit,
        )
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)

    events = payload.get("events") if isinstance(payload, dict) else []
    rows = [
        _event_bundle_row(event, markets_per_event=nested_limit)
        for event in events
        if isinstance(event, dict)
    ]
    pagination = payload.get("pagination") if isinstance(payload, dict) else {}
    return ok(
        tool,
        {
            "query": q or None,
            "event_slug": slug or None,
            "tag": tag_value or None,
            "events": rows[:bounded],
            "pagination": pagination if isinstance(pagination, dict) else {},
        },
    )


async def get_wallet_overview(
    *,
    address: str,
    include_cluster: bool = False,
) -> dict[str, Any]:
    """Explore-level Polymarket wallet profile, positions, activity, identity, and peers."""
    tool = "get_wallet_overview"
    wallet = _clean(address).lower()
    if not wallet:
        return err(tool, "address is required")
    payload = await fetch_wallet_detail(
        wallet,
        include_similar=True,
        include_cluster=bool(include_cluster),
    )
    if payload.get("error"):
        return err(tool, str(payload["error"]))
    failed = [str(item) for item in payload.get("partial_errors") or [] if str(item).strip()]
    if failed:
        return ok(tool, payload, status="partial", reason="; ".join(failed[:4]), code="partial_data")
    return ok(tool, payload)
