"""
Thin convenience wrapper around the Zep SDK.

Everyone running this app should share one Zep project (one ZEP_API_KEY),
so `get_or_create_user` / `ensure_thread` are written to be safe to call
repeatedly from different machines without stepping on each other --
"already exists" errors from Zep are swallowed since that just means a
teammate (or a previous run) already created it.
"""
from __future__ import annotations

import logging
import os
import time

from zep_cloud.client import Zep
from zep_cloud.core.api_error import ApiError

from core.config import Settings

logger = logging.getLogger(__name__)


def zep_request_timeout_s() -> float:
    """Request timeout for the Zep SDK client.

    Every wake loads graph context (and may call memory-graph tools) through
    ``asyncio.to_thread``, which cannot be cancelled once the underlying call
    is running — a dead connection (e.g. surviving a sandbox suspend/resume)
    blocks that thread forever with no exception ever raised, defeating the
    wake's own ``asyncio.wait_for`` deadline and eventually tripping the
    sandbox's stall watchdog. Mirrors ``core.llm._llm_stall_timeout_s`` /
    ``mcp_tool_timeout_s`` — the other two blocking clients on the wake path.
    """
    try:
        return float(os.getenv("ZEP_REQUEST_TIMEOUT_S") or 20.0)
    except ValueError:
        return 20.0


def build_client(settings: Settings) -> Zep:
    return Zep(api_key=settings.zep_api_key, timeout=zep_request_timeout_s())


# Re-exported, not defined here: these derive identifiers and never touch the
# SDK, so they live in ``graph.identity`` where a service without ``zep_cloud``
# installed can import them. See that module for why.
from graph.identity import (  # noqa: E402
    agent_graph_user_id,
    agent_thread_id,
    brainstorm_session_thread_id,
    memory_graph_thread_id,
    memory_graph_user_id,
    shape_thread_id,
    zep_identity_user_id,
)


def ensure_agent_graph(
    client: Zep,
    *,
    user_id: str,
    graph_id: str,
    first_name: str | None = None,
    last_name: str | None = None,
    email: str | None = None,
    agent_id: str | None = None,
) -> tuple[str, str]:
    """Provision the isolated Zep user and thread for one library graph.

    ``agent_id`` is accepted only for backward-compatible callers; prefer ``graph_id``.
    """
    gid = str(graph_id or agent_id or "").strip()
    if not gid:
        raise ValueError("graph_id is required to provision an agent graph")
    graph_user_id = agent_graph_user_id(user_id, gid)
    get_or_create_user(
        client,
        graph_user_id,
        first_name=first_name,
        last_name=last_name,
        email=email,
    )
    thread_id = agent_thread_id(graph_user_id)
    ensure_thread(client, thread_id, graph_user_id)
    return graph_user_id, thread_id


def _is_duplicate_error(exc: ApiError) -> bool:
    body = exc.body if isinstance(exc.body, dict) else {}
    message = str(body.get("message", "")).lower()
    return exc.status_code == 400 and "already exists" in message


def get_or_create_user(
    client: Zep,
    user_id: str,
    *,
    first_name: str | None = None,
    last_name: str | None = None,
    email: str | None = None,
) -> None:
    """Create the Zep user if needed and enforce the custom-only ontology.

    ``first_name`` / ``last_name`` / ``email`` apply only on create. Existing
    users are never renamed — binding a new agent to an existing library graph
    must not overwrite the User node display name.
    """
    try:
        client.user.add(
            user_id=user_id,
            first_name=first_name,
            last_name=last_name,
            email=email,
            disable_default_ontology=True,
        )
    except ApiError as exc:
        if _is_duplicate_error(exc):
            # Existing users may have been created before we disabled Zep's
            # default ontology, so make repeat runs converge on custom-only.
            # Intentionally omit first_name/last_name/email so rebinding an
            # agent cannot rename the User node.
            client.user.update(
                user_id=user_id,
                disable_default_ontology=True,
            )
            return
        raise


def web_thread_id(user_id: str) -> str:
    """Stable thread for the shared web UI — survives server restarts."""
    return f"{user_id}-web"


def ensure_thread(client: Zep, thread_id: str, user_id: str) -> None:
    """Create the thread if needed and verify it exists in Zep.

    One retry after a short pause covers Zep's eventual consistency between
    a create and the read that confirms it; a thread still missing after that
    raises.
    """
    for attempt in range(2):
        try:
            client.thread.get(thread_id=thread_id)
            return  # confirmed exists
        except ApiError as exc:
            if exc.status_code != 404:
                raise
            if attempt:
                raise
            # Thread not found — try to create it
            try:
                client.thread.create(thread_id=thread_id, user_id=user_id)
            except ApiError as create_exc:
                if not _is_duplicate_error(create_exc):
                    raise
            # Give Zep a moment to propagate
            time.sleep(0.5)


