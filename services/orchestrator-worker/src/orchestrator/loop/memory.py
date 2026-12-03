"""The operator's memory, loaded once per wake and pinned into every stage.

The agent used to see its operator's memory only as a ``search_memory_graph``
result — evidence like any other, gathered first, so the oldest item in the
window and the first one ``build_window`` evicted once market searches filled
it. In 26 of 34 audited wakes the memory block never reached a prompt whole.

A wake now loads every teaching (the operator's own words: Zep episodes) and
every active fact of each graph in its memory manifest, once, and the prompt
carries them outside anything that can be evicted. The same snapshot answers
the event-relevance probe and multi-hop memory search.

Nothing here decides anything. Memory informs the agent; the agent decides
whether to enter, exit or hold, and sizes as it always has.

Imports stay inside what the worker image ships (``graph.identity``,
``graph.zep_client``, ``graph.graph_retrieval``). ``graph.graph_snapshot`` and
``agents.temporal`` are control-plane modules the image does not copy.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from formatting.untrusted import neutralize_markup

if TYPE_CHECKING:
    from orchestrator.loop.state import WakeState

logger = logging.getLogger(__name__)

STATUS_OFF = "off"  # kill switch, no Zep client, or nothing in the manifest
STATUS_EMPTY = "empty"  # every graph loaded and held nothing
STATUS_LOADED = "loaded"
STATUS_UNAVAILABLE = "unavailable"  # Zep failed and no recent copy existed

# The operator's own node touches most facts (134 of 208 in the audited graph);
# a walk through it reaches nearly everything in two hops. It is never followed,
# and neither is any node this connected.
HUB_LABEL = "User"
HUB_DEGREE = 40
MAX_DEPTH = 3
# Facts one search or probe hands back. The whole memory is pinned anyway; this
# bounds a view of it, not what the agent can see.
MAX_REACHED = 40

_EPISODE_LASTN = 1000
_PAGE_SIZE = 50
_MAX_ITEMS = 5000
# On a Zep error, a copy this recent is served instead of failing the wake.
_STALE_SERVE_S = 900.0

_FETCH_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="operator-memory")


# ---------------------------------------------------------------------------
# What a wake holds
# ---------------------------------------------------------------------------


# Episode sources that are the operator's deliberate teaching. Anything else
# (``chat``) is shown as what the operator discussed, never as truth.
TAUGHT_SOURCES = frozenset({"", "teaching", "thesis"})


@dataclass(frozen=True)
class Teaching:
    """One thing the operator taught, verbatim (whitespace collapsed)."""

    id: str
    uuid: str
    graph_key: str
    created_at: str
    text: str
    # Where the episode came from (``chat.shape.agent.MEMORY_SOURCES``), from
    # its Zep metadata. "" is an episode written before provenance existed; it
    # is treated as taught, as it always was.
    source: str = ""

    @property
    def taught(self) -> bool:
        """Taught on purpose (or legacy): pinned as the operator's truth."""
        return self.source in TAUGHT_SOURCES


@dataclass(frozen=True)
class Fact:
    """One active fact in a memory graph."""

    id: str
    uuid: str
    graph_key: str
    name: str
    text: str
    source: str
    target: str
    created_at: str
    # m- ids of the pinned teachings this fact was extracted from.
    teaching_ids: tuple[str, ...]
    # No source episode at all: the operator wrote it in the graph editor.
    operator_written: bool
    # The edge's ontology attributes (INFLUENCES carries stance, mechanism,
    # confidence…), as canonical JSON so the frozen fact stays hashable.
    attributes_json: str = ""

    @property
    def attributes(self) -> dict[str, Any]:
        if not self.attributes_json:
            return {}
        try:
            value = json.loads(self.attributes_json)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class Reached:
    """A fact a search or probe reached, and how far from what matched."""

    hop: int
    fact: Fact
    via: str = ""


