"""
Query-scoped Zep graph retrieval for Brainstorm turns.

The whole-graph cache (session_graph_cache.py) answers "what do you know about
me?" style questions. This module answers "what does the user believe about
THIS topic?" by running `zep.graph.search` against the user's graph with the
current message as the query, and formatting the hits as a <focused_context>
block that sits above the whole-graph block in the prompt.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from zep_cloud.client import Zep

logger = logging.getLogger(__name__)

FOCUSED_EDGE_LIMIT = 15
FOCUSED_NODE_LIMIT = 15
FOCUSED_RERANKER = "rrf"
_MAX_BLOCK_CHARS = 6000
# Display bounds for one retrieved item. Zep facts and summaries run a few
# hundred characters; these keep a stored turn small without cutting them.
_FACT_CHARS = 600
_SUMMARY_CHARS = 600
_ATTRIBUTE_CHARS = 200

# The edge and node searches are independent round trips; running them side
# by side makes the focused search cost one Zep round trip instead of two.
_SEARCH_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="zep-search")


def _normalize_query(query: str) -> str:
    text = " ".join((query or "").split())
    if not text:
        return ""
    # Zep search queries are capped in length; keep the tail (latest ask).
    if len(text) > 400:
        text = text[-400:]
    return text


def search_focused_graph(
    zep: Zep,
    user_id: str,
    query: str,
    *,
    edge_limit: int = FOCUSED_EDGE_LIMIT,
    node_limit: int = FOCUSED_NODE_LIMIT,
) -> tuple[list, list]:
    """Run focused node/edge search. Returns ``(nodes, edges)`` (possibly empty)."""
    text = _normalize_query(query)
    if not text:
        return [], []

    def _search(scope: str, limit: int) -> list:
        try:
            results = zep.graph.search(
                query=text,
                user_id=user_id,
                scope=scope,
                reranker=FOCUSED_RERANKER,
                limit=limit,
            )
        except Exception as exc:  # noqa: BLE001 — focused context is best-effort
            logger.warning("focused graph search (%s) failed: %s", scope, exc)
            return []
        return list(getattr(results, scope, None) or [])

    edges_future = _SEARCH_POOL.submit(_search, "edges", edge_limit)
    nodes_future = _SEARCH_POOL.submit(_search, "nodes", node_limit)
    return nodes_future.result(), edges_future.result()


def _zep_extras(obj: Any) -> dict[str, Any]:
    """Zep's own fields on one search hit: when, how it ranked, its attributes."""
    out: dict[str, Any] = {}
    for key in ("created_at", "valid_at", "expired_at"):
        value = getattr(obj, key, None)
        if value:
            out[key] = str(value)
    for key in ("score", "relevance"):
        value = getattr(obj, key, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = round(float(value), 4)
    attributes = getattr(obj, "attributes", None)
    if isinstance(attributes, dict):
        kept = {
            str(k): (v[:_ATTRIBUTE_CHARS] if isinstance(v, str) else v)
            for k, v in attributes.items()
            if v not in (None, "", [], {}) and isinstance(v, (str, int, float, bool))
        }
        if kept:
            out["attributes"] = kept
    return out


def serialize_focused_nodes(
    nodes: list,
    *,
    limit: int = FOCUSED_NODE_LIMIT,
) -> list[dict[str, Any]]:
    """Dedupe focused nodes by name for the chat UI / graph highlight payload."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for node in nodes:
        name = str(getattr(node, "name", "") or "").strip()
        if not name or name == "(unnamed)":
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        labels_raw = getattr(node, "labels", None) or []
        labels = [str(lab).strip() for lab in labels_raw if str(lab).strip()]
        summary = str(getattr(node, "summary", "") or "").strip()
        item: dict[str, Any] = {"name": name}
        node_id = str(getattr(node, "uuid_", None) or getattr(node, "uuid", None) or "").strip()
        if node_id:
            item["uuid"] = node_id
        if labels:
            item["labels"] = labels
        if summary:
            item["summary"] = summary[:_SUMMARY_CHARS]
        item.update(_zep_extras(node))
        out.append(item)
        if len(out) >= limit:
            break
    return out


def serialize_focused_edges(
    edges: list,
    *,
    limit: int = FOCUSED_EDGE_LIMIT,
) -> list[dict[str, Any]]:
    """Serialize exact graph edges used for a focused Brainstorm retrieval."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for edge in edges:
        edge_id = str(
            getattr(edge, "uuid_", None) or getattr(edge, "uuid", None) or ""
        ).strip()
        if not edge_id or edge_id in seen:
            continue
        source = str(getattr(edge, "source_node_uuid", "") or "").strip()
        target = str(getattr(edge, "target_node_uuid", "") or "").strip()
        if not source or not target:
            continue
        seen.add(edge_id)
        item: dict[str, Any] = {
            "id": edge_id,
            "source": source,
            "target": target,
            "name": str(getattr(edge, "name", "") or "").strip(),
        }
        fact = str(getattr(edge, "fact", "") or "").strip()
        if fact:
            item["fact"] = fact[:_FACT_CHARS]
        if getattr(edge, "invalid_at", None):
            item["invalid_at"] = str(edge.invalid_at)
        item.update(_zep_extras(edge))
        out.append(item)
        if len(out) >= limit:
            break
    return out


def memory_search_payload(
    query: str,
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    *,
    edge_limit: int = FOCUSED_EDGE_LIMIT,
    node_limit: int = FOCUSED_NODE_LIMIT,
) -> dict[str, Any]:
    """What one focused search sent to Zep and what Zep sent back, for the UI.

    ``nodes`` and ``edges`` are the serialized hits, in Zep's rank order. Edge
    ends are named when the node hits include them; Brainstorm names the rest
    from the cached graph (``graph_snapshot.attach_whole_graph``).
    """
    names = {
        str(node.get("uuid")): str(node.get("name"))
        for node in nodes
        if node.get("uuid") and node.get("name")
    }
    return {
        "query": _normalize_query(query),
        "reranker": FOCUSED_RERANKER,
        "searches": [
            {"scope": "edges", "limit": edge_limit, "returned": len(edges)},
            {"scope": "nodes", "limit": node_limit, "returned": len(nodes)},
        ],
        "edges": name_edge_ends(edges, names),
        "nodes": list(nodes),
    }


def name_edge_ends(
    edges: list[dict[str, Any]], names: dict[str, str]
) -> list[dict[str, Any]]:
    """Copy each edge with ``source_name``/``target_name`` filled where known."""
    out: list[dict[str, Any]] = []
    for edge in edges:
        named = dict(edge)
        for end in ("source", "target"):
            name = names.get(str(edge.get(end) or ""))
            if name and not named.get(f"{end}_name"):
                named[f"{end}_name"] = name
        out.append(named)
    return out


def fetch_focused_hits(
    zep: Zep,
    user_id: str,
    query: str,
    *,
    edge_limit: int = FOCUSED_EDGE_LIMIT,
    node_limit: int = FOCUSED_NODE_LIMIT,
) -> tuple[str, list[dict[str, Any]]]:
    """Return ``(focused_context_block, considered_nodes)`` for one Brainstorm turn."""
    nodes, edges = search_focused_graph(
        zep,
        user_id,
        query,
        edge_limit=edge_limit,
        node_limit=node_limit,
    )
    return format_focused_context(nodes, edges), serialize_focused_nodes(
        nodes, limit=node_limit
    )


def fetch_focused_hits_with_edges(
    zep: Zep,
    user_id: str,
    query: str,
    *,
    edge_limit: int = FOCUSED_EDGE_LIMIT,
    node_limit: int = FOCUSED_NODE_LIMIT,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Return focused prompt context plus exact nodes and edges used."""
    nodes, edges = search_focused_graph(
        zep,
        user_id,
        query,
        edge_limit=edge_limit,
        node_limit=node_limit,
    )
    return (
        format_focused_context(nodes, edges),
        serialize_focused_nodes(nodes, limit=node_limit),
        serialize_focused_edges(edges, limit=edge_limit),
    )


def format_focused_context(nodes: list, edges: list) -> str:
    """Serialize scoped search hits into the <focused_context> prompt block."""
    lines: list[str] = []
    if nodes:
        lines.append("Relevant entities:")
        for node in nodes:
            labels = ", ".join(getattr(node, "labels", None) or []) or "Entity"
            name = str(getattr(node, "name", "") or "(unnamed)").strip()
            summary = str(getattr(node, "summary", "") or "").strip()
            if summary:
                lines.append(f"Node[{labels}] {name}: {summary}")
            else:
                lines.append(f"Node[{labels}] {name}")
    if edges:
        lines.append("Relevant beliefs/facts:")
        for edge in edges:
            fact = str(getattr(edge, "fact", "") or "").strip()
            if not fact:
                continue
            name = str(getattr(edge, "name", "") or "RELATION")
            invalid_at = getattr(edge, "invalid_at", None)
            suffix = " (no longer valid)" if invalid_at else ""
            lines.append(f"Edge[{name}] {fact}{suffix}")
    if not lines:
        return ""
    header = (
        "<focused_context>\n"
        "Graph memories most relevant to the user's current message, retrieved by "
        "semantic search. Prefer these over the broader graph dump when reasoning "
        "about this specific topic: they show what the user already believes, "
        "follows, or has concluded about it.\n"
    )
    body = "\n".join(lines)
    block = f"{header}{body}\n</focused_context>"
    return _clip_complete_lines(block, _MAX_BLOCK_CHARS)


def _clip_complete_lines(text: str, limit: int) -> str:
    """Keep complete ranked facts instead of cutting a fact at a byte offset."""
    if len(text) <= limit:
        return text
    closing = "</focused_context>"
    marker = "… (additional ranked graph hits omitted; refine the query)"
    prefix = text.removesuffix(closing).rstrip()
    lines: list[str] = []
    used = 0
    reserved = len(marker) + len(closing) + 3
    for line in prefix.splitlines():
        extra = len(line) + (1 if lines else 0)
        if used + extra + reserved > limit:
            break
        lines.append(line)
        used += extra
    return "\n".join([*lines, marker, closing])
