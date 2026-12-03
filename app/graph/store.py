"""Persist user-owned reusable memory graphs and bind them to agents.

Graphs are first-class in ``graphs`` and their Zep data lives in the
memory project (``ZEP_API_KEY``). Session, Brainstorm, and agent wake context
all select from this shared library.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core import http_pool

from core.paths import data_dir

logger = logging.getLogger(__name__)

_DATA_DIR = data_dir("graphs")


def new_graph_id() -> str:
    """Plain UUID — ``graphs.graph_id`` is a uuid PK in the v2 schema."""
    return str(uuid.uuid4())


@dataclass
class AgentGraph:
    user_id: str
    graph_id: str
    name: str = ""
    description: str = ""
    zep_user_id: str = ""
    thread_id: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "graph_id": self.graph_id or new_graph_id(),
            "name": self.name or "",
            "description": self.description or "",
            "zep_user_id": self.zep_user_id or "",
            "thread_id": self.thread_id or "",
            "created_at": self.created_at or time.time(),
            "updated_at": self.updated_at or time.time(),
        }

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "graph_id": self.graph_id,
            "name": self.name,
            "description": self.description,
            "zep_user_id": self.zep_user_id,
            "thread_id": self.thread_id,
            "provisioned": bool(self.zep_user_id and self.thread_id),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AgentGraph":
        created = raw.get("created_at") or 0
        updated = raw.get("updated_at") or 0
        try:
            if isinstance(created, str):
                created_f = time.time()
            else:
                created_f = float(created)
        except (TypeError, ValueError):
            created_f = time.time()
        try:
            if isinstance(updated, str):
                updated_f = time.time()
            else:
                updated_f = float(updated)
        except (TypeError, ValueError):
            updated_f = time.time()
        return cls(
            user_id=str(raw.get("user_id") or ""),
            graph_id=str(raw.get("graph_id") or new_graph_id()),
            name=str(raw.get("name") or ""),
            description=str(raw.get("description") or ""),
            zep_user_id=str(raw.get("zep_user_id") or ""),
            thread_id=str(raw.get("thread_id") or ""),
            created_at=created_f,
            updated_at=updated_f,
        )


class JsonFileGraphStore:
    def __init__(self, root: Path = _DATA_DIR) -> None:
        self._root = root
        self._lock = threading.Lock()
        self._index_path = root / "_index.json"

    def _read_index(self) -> list[dict[str, Any]]:
        if not self._index_path.exists():
            return []
        try:
            raw = json.loads(self._index_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("graph index read failed: %s", exc)
            return []
        return [
            row for row in (raw if isinstance(raw, list) else []) if isinstance(row, dict)
        ]

    def _write_index(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self._root.mkdir(parents=True, exist_ok=True)
            self._index_path.write_text(
                json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    def upsert(self, graph: AgentGraph) -> AgentGraph:
        now = time.time()
        graph.created_at = graph.created_at or now
        graph.updated_at = now
        if not graph.graph_id:
            graph.graph_id = new_graph_id()
        rows = [
            row
            for row in self._read_index()
            if str(row.get("graph_id") or "") != graph.graph_id
        ]
        rows.append(graph.to_dict())
        self._write_index(rows)
        return graph

    def list_for_user(self, user_id: str) -> list[AgentGraph]:
        return [
            AgentGraph.from_dict(row)
            for row in self._read_index()
            if str(row.get("user_id") or "") == user_id
        ]

    def get_by_graph_id(self, graph_id: str) -> AgentGraph | None:
        gid = str(graph_id or "").strip()
        if not gid:
            return None
        for row in self._read_index():
            if str(row.get("graph_id") or "") == gid:
                return AgentGraph.from_dict(row)
        return None

    def delete_by_graph_id(self, graph_id: str) -> bool:
        gid = str(graph_id or "").strip()
        rows = self._read_index()
        kept = [row for row in rows if str(row.get("graph_id") or "") != gid]
        if len(kept) == len(rows):
            return False
        self._write_index(kept)
        return True


class SupabaseGraphStore:
    def __init__(self, url: str, service_key: str) -> None:
        self._endpoint = f"{url.rstrip('/')}/rest/v1/graphs"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=representation",
        }

    def upsert(self, graph: AgentGraph) -> AgentGraph:
        now = time.time()
        graph.created_at = graph.created_at or now
        graph.updated_at = now
        if not graph.graph_id:
            graph.graph_id = new_graph_id()
        row = {
            "graph_id": graph.graph_id,
            "user_id": graph.user_id,
            "name": graph.name or "",
            "description": graph.description or "",
            "zep_user_id": graph.zep_user_id or "",
            "thread_id": graph.thread_id or "",
        }
        resp = http_pool.post(
            self._endpoint,
            headers=self._headers,
            params={"on_conflict": "graph_id"},
            json=row,
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and data:
            return AgentGraph.from_dict(data[0])
        return graph

    def list_for_user(self, user_id: str) -> list[AgentGraph]:
        """Library listing skips mode-anchor graphs owned by brainstorm/shape.

        Those graphs carry a ``__conduence_*__`` description marker so shape
        workspaces and the brainstorm anchor never surface as user-created
        memory graphs in ``/api/graphs``.
        """
        resp = http_pool.get(
            self._endpoint,
            headers=self._headers,
            # Repeated description=neq filters (implicit AND, supported by
            # every PostgREST the project has run): logical ``not.and=(...)``
            # parses only on some PostgREST builds, and a parse failure 400s
            # every user listing.
            params=[
                ("user_id", f"eq.{user_id}"),
                ("description", "neq.__conduence_shape__"),
                ("description", "neq.__conduence_brainstorm__"),
                ("select", "*"),
                ("order", "updated_at.desc"),
            ],
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return []
        return [AgentGraph.from_dict(row) for row in data if isinstance(row, dict)]

    def get_by_graph_id(self, graph_id: str) -> AgentGraph | None:
        gid = str(graph_id or "").strip()
        if not gid:
            return None
        resp = http_pool.get(
            self._endpoint,
            headers=self._headers,
            params={"graph_id": f"eq.{gid}", "select": "*", "limit": "1"},
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return AgentGraph.from_dict(data[0])
        return None

    def delete_by_graph_id(self, graph_id: str) -> bool:
        gid = str(graph_id or "").strip()
        if not gid:
            return False
        resp = http_pool.delete(
            self._endpoint,
            headers=self._headers,
            params={"graph_id": f"eq.{gid}"},
            timeout=15.0,
        )
        resp.raise_for_status()
        return True


def _default_store() -> JsonFileGraphStore | SupabaseGraphStore:
    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not (url and key):
        return JsonFileGraphStore()
    store = SupabaseGraphStore(url, key)
    try:
        resp = http_pool.get(
            store._endpoint,
            headers=store._headers,
            params={"select": "graph_id", "limit": "1"},
            timeout=10.0,
        )
        if resp.status_code < 400:
            return store
        logger.warning(
            "graphs table unavailable (HTTP %s); using local JSON store",
            resp.status_code,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("graph store probe failed (%s); using local JSON", exc)
    return JsonFileGraphStore()


_store: JsonFileGraphStore | SupabaseGraphStore | None = None


def graph_store() -> JsonFileGraphStore | SupabaseGraphStore:
    global _store
    if _store is None:
        _store = _default_store()
    return _store


def list_user_graphs(user_id: str) -> list[AgentGraph]:
    return graph_store().list_for_user(user_id)


def get_user_graph(user_id: str, graph_id: str) -> AgentGraph | None:
    graph = graph_store().get_by_graph_id(graph_id)
    if graph is None or graph.user_id != user_id:
        return None
    return graph


def save_user_graph(
    *,
    user_id: str,
    name: str,
    description: str = "",
    zep_user_id: str = "",
    thread_id: str = "",
    graph_id: str = "",
) -> AgentGraph:
    graph = AgentGraph(
        user_id=user_id,
        graph_id=str(graph_id or "").strip() or new_graph_id(),
        name=str(name or "").strip() or "Untitled graph",
        description=str(description or "").strip(),
        zep_user_id=str(zep_user_id or "").strip(),
        thread_id=str(thread_id or "").strip(),
    )
    return graph_store().upsert(graph)


def _resolve_owner_identity(
    user_id: str,
    first_name: str | None,
    last_name: str | None,
    email: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Fill in any missing identity fields from the durable user profile.

    Callers that already have the ``AuthedUser`` (e.g. the API layer) should
    pass its ``first_name``/``last_name``/``email`` straight through. Callers
    deeper in the stack that only have a bare ``user_id`` get it resolved
    from ``user_profiles`` so every provisioned Zep user is still attributed
    to the real, currently logged-in owner.
    """
    if first_name or last_name or email:
        return first_name, last_name, email
    from storage.user_profile_store import resolve_owner_identity

    return resolve_owner_identity(user_id)


