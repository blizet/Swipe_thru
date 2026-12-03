"""In-process Zep memory tools for the research ReAct loop.

These are not remote MCP tools — they run against the orchestrator's Zep
clients and appear in the same tool trail / catalog as market/news tools.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from contracts.agent.config import GraphBinding, normalize_graph_bindings
from orchestrator.mcp.envelope import err, ok

logger = logging.getLogger(__name__)

MEMORY_TOOL_NAMES = frozenset({"load_memory_graph", "search_memory_graph"})

# Every argument the dispatcher reads. The catalog below documents exactly these
# (tests/contract/test_tool_catalog.py holds the two together).
MEMORY_TOOL_PARAMETERS = ("query", "graph_id", "depth")

# Connected facts a search follows when the caller names no depth, and the most
# it may ask for. Past three hops a sparse operator graph has nothing new to
# add; through its hub it would add everything.
DEFAULT_MEMORY_DEPTH = 2
MAX_MEMORY_DEPTH = 3

MEMORY_TOOL_CATALOG = """\
- search_memory_graph: Search your operator's memory for a topic and follow the \
facts connected to what it finds. When your operator's memory is pinned in your \
prompt it is already there in full; use this to trace how an entity connects to \
the rest of it. May be called at any gathering step or pass. \
Parameters: query: required — 2–6 concrete entities/topic terms; \
graph_id: optional — a graph_id from the memory manifest (omit it to search every bound graph in priority order); \
depth: optional — how many connected facts away to follow, 1–3 (default 2)
- load_memory_graph: Backward-compatible alias of search_memory_graph. It \
still requires a query and returns only relevant hits — it never dumps the \
full graph. Use search_memory_graph unless an older workflow explicitly \
requires this name. \
Parameters: query: required — broad but concrete entity/topic terms; \
graph_id: optional — a graph_id from the memory manifest (omit it to search every bound graph in priority order); \
depth: optional — how many connected facts away to follow, 1–3 (default 2)"""

# Focused retrieval already formats to this limit. Keeping the orchestrator cap
# equal means an RRF-ranked hit list is never silently cut again by byte offset.
_BLOCK_CHAR_CAP = 6000


@dataclass(frozen=True)
class GraphTarget:
    """One memory graph a wake may read, resolved to the Zep user that holds it."""

    graph_id: str
    zep_user_id: str
    priority: int | None
    source: str  # "binding" | "personal"

    @property
    def label(self) -> str:
        if self.source == "personal":
            return f"Graph priority={self.priority} (user graph)"
        return f"Graph priority={self.priority} ({self.graph_id})"


def normalize_memory_depth(raw: Any) -> int:
    """The depth a memory search actually runs at: 1–3, default 2."""
    try:
        depth = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MEMORY_DEPTH
    return max(1, min(MAX_MEMORY_DEPTH, depth))


def memory_tools_available(
    *,
    zep: Any,
    bindings: list[GraphBinding] | None,
    include_personal: bool = False,
) -> bool:
    """True when at least one memory source can be queried this wake."""
    if zep is None and not bindings:
        return False
    if bindings:
        return True
    return bool(include_personal and zep is not None)


def _resolve_bindings(config: Any) -> list[GraphBinding]:
    graphs = getattr(config, "graphs", None) or []
    if graphs:
        return sorted(
            [GraphBinding.from_dict(g) if isinstance(g, dict) else g for g in graphs],
            key=lambda g: (g.priority, g.graph_id),
        )
    return normalize_graph_bindings(
        None,
        legacy_graph_id=str(getattr(config, "graph_id", "") or ""),
        legacy_zep_user_id="",
    )


def resolve_memory_bindings(config: Any) -> list[GraphBinding]:
    return list(_resolve_bindings(config))


def _user_graph_priority(config: Any) -> int | None:
    raw = getattr(config, "user_graph_priority", None)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def graph_targets(config: Any, bindings: list[GraphBinding] | None) -> list[GraphTarget]:
    """Every graph in the memory manifest, in priority order, with its Zep user.

    The personal graph is included only when the agent places it in priority
    order (``user_graph_priority``). Searching it otherwise is how the audited
    contradiction checks all landed on an empty graph.
    """
    from graph.identity import agent_graph_user_id, zep_identity_user_id

    user_id = str(getattr(config, "user_id", "") or "").strip()
    out: list[GraphTarget] = []
    for binding in bindings or []:
        gid = str(getattr(binding, "graph_id", "") or "").strip()
        if not gid:
            continue
        zep_uid = str(getattr(binding, "zep_user_id", "") or "").strip()
        if not zep_uid and user_id:
            zep_uid = agent_graph_user_id(user_id, gid)
        if zep_uid:
            out.append(
                GraphTarget(
                    graph_id=gid,
                    zep_user_id=zep_uid,
                    priority=int(getattr(binding, "priority", 1) or 1),
                    source="binding",
                )
            )
    user_priority = _user_graph_priority(config)
    if user_priority is not None and user_id:
        out.append(
            GraphTarget(
                graph_id="",
                zep_user_id=zep_identity_user_id(user_id),
                priority=user_priority,
                source="personal",
            )
        )
    out.sort(key=lambda t: (int(t.priority or 99), t.graph_id))
    return out


def memory_manifest(
    bindings: list[GraphBinding],
    *,
    include_personal: bool = False,
    user_graph_priority: int | None = None,
) -> list[dict[str, Any]]:
    """Cheap id/priority/label list for the context pack (no Zep network)."""
    rows: list[dict[str, Any]] = []
    for binding in bindings:
        rows.append(
            {
                "graph_id": binding.graph_id,
                "priority": int(binding.priority),
                "label": f"Graph priority={binding.priority} ({binding.graph_id})",
                "source": "binding",
            }
        )
    if include_personal and user_graph_priority is not None:
        rows.append(
            {
                "graph_id": "",
                "priority": int(user_graph_priority),
                "label": f"Graph priority={user_graph_priority} (user graph)",
                "source": "personal",
            }
        )
    rows.sort(key=lambda r: (int(r.get("priority") or 99), str(r.get("graph_id") or "")))
    return rows


def _clip_block(text: str) -> str:
    body = (text or "").strip()
    if len(body) <= _BLOCK_CHAR_CAP:
        return body
    # Preserve complete facts rather than cutting an edge sentence in half. The
    # normal path is RRF-ranked search, so its most relevant lines arrive first.
    lines = body.splitlines()
    kept: list[str] = []
    used = 0
    suffix = "\n… (additional graph context omitted; refine the memory query)"
    for line in lines:
        extra = len(line) + (1 if kept else 0)
        if used + extra + len(suffix) > _BLOCK_CHAR_CAP:
            break
        kept.append(line)
        used += extra
    return "\n".join(kept).rstrip() + suffix


def _pinned_search_block(
    memory: Any,
    *,
    target: GraphTarget,
    query: str,
    nodes: list,
    edges: list,
    depth: int,
) -> str:
    """Facts first, by id, out to ``depth`` connected facts — over the pinned snapshot.

    Rendering entity summaries ahead of the facts and clipping at 6,000 chars is
    how the audited searches lost most of the rules they had found.
    """
    from orchestrator.loop import memory as operator_memory

    reached = operator_memory.expand(
        memory,
        hit_nodes=[str(getattr(n, "uuid_", "") or "") for n in nodes],
        hit_edges=[str(getattr(e, "uuid_", "") or "") for e in edges],
        depth=depth,
    )
    lines = [
        f'Memory search for "{query}" in {target.label}, following connected '
        f"facts up to {depth} hop(s); your operator's own user node is never followed:"
    ]
    if reached:
        lines += operator_memory.reached_lines(reached)
    else:
        lines.append("Nothing in this graph matched.")
    matched = operator_memory.matched_entity_names(memory, [getattr(n, "uuid_", "") for n in nodes])
    if matched:
        lines.append("Entities matched: " + "; ".join(matched[:12]))
    teachings = operator_memory.teaching_ids_of(reached)
    if teachings:
        lines.append("Teachings behind them: " + ", ".join(teachings))
    return "\n".join(lines)


def _search_graph(
    *,
    zep: Any,
    target: GraphTarget,
    query: str,
    depth: int,
    memory: Any = None,
) -> dict[str, Any]:
    from graph.graph_retrieval import (
        format_focused_context,
        memory_search_payload,
        search_focused_graph,
        serialize_focused_edges,
        serialize_focused_nodes,
    )

    nodes, edges = search_focused_graph(zep, target.zep_user_id, query)
    sealed = (
        memory is not None
        and getattr(memory, "active", False)
        and memory.has_graph(target.zep_user_id)
    )
    outside_snapshot = 0
    if sealed:
        # The wake's memory is the snapshot it loaded. A hit Zep returns that the
        # snapshot does not hold (written after it was taken, or in a graph the
        # wake was not bound to) is not memory this wake may use: it is dropped,
        # and counted so a stale or leaking search shows in the record.
        known_facts = {str(f.uuid) for f in memory.facts}
        known_nodes = {str(u) for u in memory.nodes}
        kept_edges = [e for e in edges if str(getattr(e, "uuid_", "") or "") in known_facts]
        kept_nodes = [n for n in nodes if str(getattr(n, "uuid_", "") or "") in known_nodes]
        outside_snapshot = (len(edges) - len(kept_edges)) + (len(nodes) - len(kept_nodes))
        nodes, edges = kept_nodes, kept_edges
        if outside_snapshot:
            logger.warning(
                "memory search dropped %d hit(s) outside the wake's snapshot graph=%s",
                outside_snapshot,
                target.graph_id,
            )
    if sealed:
        block = _pinned_search_block(
            memory, target=target, query=query, nodes=nodes, edges=edges, depth=depth
        )
    else:
        block = format_focused_context(nodes, edges) or "(no focused graph hits)"
    return {
        "block": _clip_block(block),
        "node_count": len(nodes),
        "edge_count": len(edges),
        "memory_search": memory_search_payload(
            query,
            serialize_focused_nodes(nodes),
            serialize_focused_edges(edges),
        ),
        "outside_snapshot": outside_snapshot,
        "ok": True,
        "error": "",
    }


async def call_memory_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    zep: Any = None,
    config: Any = None,
    bindings: list[GraphBinding] | None = None,
    agent_id: str = "",
    memory: Any = None,
) -> dict[str, Any]:
    """Execute load_memory_graph or search_memory_graph with OTel + tool telemetry."""
    from core.telemetry import (
        Timer,
        record_exception,
        record_tool_call,
        traced_span_async,
    )

    tool_name = str(name or "").strip()
    args = arguments if isinstance(arguments, dict) else {}
    timer = Timer()
    # Both public names use relevance-ranked retrieval. ``load_memory_graph``
    # remains only as a compatibility alias; no orchestrator path snapshots a
    # whole graph into an LLM prompt through this tool.
    span_name = "conduence.zep.graph_search"
    async with traced_span_async(
        span_name,
        {
            "conduence.tool.name": tool_name,
            "conduence.tool.transport": "zep",
            "conduence.agent_id": agent_id or "",
            "conduence.zep.operation": tool_name,
        },
    ):
        try:
            result = await _dispatch_memory_tool(
                tool_name,
                args,
                zep=zep,
                config=config,
                bindings=bindings or [],
                memory=memory,
            )
            record_tool_call(
                tool=tool_name,
                success=bool(result.get("success")),
                duration_ms=timer.ms(),
                arguments=args,
                error=str(result.get("error") or ""),
                transport="zep",
                agent_id=agent_id,
            )
            return result
        except Exception as exc:  # noqa: BLE001
            record_exception(exc)
            record_tool_call(
                tool=tool_name,
                success=False,
                duration_ms=timer.ms(),
                arguments=args,
                error=str(exc),
                transport="zep",
                agent_id=agent_id,
            )
            raise


def _merged_search(searches: list[dict[str, Any]], *, graph_id: str, label: str) -> dict[str, Any]:
    """One UI search payload for a query that ran against several graphs."""
    first = searches[0] if searches else {}
    return {
        **first,
        "edges": [edge for search in searches for edge in (search.get("edges") or [])],
        "nodes": [node for search in searches for node in (search.get("nodes") or [])],
        "graph_id": graph_id,
        "label": label,
    }


async def _dispatch_memory_tool(
    tool_name: str,
    args: dict[str, Any],
    *,
    zep: Any,
    config: Any,
    bindings: list[GraphBinding],
    memory: Any = None,
) -> dict[str, Any]:
    import asyncio

    if tool_name not in MEMORY_TOOL_NAMES:
        return err(tool_name or "unknown", f"unknown memory tool: {tool_name!r}")

    if config is None:
        return err(tool_name, "agent config unavailable for memory tools")

    # Read exactly what the catalog documents; anything else is not a parameter.
    args = {key: args.get(key) for key in MEMORY_TOOL_PARAMETERS}

    # Both tool names require an explicit topic. This deliberately removes the
    # old full-snapshot behavior: the LLM gets only relevance-ranked details.
    query = str(args.get("query") or "").strip()
    if not query:
        return err(
            tool_name,
            "query is required; whole-graph prompt loads are disabled",
        )
    if zep is None:
        return err(tool_name, "zep client unavailable")

    graph_id = str(args.get("graph_id") or "").strip()
    depth = normalize_memory_depth(args.get("depth"))
    targets = graph_targets(config, bindings)
    if graph_id:
        targets = [t for t in targets if t.graph_id == graph_id]
        if not targets:
            return err(tool_name, f"unknown graph_id in memory manifest: {graph_id}")
    elif not targets:
        return err(tool_name, "no memory graph is bound to this agent")

    try:
        searched = await asyncio.gather(
            *(
                asyncio.to_thread(
                    _search_graph,
                    zep=zep,
                    target=target,
                    query=query,
                    depth=depth,
                    memory=memory,
                )
                for target in targets
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("search_memory_graph failed: %s", exc)
        return err(tool_name, str(exc))

    if len(targets) == 1:
        target, data = targets[0], searched[0]
        out_graph_id, label = target.graph_id, target.label
        source, priority = target.source, target.priority
        block = data.get("block") or ""
    else:
        out_graph_id = ",".join(t.graph_id or "personal" for t in targets)
        label = "Bound graphs in priority order"
        source, priority = "bindings", min(int(t.priority or 99) for t in targets)
        block = "\n\n".join(
            f"{target.label}:\n{data.get('block') or ''}"
            for target, data in zip(targets, searched)
        )

    result = ok(
        tool_name,
        {
            "graph_id": out_graph_id,
            "priority": priority,
            "label": label,
            "source": source,
            "query": query[:400],
            "depth": depth,
            "block": block,
            "node_count": sum(int(d.get("node_count") or 0) for d in searched),
            "edge_count": sum(int(d.get("edge_count") or 0) for d in searched),
        },
    )
    # The structured hits ride beside ``data``, never in it: the model reads
    # ``data`` as evidence and already has every hit in ``block``. This copy
    # is for the trace UI only.
    searches = [d.get("memory_search") for d in searched if isinstance(d.get("memory_search"), dict)]
    if searches:
        result["memory_search"] = _merged_search(searches, graph_id=out_graph_id, label=label)
    return result
