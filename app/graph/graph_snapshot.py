"""Fetch a user's Zep graph and serialize it for the web UI."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from zep_cloud.client import Zep
from zep_cloud.core.api_error import ApiError

from agents.temporal import TemporalEvaluator
from contracts.runtime.time import TimeCapability

# Zep's get_by_user_id caps each response around 50 items even when a higher
# limit is requested. Always page with uuid_cursor until the graph is complete.
_DEFAULT_PAGE_SIZE = 50
_DEFAULT_MAX_ITEMS = 5000


def _empty_graph_payload() -> dict[str, Any]:
    """Snapshot for a missing or not-yet-populated Zep user graph."""
    return {
        "has_graph": False,
        "node_count": 0,
        "edge_count": 0,
        "nodes": [],
        "edges": [],
    }


def _node_payload(node: Any) -> dict[str, Any]:
    labels = list(node.labels or [])
    return {
        "id": node.uuid_,
        "name": node.name,
        "labels": labels,
        "label": labels[0] if labels else "Entity",
        "summary": node.summary or "",
        "attributes": node.attributes or {},
    }


def _edge_payload(edge: Any) -> dict[str, Any]:
    return {
        "id": edge.uuid_,
        "name": edge.name,
        "fact": edge.fact or "",
        "source": edge.source_node_uuid,
        "target": edge.target_node_uuid,
        "attributes": edge.attributes or {},
        "created_at": getattr(edge, "created_at", None),
        "valid_at": getattr(edge, "valid_at", None),
        "invalid_at": getattr(edge, "invalid_at", None),
        "expired_at": getattr(edge, "expired_at", None),
    }


def _paginate_by_user_id(
    fetch: Callable[..., list[Any]],
    *,
    user_id: str,
    page_size: int = _DEFAULT_PAGE_SIZE,
    max_items: int = _DEFAULT_MAX_ITEMS,
) -> list[Any]:
    """Walk uuid_cursor pages until a short/empty page or max_items."""
    page_size = max(1, min(int(page_size), max_items))
    items: list[Any] = []
    cursor: str | None = None
    while len(items) < max_items:
        take = min(page_size, max_items - len(items))
        batch = (
            fetch(user_id=user_id, limit=take, uuid_cursor=cursor)
            if cursor
            else fetch(user_id=user_id, limit=take)
        )
        if not batch:
            break
        items.extend(list(batch))
        if len(batch) < take:
            break
        next_cursor = getattr(batch[-1], "uuid_", None)
        if not next_cursor or next_cursor == cursor:
            break
        cursor = str(next_cursor)
    return items


def fetch_user_graph(
    zep: Zep,
    user_id: str,
    *,
    limit: int = _DEFAULT_PAGE_SIZE,
    max_items: int = _DEFAULT_MAX_ITEMS,
) -> dict[str, Any]:
    """Return the full user graph snapshot (paginated).

    ``limit`` is the per-page size passed to Zep. ``max_items`` caps how many
    nodes/edges we accumulate across pages (safety bound for huge graphs).

    A Zep 404 (user/graph not found yet) returns an empty snapshot rather than
    raising — first messages on a new library graph must still chat.
    """
    try:
        nodes_raw = _paginate_by_user_id(
            zep.graph.node.get_by_user_id,
            user_id=user_id,
            page_size=limit,
            max_items=max_items,
        )
        edges_raw = _paginate_by_user_id(
            zep.graph.edge.get_by_user_id,
            user_id=user_id,
            page_size=limit,
            max_items=max_items,
        )
    except ApiError as exc:
        if getattr(exc, "status_code", None) == 404:
            return _empty_graph_payload()
        raise

    nodes = [_node_payload(node) for node in nodes_raw]
    node_ids = {n["id"] for n in nodes}
    # Drop dangling edges whose endpoints were not returned (partial page /
    # deleted nodes) so the UI never counts "edges" it cannot draw.
    edges = [
        payload
        for edge in edges_raw
        for payload in (_edge_payload(edge),)
        if payload["source"] in node_ids and payload["target"] in node_ids
    ]

    return {
        "has_graph": len(nodes) > 0,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "nodes": nodes,
        "edges": edges,
    }


def _edge_is_active(evaluator: TemporalEvaluator, edge: dict[str, Any]) -> bool:
    """True unless the edge carries an explicit time directive that isn't in effect yet.

    Edges with no valid_at/invalid_at/expired_at (the common case) always
    evaluate as active — this only filters edges someone explicitly time-boxed
    (e.g. "come into effect after 5 hours" / "stop this after 5 hours").
    """
    evaluation = evaluator.evaluate(
        created_at=edge.get("created_at"),
        valid_from=edge.get("valid_at"),
        invalid_from=edge.get("invalid_at"),
        expires_at=edge.get("expired_at"),
        label="fact",
    )
    return evaluation.is_active


_PROMPT_NODE_LIMIT = 80
_PROMPT_EDGE_LIMIT = 120


def prompt_graph_evidence(
    graph: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return graph items included in the whole-graph prompt context.

    Brainstorm uses this alongside focused search evidence so the UI can
    accurately show the memory available to the model for a turn. Keep its
    selection rules in lockstep with ``format_graph_context_block``.
    """
    raw_nodes = graph.get("nodes") or []
    nodes = [
        node for node in raw_nodes[:_PROMPT_NODE_LIMIT] if isinstance(node, dict)
    ]

    raw_edges = graph.get("edges") or []
    evaluator = TemporalEvaluator(TimeCapability.capture())
    active_edges = [
        edge
        for edge in raw_edges
        if isinstance(edge, dict) and _edge_is_active(evaluator, edge)
    ]
    # ``format_graph_context_block`` only renders factual edges and only scans
    # this bounded active-edge slice.
    edges = [
        edge
        for edge in active_edges[:_PROMPT_EDGE_LIMIT]
        if str(edge.get("fact") or "").strip()
    ]
    return nodes, edges