@dataclass
class OperatorMemory:
    status: str = STATUS_OFF
    # One row per graph in priority order: graph_id, priority, source, counts.
    graphs: list[dict[str, Any]] = field(default_factory=list)
    teachings: list[Teaching] = field(default_factory=list)
    facts: list[Fact] = field(default_factory=list)
    # uuid -> (name, labels), for walking the graph and naming what matched.
    nodes: dict[str, tuple[str, tuple[str, ...]]] = field(default_factory=dict)
    # uuid -> "n-…": the short id an agent names an entity by (seeds, paths).
    node_ids: dict[str, str] = field(default_factory=dict)
    error: str = ""
    _index: Any = field(default=None, repr=False, compare=False)
    _scope_index: Any = field(default=None, repr=False, compare=False)

    @property
    def active(self) -> bool:
        return self.status == STATUS_LOADED

    @property
    def stale(self) -> bool:
        return any(bool(g.get("stale")) for g in self.graphs)

    def has_graph(self, zep_user_id: str) -> bool:
        key = str(zep_user_id or "")
        return any(g.get("zep_user_id") == key and g.get("loaded") for g in self.graphs)

    @property
    def ids(self) -> set[str]:
        return {t.id for t in self.teachings} | {f.id for f in self.facts}

    @property
    def digest(self) -> str:
        """Identity of the memory content itself, not of the prompt around it.

        Doctrine wording can change without changing what the agent was taught;
        one byte of a teaching or fact cannot.
        """
        payload = {
            # A source is content too (it decides whether a teaching is truth),
            # but only once set, so a memory written before provenance keeps
            # its digest.
            "teachings": [
                [t.id, t.uuid, t.created_at, t.text, *([t.source] if t.source else [])]
                for t in self.teachings
            ],
            # The edge type and attributes are content too: they decide which
            # way a cause runs, and so what the agent may trade.
            "facts": [
                [f.id, f.uuid, f.text, list(f.teaching_ids), f.operator_written, f.name, f.attributes_json]
                for f in self.facts
            ],
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def node_name(self, uuid: str) -> str:
        row = self.nodes.get(str(uuid or ""))
        return row[0] if row else ""

    def is_hub(self, uuid: str) -> bool:
        return str(uuid or "") in _index(self)[1]

    def node_label(self, uuid: str) -> str:
        """``[n-…] name``, or "your operator" for the hub user node."""
        uuid = str(uuid or "")
        row = self.nodes.get(uuid)
        if row and HUB_LABEL in row[1]:
            return "your operator"
        name = row[0] if row else "?"
        short = self.node_ids.get(uuid, "")
        return f"[{short}] {name}" if short else name

    def node_by_short_id(self, short_id: str) -> str:
        wanted = str(short_id or "").strip().lower().strip("[]")
        for uuid, short in self.node_ids.items():
            if short == wanted:
                return uuid
        return ""

    def to_audit(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "graphs": [
                {k: v for k, v in g.items() if k != "zep_user_id"} for g in self.graphs
            ],
            "teachings": len(self.teachings),
            "teachings_by_source": dict(
                sorted(Counter(t.source or "legacy" for t in self.teachings).items())
            ),
            "facts": len(self.facts),
            "stale": self.stale,
            "digest": self.digest if self.active else "",
            "error": self.error,
        }


@dataclass
class MemoryProbe:
    """What a keyword search of memory on the wake's own words reached."""

    queries: list[str] = field(default_factory=list)
    hops: int = 2
    reached: list[Reached] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)
    error: str = ""
    # Node uuids the event's words matched, best first: the seed hints.
    candidates: list[str] = field(default_factory=list)
    candidate_ids: list[str] = field(default_factory=list)

    def related_ids(self) -> list[str]:
        return [r.fact.id for r in self.reached] + teaching_ids_of(self.reached)

    def to_audit(self) -> dict[str, Any]:
        return {
            "queries": list(self.queries),
            "hops": self.hops,
            "related_ids": self.related_ids(),
            "matched_entities": list(self.matched),
            "seed_candidates": list(self.candidate_ids),
            "search": "local",
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Time and identity
# ---------------------------------------------------------------------------


def _utc(value: Any) -> datetime | None:
    """ISO-8601 to aware UTC; anything unparseable is absent. Mirrors agents.temporal."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def fact_is_active(row: dict[str, Any], now: datetime) -> bool:
    """The precedence ``agents.temporal.TemporalEvaluator`` applies, at ``now``."""
    invalid = _utc(row.get("invalid_at"))
    if invalid is not None and now >= invalid:
        return False
    expired = _utc(row.get("expired_at"))
    if expired is not None and now >= expired:
        return False
    valid = _utc(row.get("valid_at"))
    if valid is not None and now < valid:
        return False
    return True


def _short_ids(uuids: list[str], *, prefix: str) -> dict[str, str]:
    """Six hex chars of each uuid, lengthened only where two would collide."""
    hexes = {
        u: (re.sub(r"[^0-9a-f]", "", u.lower()) or hashlib.sha1(u.encode()).hexdigest())
        for u in dict.fromkeys(uuids)
    }
    out: dict[str, str] = {}
    pending = list(hexes)
    length = 6
    while pending:
        buckets: dict[str, list[str]] = defaultdict(list)
        for u in pending:
            buckets[hexes[u][:length]].append(u)
        pending = []
        for members in buckets.values():
            if len(members) == 1 or length >= max(len(hexes[m]) for m in members):
                for m in members:
                    out[m] = prefix + hexes[m][:length]
            else:
                pending.extend(members)
        length += 2
    return out


# ---------------------------------------------------------------------------
# Fetching and caching
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _RawGraph:
    episodes: tuple[dict[str, Any], ...]
    edges: tuple[dict[str, Any], ...]
    nodes: tuple[dict[str, Any], ...]
    episodes_capped: bool = False


def _not_found(exc: BaseException) -> bool:
    return getattr(exc, "status_code", None) == 404


def _text(value: Any) -> str:
    return str(value or "").strip()


def _episode_rows(zep: Any, uid: str) -> tuple[list[dict[str, Any]], bool]:
    try:
        response = zep.graph.episode.get_by_user_id(uid, lastn=_EPISODE_LASTN)
    except Exception as exc:  # noqa: BLE001
        if _not_found(exc):
            return [], False
        raise
    raw = list(getattr(response, "episodes", None) or [])
    rows: list[dict[str, Any]] = []
    for episode in raw:
        uuid = _text(getattr(episode, "uuid_", None) or getattr(episode, "uuid", None))
        content = _text(getattr(episode, "content", None))
        metadata = getattr(episode, "metadata", None)
        source = _text(metadata.get("source")) if isinstance(metadata, dict) else ""
        if uuid and content:
            rows.append(
                {
                    "uuid": uuid,
                    "content": content,
                    "created_at": _text(getattr(episode, "created_at", None)),
                    "source": source.lower(),
                }
            )
    return rows, len(raw) >= _EPISODE_LASTN


def _paged(fetch: Any, uid: str) -> list[Any]:
    items: list[Any] = []
    cursor: str | None = None
    while len(items) < _MAX_ITEMS:
        take = min(_PAGE_SIZE, _MAX_ITEMS - len(items))
        try:
            batch = (
                fetch(user_id=uid, limit=take, uuid_cursor=cursor)
                if cursor
                else fetch(user_id=uid, limit=take)
            )
        except Exception as exc:  # noqa: BLE001
            if _not_found(exc):
                return items
            raise
        batch = list(batch or [])
        if not batch:
            break
        items.extend(batch)
        if len(batch) < take:
            break
        next_cursor = _text(getattr(batch[-1], "uuid_", None) or getattr(batch[-1], "uuid", None))
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return items


def _edge_rows(zep: Any, uid: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for edge in _paged(zep.graph.edge.get_by_user_id, uid):
        uuid = _text(getattr(edge, "uuid_", None) or getattr(edge, "uuid", None))
        if not uuid:
            continue
        attributes = getattr(edge, "attributes", None)
        rows.append(
            {
                "uuid": uuid,
                "name": _text(getattr(edge, "name", None)),
                "attributes": dict(attributes) if isinstance(attributes, dict) else {},
                "fact": " ".join(_text(getattr(edge, "fact", None)).split()),
                "source": _text(getattr(edge, "source_node_uuid", None)),
                "target": _text(getattr(edge, "target_node_uuid", None)),
                "episodes": tuple(
                    _text(e) for e in (getattr(edge, "episodes", None) or []) if _text(e)
                ),
                "created_at": _text(getattr(edge, "created_at", None)),
                "valid_at": getattr(edge, "valid_at", None),
                "invalid_at": getattr(edge, "invalid_at", None),
                "expired_at": getattr(edge, "expired_at", None),
            }
        )
    return rows


def _node_rows(zep: Any, uid: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for node in _paged(zep.graph.node.get_by_user_id, uid):
        uuid = _text(getattr(node, "uuid_", None) or getattr(node, "uuid", None))
        if uuid:
            rows.append(
                {
                    "uuid": uuid,
                    "name": _text(getattr(node, "name", None)),
                    "labels": tuple(_text(x) for x in (getattr(node, "labels", None) or []) if _text(x)),
                }
            )
    return rows


def _fetch_raw(zep: Any, uid: str) -> _RawGraph:
    episodes = _FETCH_POOL.submit(_episode_rows, zep, uid)
    edges = _FETCH_POOL.submit(_edge_rows, zep, uid)
    nodes = _FETCH_POOL.submit(_node_rows, zep, uid)
    episode_rows, capped = episodes.result()
    return _RawGraph(
        episodes=tuple(episode_rows),
        edges=tuple(edges.result()),
        nodes=tuple(nodes.result()),
        episodes_capped=capped,
    )


@dataclass
class _Slot:
    raw: _RawGraph | None = None
    fetched_at: float = 0.0
    inflight: threading.Event | None = None


_CACHE: dict[str, _Slot] = {}
_CACHE_LOCK = threading.Lock()


def reset_memory_cache() -> None:
    """Forget every cached graph (tests; a process-level global must not leak)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _cached_raw(zep: Any, uid: str, *, ttl_s: float, wait_s: float) -> tuple[_RawGraph, bool]:
    """``(graph, stale)``. One fetch per Zep user at a time, shared by every wake.

    A sandbox runs a research wake and a book wake on the same event at the same
    moment, and up to thirty wakes at once: the first caller fetches, the rest
    wait for it. On a Zep error a copy younger than ``_STALE_SERVE_S`` is served
    and marked stale rather than failing the wake.
    """
    with _CACHE_LOCK:
        slot = _CACHE.setdefault(uid, _Slot())
        if slot.raw is not None and time.monotonic() - slot.fetched_at < ttl_s:
            return slot.raw, False
        waiting = slot.inflight
        if waiting is None:
            slot.inflight = threading.Event()

    if waiting is not None:
        started = time.monotonic()
        waiting.wait(wait_s)
        with _CACHE_LOCK:
            slot = _CACHE.get(uid) or _Slot()
            if slot.raw is not None:
                if slot.fetched_at >= started or time.monotonic() - slot.fetched_at < ttl_s:
                    return slot.raw, False
                if time.monotonic() - slot.fetched_at < _STALE_SERVE_S:
                    return slot.raw, True
        raise RuntimeError("operator memory fetch by a concurrent wake did not complete")

    try:
        raw = _fetch_raw(zep, uid)
    except Exception:
        with _CACHE_LOCK:
            event, slot.inflight = slot.inflight, None
            fallback = (
                slot.raw
                if slot.raw is not None
                and time.monotonic() - slot.fetched_at < _STALE_SERVE_S
                else None
            )
        if event is not None:
            event.set()
        if fallback is not None:
            logger.warning("operator memory refresh failed; serving the last copy uid=%s", uid)
            return fallback, True
        raise
    with _CACHE_LOCK:
        slot.raw = raw
        slot.fetched_at = time.monotonic()
        event, slot.inflight = slot.inflight, None
    if event is not None:
        event.set()
    return raw, False


def _load_timeout_s() -> float:
    from graph.zep_client import zep_request_timeout_s

    return max(5.0, min(30.0, float(zep_request_timeout_s())))


# ---------------------------------------------------------------------------
# Building the snapshot
# ---------------------------------------------------------------------------


def snapshot_from_raw(pairs: list[tuple[Any, tuple[_RawGraph, bool]]], *, now: datetime) -> OperatorMemory:
    """Teachings and active facts of each graph, with stable ids, in priority order.

    ``pairs`` is ``(GraphTarget, (raw graph, stale))`` per graph, already in
    priority order. Ordering inside a graph is ``(created_at, uuid)``, so an
    unchanged graph renders byte-for-byte the same prompt on every wake.
    """
    graphs: list[dict[str, Any]] = []
    episode_rows: list[tuple[str, dict[str, Any]]] = []
    edge_rows: list[tuple[str, dict[str, Any]]] = []
    nodes: dict[str, tuple[str, tuple[str, ...]]] = {}
    for target, (raw, stale) in pairs:
        key = target.zep_user_id
        episodes = sorted(raw.episodes, key=lambda r: (r["created_at"], r["uuid"]))
        active = sorted(
            (e for e in raw.edges if e.get("fact") and fact_is_active(e, now)),
            key=lambda r: (r["created_at"], r["uuid"]),
        )
        episode_rows += [(key, row) for row in episodes]
        edge_rows += [(key, row) for row in active]
        for row in raw.nodes:
            labels = tuple(row.get("labels") or ())
            # The user node carries the graph's own Zep id as its name; label it
            # a hub even if Zep ever stops labelling it "User".
            if row.get("name") == key and HUB_LABEL not in labels:
                labels = labels + (HUB_LABEL,)
            nodes[row["uuid"]] = (row.get("name") or "", labels)
        graphs.append(
            {
                "graph_id": target.graph_id,
                "priority": target.priority,
                "source": target.source,
                "zep_user_id": key,
                "teachings": len(episodes),
                "facts": len(active),
                "episodes_capped": bool(raw.episodes_capped),
                "stale": bool(stale),
                "loaded": True,
            }
        )

    teaching_ids = _short_ids([row["uuid"] for _, row in episode_rows], prefix="m-")
    fact_ids = _short_ids([row["uuid"] for _, row in edge_rows], prefix="f-")
    node_ids = _short_ids(sorted(nodes), prefix="n-")
    teachings = [
        Teaching(
            id=teaching_ids[row["uuid"]],
            uuid=row["uuid"],
            graph_key=key,
            created_at=row["created_at"],
            text=" ".join(row["content"].split()),
            source=str(row.get("source") or ""),
        )
        for key, row in episode_rows
    ]
    facts = [
        Fact(
            id=fact_ids[row["uuid"]],
            uuid=row["uuid"],
            graph_key=key,
            name=row.get("name") or "",
            text=row["fact"],
            source=row.get("source") or "",
            target=row.get("target") or "",
            created_at=row.get("created_at") or "",
            teaching_ids=tuple(
                teaching_ids[ep] for ep in row.get("episodes") or () if ep in teaching_ids
            ),
            operator_written=not row.get("episodes"),
            attributes_json=(
                json.dumps(row["attributes"], sort_keys=True, separators=(",", ":"), default=str)
                if row.get("attributes")
                else ""
            ),
        )
        for key, row in edge_rows
    ]
    return OperatorMemory(
        status=STATUS_LOADED if (teachings or facts) else STATUS_EMPTY,
        graphs=graphs,
        teachings=teachings,
        facts=facts,
        nodes=nodes,
        node_ids=node_ids,
    )


def _now(state: WakeState) -> datetime:
    utc_now = getattr(state.time_cap, "utc_now", None)
    return utc_now if isinstance(utc_now, datetime) else datetime.now(timezone.utc)


async def load_operator_memory(state: WakeState) -> OperatorMemory:
    """Every graph in the wake's memory manifest, or a status saying why not."""
    from core.config import orchestrator_memory_cache_ttl_s, orchestrator_memory_pin_enabled
    from orchestrator.mcp.memory_tools import graph_targets

    if not orchestrator_memory_pin_enabled():
        return OperatorMemory(status=STATUS_OFF)
    zep = state.zep
    targets = graph_targets(state.config, state.memory.bindings)
    if zep is None or not targets:
        return OperatorMemory(status=STATUS_OFF)

    ttl_s = float(orchestrator_memory_cache_ttl_s())
    timeout_s = _load_timeout_s()
    try:
        loaded = await asyncio.wait_for(
            asyncio.gather(
                *(
                    asyncio.to_thread(
                        _cached_raw, zep, t.zep_user_id, ttl_s=ttl_s, wait_s=timeout_s
                    )
                    for t in targets
                )
            ),
            timeout=timeout_s,
        )
        return snapshot_from_raw(list(zip(targets, loaded)), now=_now(state))
    except Exception as exc:  # noqa: BLE001
        # A partial memory would be presented as the whole of it. All or nothing.
        logger.warning(
            "operator memory unavailable agent_id=%s graphs=%s: %s",
            getattr(state.config, "agent_id", ""),
            len(targets),
            exc,
        )
        return OperatorMemory(
            status=STATUS_UNAVAILABLE,
            error=(str(exc) or type(exc).__name__)[:300],
            graphs=[
                {
                    "graph_id": t.graph_id,
                    "priority": t.priority,
                    "source": t.source,
                    "zep_user_id": t.zep_user_id,
                    "loaded": False,
                }
                for t in targets
            ],
        )


# ---------------------------------------------------------------------------
# Walking the graph
# ---------------------------------------------------------------------------


def _index(memory: OperatorMemory) -> tuple[dict[str, list[Fact]], set[str], dict[str, Fact]]:
    if memory._index is None:
        adjacency: dict[str, list[Fact]] = defaultdict(list)
        for fact in memory.facts:
            if fact.source:
                adjacency[fact.source].append(fact)
            if fact.target and fact.target != fact.source:
                adjacency[fact.target].append(fact)
        hubs = {uuid for uuid, (_name, labels) in memory.nodes.items() if HUB_LABEL in labels}
        hubs |= {uuid for uuid, facts in adjacency.items() if len(facts) > HUB_DEGREE}
        memory._index = (dict(adjacency), hubs, {f.uuid: f for f in memory.facts})
    return memory._index


def expand(
    memory: Any,
    *,
    hit_nodes: list[str],
    hit_edges: list[str],
    depth: int,
) -> list[Reached]:
    """Facts out to ``depth`` connections from what a search matched.

    A matched fact is hop 0. A fact touching a matched entity is hop 1, a fact
    one entity further is hop 2, and so on. Hubs — the operator's own node and
    anything as connected — are never walked through, though a fact that
    touches one is still collected from the entity on its other end.
    """
    if memory is None or not getattr(memory, "facts", None):
        return []
    adjacency, hubs, by_uuid = _index(memory)
    depth = max(1, min(MAX_DEPTH, int(depth)))
    direct_rank = {u: i for i, u in enumerate(dict.fromkeys(str(u or "") for u in hit_edges)) if u}
    best: dict[str, Reached] = {
        u: Reached(hop=0, fact=by_uuid[u]) for u in direct_rank if u in by_uuid
    }

    seeds = [str(u or "") for u in hit_nodes]
    for u in direct_rank:
        fact = by_uuid.get(u)
        if fact is not None:
            seeds += [fact.source, fact.target]
    distance: dict[str, int] = {}
    queue: deque[str] = deque()
    for node in seeds:
        if node and node not in hubs and node not in distance and node in adjacency:
            distance[node] = 0
            queue.append(node)
    while queue:
        node = queue.popleft()
        here = distance[node]
        if here >= depth:
            continue
        via = memory.node_name(node)
        for fact in adjacency.get(node, []):
            current = best.get(fact.uuid)
            if current is None or here + 1 < current.hop:
                best[fact.uuid] = Reached(hop=here + 1, fact=fact, via=via)
            for other in (fact.source, fact.target):
                if other and other != node and other not in hubs and other not in distance:
                    distance[other] = here + 1
                    queue.append(other)

    ordered = sorted(
        best.values(),
        key=lambda r: (r.hop, direct_rank.get(r.fact.uuid, 0), r.fact.created_at, r.fact.uuid),
    )
    return ordered[:MAX_REACHED]


def teaching_line(teaching: Teaching) -> str:
    # Operator text, but it reaches the prompt beside tagged blocks: it may not
    # form a tag either (``formatting.untrusted``).
    return f"[{teaching.id}] {teaching.created_at[:10]} — {neutralize_markup(teaching.text)}"


def fact_line(fact: Fact, memory: Any = None) -> str:
    """``[f-…] (origin) text``; with ``memory``, the edge's direction and nodes too.

    ``[n-a] Trump —INFLUENCES (raises)→ [n-b] Strait of Hormuz`` is what lets the
    agent name a seed and see which way an effect runs: the pinned memory is
    the only place it learns the node ids its scope is built from.
    """
    if fact.operator_written:
        origin = "written by your operator"
    elif fact.teaching_ids:
        origin = "from " + ", ".join(fact.teaching_ids)
    else:
        origin = "from a teaching not pinned here"
    if memory is None or not getattr(memory, "node_ids", None):
        return neutralize_markup(f"[{fact.id}] ({origin}) {fact.text}")
    stance = str(fact.attributes.get("stance") or "").strip()
    relation = f"{fact.name or 'RELATES_TO'}{f' ({stance})' if stance else ''}"
    edge = f"{memory.node_label(fact.source)} —{relation}→ {memory.node_label(fact.target)}"
    belief = belief_suffix(fact.attributes)
    return neutralize_markup(f"[{fact.id}] ({origin}) {edge}: {fact.text}{belief}")


# The belief an edge carries beyond its sentence (app/graph/ontology.py):
# shown so the agent reads the operator's conviction, mechanism, break
# condition and time window, not just the claim. ``stance`` is in the arrow.
_BELIEF_FIELDS = (
    ("proximity", "direction"),
    ("confidence", "confidence"),
    ("mechanism", "mechanism"),
    ("invalidation", "invalidated if"),
    ("horizon", "horizon"),
    ("size_cap_fraction", "size cap"),
    ("precondition", "only if"),
)


def belief_suffix(attributes: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, label in _BELIEF_FIELDS:
        value = attributes.get(key)
        if value in (None, "", [], {}):
            continue
        if isinstance(value, float):
            value = f"{value:+.2f}" if key == "proximity" else f"{value:.2f}"
        parts.append(f"{label}: {str(value)[:160]}")
    return f" [{'; '.join(parts)}]" if parts else ""


def reached_lines(reached: list[Reached]) -> list[str]:
    lines: list[str] = []
    for row in reached:
        if row.hop == 0:
            where = "direct match"
        elif row.via:
            where = f'{row.hop} hop{"s" if row.hop > 1 else ""} from "{row.via}"'
        else:
            where = f'{row.hop} hop{"s" if row.hop > 1 else ""}'
        lines.append(f"- {where}: {fact_line(row.fact)}")
    return lines


def teaching_ids_of(reached: list[Reached]) -> list[str]:
    return list(dict.fromkeys(t for row in reached for t in row.fact.teaching_ids))


def matched_entity_names(memory: Any, node_uuids: list[Any]) -> list[str]:
    if memory is None or not getattr(memory, "nodes", None):
        return []
    _adjacency, hubs, _by_uuid = _index(memory)
    names = [
        memory.node_name(u)
        for u in dict.fromkeys(str(u or "") for u in node_uuids)
        if u and u not in hubs and memory.node_name(u)
    ]
    return list(dict.fromkeys(names))


# ---------------------------------------------------------------------------
# The relevance probe
# ---------------------------------------------------------------------------


def probe_queries(wake_facts: Any, trigger: Any) -> list[str]:
    """The event's own words: headline, summary, and the trigger's keywords."""
    facts = wake_facts if isinstance(wake_facts, dict) else {}
    out: list[str] = []
    for key in ("headline", "summary"):
        text = " ".join(str(facts.get(key) or "").split())[:400]
        if text and text.lower() not in {q.lower() for q in out}:
            out.append(text)
    keywords = trigger.get("keywords") if isinstance(trigger, dict) else None
    if isinstance(keywords, list):
        joined = " ".join(str(k).strip() for k in keywords[:8] if str(k or "").strip())[:400]
        if joined and joined.lower() not in {q.lower() for q in out}:
            out.append(joined)
    return out[:3]


async def probe_event(state: WakeState) -> MemoryProbe:
    """Search memory with the event's keywords, then follow connected facts.

    The hints a research wake's planner reads before it names the memory
    entities the event is about. It never skips anything itself.

    Searched locally over the snapshot this wake already holds, not in Zep:
    measured on 45 recorded wakes, a keyword index over the pinned facts and
    entities answers in under a millisecond where Zep's search took ~300 ms,
    and it returns nothing for an unrelated event where Zep always returned
    fifteen of its nearest neighbours — the "ETF flows" an Iran headline drew.
    """
    from core.config import orchestrator_memory_hops
    from orchestrator.loop import memory_scope

    memory = state.memory.operator_memory
    hops = orchestrator_memory_hops()
    queries = probe_queries(state.wake_facts, state.trigger)
    probe = MemoryProbe(queries=queries, hops=hops)
    if memory is None or not memory.active or not queries:
        return probe
    candidates = memory_scope.candidate_seeds(memory, queries)
    hit_nodes = [uuid for uuid, _score in candidates]
    hit_edges = [fact.uuid for fact in memory_scope.matching_facts(memory, queries, limit=MAX_REACHED // 2)]
    probe.reached = expand(memory, hit_nodes=hit_nodes, hit_edges=hit_edges, depth=hops)
    probe.matched = matched_entity_names(memory, hit_nodes)
    probe.candidates = hit_nodes
    probe.candidate_ids = [memory.node_ids.get(uuid, "") for uuid in hit_nodes]
    return probe


# ---------------------------------------------------------------------------
# What fits in the pinned block
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PinSelection:
    teachings: list[Teaching]
    facts: list[Fact]
    omitted_facts: int = 0
    over_budget: bool = False


def pin_selection(memory: OperatorMemory, *, budget: int) -> PinSelection:
    """Everything, unless it does not fit — then derived facts go, nothing else.

    Every teaching is the operator's own words and every operator-written fact
    exists nowhere else, so neither is ever dropped, even past ``budget``. A
    derived fact restates a teaching that is pinned beside it.
    """
    used = sum(len(teaching_line(t)) + 1 for t in memory.teachings)
    used += sum(len(fact_line(f, memory)) + 1 for f in memory.facts if f.operator_written)
    kept: list[Fact] = []
    omitted = 0
    for fact in memory.facts:
        if fact.operator_written:
            kept.append(fact)
            continue
        cost = len(fact_line(fact, memory)) + 1
        if used + cost <= budget:
            kept.append(fact)
            used += cost
        else:
            omitted += 1
    return PinSelection(
        teachings=list(memory.teachings),
        facts=kept,
        omitted_facts=omitted,
        over_budget=used > budget,
    )