def create_and_provision_graph(
    *,
    memory_zep: Any,
    user_id: str,
    name: str,
    description: str = "",
    owner_first_name: str | None = None,
    owner_last_name: str | None = None,
    owner_email: str | None = None,
) -> AgentGraph:
    """Create a reusable memory row and mint its isolated Zep user/thread.

    ``name`` is the graph's own title, stored on the ``AgentGraph`` row and
    used everywhere in this app's UI. The underlying Zep User node's
    identity fields (``first_name``/``last_name``/``email``) are set from the
    currently logged-in owner instead, so Zep's own dashboard attributes the
    graph to a real person rather than a topic title. Identity is applied on
    first mint only — rebinding an agent later must not rename that user node.
    """
    from graph.zep_client import ensure_agent_graph

    display_name = str(name or "").strip() or "Untitled graph"
    graph = save_user_graph(
        user_id=user_id,
        name=display_name,
        description=description,
    )
    first_name, last_name, email = _resolve_owner_identity(
        user_id, owner_first_name, owner_last_name, owner_email
    )
    zep_user_id, thread_id = ensure_agent_graph(
        memory_zep,
        user_id=user_id,
        graph_id=graph.graph_id,
        first_name=first_name,
        last_name=last_name,
        email=email,
    )
    graph.zep_user_id = zep_user_id
    graph.thread_id = thread_id
    stored = graph_store().upsert(graph)
    _confirmed[key] = time.monotonic()
    return stored