def warm_user(client: Zep, user_id: str) -> None:
    """Hint Zep to load one user graph for low-latency search. Best effort.

    Library graphs are Zep users (search passes ``user_id``), so this is
    ``user.warm``, not ``graph.warm``. Creating a thread warms the graph too.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return
    try:
        client.user.warm(user_id=uid)
    except Exception as exc:  # noqa: BLE001 - a missed warm only costs the first search
        logger.warning("zep user warm failed user=%s: %s", uid, exc)


def delete_episode(client: Zep, episode_uuid: str) -> None:
    """Delete one graph episode and cascade to unshared nodes/edges."""
    client.graph.episode.delete(uuid_=episode_uuid)


def update_node(
    client: Zep,
    uuid: str,
    *,
    name: str | None = None,
    summary: str | None = None,
    labels: list[str] | None = None,
    attributes: dict[str, object | None] | None = None,
) -> object:
    """Patch an entity node. Attributes merge; set a key to None to delete it."""
    kwargs: dict[str, object] = {}
    if name is not None:
        kwargs["name"] = name
    if summary is not None:
        kwargs["summary"] = summary
    if labels is not None:
        kwargs["labels"] = labels
    if attributes is not None:
        kwargs["attributes"] = attributes
    return client.graph.node.update(uuid_=uuid, **kwargs)


def update_edge(
    client: Zep,
    uuid: str,
    *,
    name: str | None = None,
    fact: str | None = None,
    attributes: dict[str, object | None] | None = None,
    valid_at: str | None = None,
    invalid_at: str | None = None,
    expired_at: str | None = None,
) -> object:
    """Patch an entity edge. Attributes merge; set a key to None to delete it.

    ``valid_at``/``invalid_at``/``expired_at`` are Zep's native bitemporal
    edge fields (UTC ISO-8601). Leave them unset to preserve Zep's own
    values — only pass them when a caller has an explicit time directive to
    apply (e.g. "come into effect after 5 hours").
    """
    kwargs: dict[str, object] = {}
    if name is not None:
        kwargs["name"] = name
    if fact is not None:
        kwargs["fact"] = fact
    if attributes is not None:
        kwargs["attributes"] = attributes
    if valid_at is not None:
        kwargs["valid_at"] = valid_at
    if invalid_at is not None:
        kwargs["invalid_at"] = invalid_at
    if expired_at is not None:
        kwargs["expired_at"] = expired_at
    return client.graph.edge.update(uuid_=uuid, **kwargs)


def delete_node(client: Zep, uuid: str) -> None:
    """Delete a node and cascade-delete its connected edges."""
    client.graph.node.delete(uuid_=uuid)


def delete_edge(client: Zep, uuid: str) -> None:
    """Delete an edge without removing its endpoint nodes."""
    client.graph.edge.delete(uuid_=uuid)


def add_fact_triple(
    client: Zep,
    user_id: str,
    *,
    fact: str,
    fact_name: str,
    source_node_name: str | None = None,
    target_node_name: str | None = None,
    source_node_uuid: str | None = None,
    target_node_uuid: str | None = None,
    source_node_labels: list[str] | None = None,
    target_node_labels: list[str] | None = None,
    source_node_summary: str | None = None,
    target_node_summary: str | None = None,
    source_node_attributes: dict[str, object | None] | None = None,
    target_node_attributes: dict[str, object | None] | None = None,
    edge_attributes: dict[str, object | None] | None = None,
    created_at: str | None = None,
    valid_at: str | None = None,
    invalid_at: str | None = None,
    expired_at: str | None = None,
    poll_seconds: float = 8.0,
) -> dict[str, object | None]:
    """Add a fact triple and briefly poll until the async task finishes.

    ``created_at``/``valid_at``/``invalid_at``/``expired_at`` are Zep's
    native bitemporal edge fields (UTC ISO-8601). Leave them unset to let
    Zep apply its own defaults — only pass them when the caller has an
    explicit time directive to apply (e.g. "stop this after 5 hours").
    """
    kwargs: dict[str, object] = {
        "user_id": user_id,
        "fact": fact,
        "fact_name": fact_name,
    }
    if source_node_name is not None:
        kwargs["source_node_name"] = source_node_name
    if target_node_name is not None:
        kwargs["target_node_name"] = target_node_name
    if source_node_uuid is not None:
        kwargs["source_node_uuid"] = source_node_uuid
    if target_node_uuid is not None:
        kwargs["target_node_uuid"] = target_node_uuid
    if source_node_labels is not None:
        kwargs["source_node_labels"] = source_node_labels
    if target_node_labels is not None:
        kwargs["target_node_labels"] = target_node_labels
    if source_node_summary is not None:
        kwargs["source_node_summary"] = source_node_summary
    if target_node_summary is not None:
        kwargs["target_node_summary"] = target_node_summary
    if source_node_attributes is not None:
        kwargs["source_node_attributes"] = source_node_attributes
    if target_node_attributes is not None:
        kwargs["target_node_attributes"] = target_node_attributes
    if edge_attributes is not None:
        kwargs["edge_attributes"] = edge_attributes
    if created_at is not None:
        kwargs["created_at"] = created_at
    if valid_at is not None:
        kwargs["valid_at"] = valid_at
    if invalid_at is not None:
        kwargs["invalid_at"] = invalid_at
    if expired_at is not None:
        kwargs["expired_at"] = expired_at

    result = client.graph.add_fact_triple(**kwargs)
    task_id = getattr(result, "task_id", None)
    out: dict[str, object | None] = {
        "task_id": task_id,
        "status": None,
        "edge_uuid": None,
        "source_node_uuid": None,
        "target_node_uuid": None,
    }
    if not task_id:
        return out

    deadline = time.monotonic() + max(0.0, poll_seconds)
    while True:
        task = client.task.get(task_id=task_id)
        status = getattr(task, "status", None)
        out["status"] = status
        if status == "succeeded":
            params = getattr(task, "params", None) or {}
            if isinstance(params, dict):
                out["edge_uuid"] = params.get("edge_uuid")
                out["source_node_uuid"] = params.get("source_node_uuid")
                out["target_node_uuid"] = params.get("target_node_uuid")
            return out
        if status == "failed":
            error = getattr(task, "error", None) or "fact triple task failed"
            raise RuntimeError(str(error))
        if time.monotonic() >= deadline:
            return out
        time.sleep(0.75)
