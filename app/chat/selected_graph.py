"""Resolve explicitly created memory graphs for Session/Brainstorm chat."""
from __future__ import annotations

import logging
from typing import Any

from graph.store import (
    AgentGraph,
    ensure_graph_provisioned,
    get_user_graph,
    list_user_graphs,
)
from storage.user_profile_store import get_profile_store

logger = logging.getLogger(__name__)

# Legacy id retained only to reject stale personal-graph selections.
USER_GRAPH_ID = "user"
MARKER_GRAPH_DESCRIPTIONS = frozenset({
    "__conduence_shape__",
    "__conduence_brainstorm__",
})


class SelectedGraphError(ValueError):
    """Raised when chat cannot bind to a library graph."""


def is_user_session_graph(graph_id: str | None) -> bool:
    gid = str(graph_id or "").strip().lower()
    return gid in {USER_GRAPH_ID, "__user__", "session"}


def is_marker_graph(graph: AgentGraph | None) -> bool:
    if graph is None:
        return False
    return str(getattr(graph, "description", "") or "").strip() in MARKER_GRAPH_DESCRIPTIONS


def _library_graphs(user_id: str) -> list[AgentGraph]:
    return [row for row in list_user_graphs(user_id) if not is_marker_graph(row)]


def get_active_graph_id(user_id: str) -> str:
    store = get_profile_store()
    if store is None:
        return ""
    try:
        profile = store.get(user_id) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("get active_graph_id failed for %s: %s", user_id, exc)
        return ""
    gid = str(profile.get("last_shape_graph_id") or "").strip()
    # Retired personal graph — treat as unset so Desk never re-selects it.
    if is_user_session_graph(gid):
        return ""
    if gid:
        graph = get_user_graph(user_id, gid)
        if graph is None or is_marker_graph(graph):
            return ""
    return gid


def set_active_graph_id(user_id: str, graph_id: str) -> None:
    store = get_profile_store()
    if store is None:
        return
    try:
        # Never persist the retired personal graph id.
        value = "" if is_user_session_graph(graph_id) else str(graph_id or "").strip()
        store.set_active_graph_id(user_id, value or None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("set active_graph_id failed for %s: %s", user_id, exc)
        raise


def resolve_selected_graph(
    *,
    user_id: str,
    graph_id: str | None,
    memory_zep: Any,
    required: bool = True,
) -> AgentGraph | None:
    """Load + provision the library graph for this chat turn.

    Preference order: explicit ``graph_id`` → profile ``last_shape_graph_id`` →
    sole library graph if the user has exactly one.

    The retired personal ``user`` graph and leftover Shape/Brainstorm marker
    graphs are rejected rather than provisioned.
    """
    gid = str(graph_id or "").strip() or get_active_graph_id(user_id)
    if is_user_session_graph(gid):
        if required:
            raise SelectedGraphError(
                "Personal My graph is not available. Create a memory graph first."
            )
        return None
    if not gid:
        rows = _library_graphs(user_id)
        if len(rows) == 1:
            gid = rows[0].graph_id
        elif required:
            raise SelectedGraphError(
                "Select or create a knowledge graph before chatting."
            )
        else:
            return None

    graph = get_user_graph(user_id, gid)
    if graph is None or is_marker_graph(graph):
        if required:
            raise SelectedGraphError(f"Graph '{gid}' was not found.")
        return None

    if memory_zep is None:
        return graph

    graph = ensure_graph_provisioned(memory_zep=memory_zep, graph=graph)
    if not graph.zep_user_id or not graph.thread_id:
        if required:
            raise SelectedGraphError(
                "Could not provision the selected knowledge graph."
            )
        return None

    if get_active_graph_id(user_id) != graph.graph_id:
        set_active_graph_id(user_id, graph.graph_id)
    return graph