#: Graphs this process has confirmed in the memory Zep project, and when.
#: Confirming one is two or three Zep calls, and deploying one agent used to
#: confirm the same graph three times in a few seconds (create, deploy, go
#: Active) — on Zep's FREE plan, five requests per window, the third answered
#: 429 and the agent failed to deploy with "persist Active failed".
_CONFIRMED_TTL_S = 6 * 3600.0
_confirmed: dict[str, float] = {}


def ensure_graph_provisioned(
    *,
    memory_zep: Any,
    graph: AgentGraph,
    owner_first_name: str | None = None,
    owner_last_name: str | None = None,
    owner_email: str | None = None,
) -> AgentGraph:
    """Ensure a reusable memory graph exists in the memory Zep project.

    Existing rows may contain ids created in the old agent project. Always
    replay idempotent provisioning against ``memory_zep`` so those stable ids
    are created in the memory project too. The Zep User's identity fields are
    attributed to the currently logged-in owner (only applied on first mint;
    ``get_or_create_user`` never renames existing users).
    """
    from graph.zep_client import ensure_agent_graph

    key = f"{graph.user_id}|{graph.graph_id}"
    confirmed_at = _confirmed.get(key)
    if (
        confirmed_at is not None
        and time.monotonic() - confirmed_at < _CONFIRMED_TTL_S
        and graph.zep_user_id
        and graph.thread_id
    ):
        return graph

    first_name, last_name, email = _resolve_owner_identity(
        graph.user_id, owner_first_name, owner_last_name, owner_email
    )
    zep_user_id, thread_id = ensure_agent_graph(
        memory_zep,
        user_id=graph.user_id,
        graph_id=graph.graph_id,
        first_name=first_name,
        last_name=last_name,
        email=email,
    )
    graph.zep_user_id = zep_user_id
    graph.thread_id = thread_id
    stored = graph_store().upsert(graph)
    _confirmed[key] = time.monotonic()
    return stored


def delete_user_graph(user_id: str, graph_id: str) -> bool:
    graph = get_user_graph(user_id, graph_id)
    if graph is None:
        return False
    return graph_store().delete_by_graph_id(graph_id)


def agents_using_graph(user_id: str, graph_id: str) -> list[str]:
    """Return agent_ids currently bound to this graph (best-effort from registry)."""
    gid = str(graph_id or "").strip()
    if not gid:
        return []
    try:
        from agents.store import AgentRegistry

        registry = AgentRegistry(user_id)
        hits: list[str] = []
        for a in registry.list_agents(include_archived=True):
            graphs = getattr(a, "graphs", None) or []
            if any(str(getattr(g, "graph_id", "") or "") == gid for g in graphs):
                hits.append(a.agent_id)
                continue
            if str(getattr(a, "graph_id", "") or "") == gid:
                hits.append(a.agent_id)
        return hits
    except Exception as exc:  # noqa: BLE001
        logger.warning("agents_using_graph failed: %s", exc)
        return []