def attach_whole_graph(
    search: dict[str, Any], graph: dict[str, Any] | None
) -> dict[str, Any]:
    """Add to a focused memory search the whole-graph block the model also had,
    and name each hit's edge ends from the graph's nodes."""
    from graph.graph_retrieval import name_edge_ends

    if not isinstance(graph, dict) or not graph.get("nodes"):
        return search
    names = {
        str(node.get("id")): str(node.get("name"))
        for node in graph.get("nodes") or []
        if isinstance(node, dict) and node.get("id") and node.get("name")
    }
    in_prompt_nodes, in_prompt_edges = prompt_graph_evidence(graph)
    out = dict(search)
    out["edges"] = name_edge_ends(list(search.get("edges") or []), names)
    out["whole_graph"] = {
        "nodes_in_context": len(in_prompt_nodes),
        "facts_in_context": len(in_prompt_edges),
        "graph_nodes": int(graph.get("node_count") or len(graph.get("nodes") or [])),
        "graph_facts": int(graph.get("edge_count") or len(graph.get("edges") or [])),
    }
    return out


def format_graph_context_block(graph: dict[str, Any]) -> str:
    """Serialize nodes/edges into the LLM user_context block."""
    lines = [
        "<whole_user_graph_context>",
        (
            "These are broader graph memories for the user. Use them to answer memory/profile "
            "questions such as 'what do you know about me?', and to detect contradictions."
        ),
    ]
    nodes, edges = prompt_graph_evidence(graph)
    if nodes:
        lines.append("Nodes:")
        for node in nodes:
            labels = ", ".join(node.get("labels") or []) or "Entity"
            name = str(node.get("name") or "(unnamed node)").strip()
            summary = str(node.get("summary") or "").strip()
            if summary:
                lines.append(f"Node[{labels}] {name}: {summary}")
            else:
                lines.append(f"Node[{labels}] {name}")
    if edges:
        lines.append("Edges/facts:")
        for edge in edges:
            fact = str(edge.get("fact") or "").strip()
            lines.append(f"Edge[{edge.get('name') or 'RELATION'}] {fact}")
    lines.append("</whole_user_graph_context>")
    if len(lines) <= 3:
        return ""
    return "\n".join(lines)[:16000]


def fetch_user_graph_with_retry(
    zep: Zep,
    user_id: str,
    *,
    limit: int = _DEFAULT_PAGE_SIZE,
    max_items: int = _DEFAULT_MAX_ITEMS,
    attempts: int = 3,
) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            return fetch_user_graph(
                zep, user_id, limit=limit, max_items=max_items
            )
        except Exception as exc:  # noqa: BLE001 — retry transient Zep API failures
            last_error = exc
            if attempt < attempts - 1:
                time.sleep(0.4 * (attempt + 1))
    assert last_error is not None
    raise last_error
