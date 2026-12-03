"""Durable Brainstorm sessions in Supabase or local JSON.

A user keeps every chat; the page lists them a page at a time. A session's
latest turns live in its ``messages`` jsonb, and turns that leave that window
move to ``brainstorm_messages_archive``. The active session id is cached on
``user_profiles.last_brainstorm_session_id``.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "brainstorm"
MessageTurn = tuple[str, str] | tuple[str, str, dict[str, Any]]

# The columns a session listing needs. ``messages`` (up to 15 turns, each with
# its rendered ui_payload) dominates a row, and the summary and working sets
# add kilobytes more; ``select=*`` made every listing download all of it.
_SESSION_LIST_COLUMNS = ",".join((
    "session_id",
    "user_id",
    "graph_id",
    "title",
    "thesis_preview",
    "message_count",
    "status",
    "pending_thesis_save",
    "current_thesis",
    "thesis_versions",
    "considered_node_names",
    "considered_edge_ids",
    "created_at",
    "updated_at",
))

# Every column BrainstormSession.from_row reads — i.e. all but ``messages``.
_SESSION_COLUMNS = ",".join((
    "session_id",
    "user_id",
    "graph_id",
    "title",
    "thesis_preview",
    "message_count",
    "status",
    "pending_thesis_save",
    "current_thesis",
    "thesis_versions",
    "considered_node_names",
    "considered_edge_ids",
    "version",
    "summary",
    "summary_covers",
    "archived_count",
    "working_set",
    "created_at",
    "updated_at",
))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _session_title_hint(text: str, *, limit: int = 80) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return "New brainstorm"
    return cleaned[:limit]


def _message_turn_parts(turn: MessageTurn) -> tuple[str, str, dict[str, Any] | None]:
    """Normalize legacy text turns and assistant turns carrying rendered UI."""
    role, content = turn[0], turn[1]
    ui_payload = turn[2] if len(turn) == 3 and isinstance(turn[2], dict) else None
    return str(role), str(content), ui_payload


def _visible_messages(stored: Any) -> list[dict[str, Any]]:
    """User/assistant turns with text, in the shape the chat UI restores."""
    if not isinstance(stored, list):
        return []
    messages: list[dict[str, Any]] = []
    for row in stored:
        if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
            continue
        content = str(row.get("content") or "")
        if not content.strip():
            continue
        message: dict[str, Any] = {
            "role": str(row.get("role") or ""),
            "content": content,
        }
        if isinstance(row.get("ui_payload"), dict):
            message["ui_payload"] = row["ui_payload"]
        messages.append(message)
    return messages


@dataclass
class BrainstormSession:
    session_id: str
    user_id: str
    title: str = ""
    thesis_preview: str = ""
    message_count: int = 0
    status: str = "active"
    graph_id: str = ""
    pending_thesis_save: dict[str, Any] | None = None
    current_thesis: dict[str, Any] | None = None
    thesis_versions: list[dict[str, Any]] = field(default_factory=list)
    considered_node_names: list[str] = field(default_factory=list)
    considered_edge_ids: list[str] = field(default_factory=list)
    # Bumped by every append; a turn that read version N saves with N expected.
    version: int = 0
    summary: str = ""
    # Archived turns ``summary`` includes, and turns archived so far: a
    # summary is being written while the second is ahead of the first.
    summary_covers: int = 0
    archived_count: int = 0
    working_set: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> BrainstormSession:
        pending = row.get("pending_thesis_save")
        current_thesis = row.get("current_thesis")
        versions = row.get("thesis_versions")
        return cls(
            session_id=str(row.get("session_id") or ""),
            user_id=str(row.get("user_id") or ""),
            title=str(row.get("title") or ""),
            thesis_preview=str(row.get("thesis_preview") or ""),
            message_count=int(row.get("message_count") or 0),
            status=str(row.get("status") or "active"),
            graph_id=str(row.get("graph_id") or ""),
            pending_thesis_save=pending if isinstance(pending, dict) else None,
            current_thesis=current_thesis if isinstance(current_thesis, dict) else None,
            thesis_versions=[
                version for version in (versions or []) if isinstance(version, dict)
            ],
            considered_node_names=[
                str(name) for name in (row.get("considered_node_names") or []) if str(name or "").strip()
            ],
            considered_edge_ids=[
                str(eid) for eid in (row.get("considered_edge_ids") or []) if str(eid or "").strip()
            ],
            version=int(row.get("version") or 0),
            summary=str(row.get("summary") or ""),
            summary_covers=int(row.get("summary_covers") or 0),
            archived_count=int(row.get("archived_count") or 0),
            working_set=row["working_set"] if isinstance(row.get("working_set"), dict) else {},
            created_at=str(row.get("created_at") or ""),
            updated_at=str(row.get("updated_at") or ""),
        )


#: A session keeps at most this many stored turns (the schema enforces it).
MAX_SESSION_MESSAGES = 15
#: Turns leave the window in blocks of at least this many, so the history a
#: prompt starts with stays the same for several turns.
FOLD_BLOCK = 6


def fold_count(stored: int, new: int) -> int:
    """How many of the oldest turns leave the window when ``new`` join ``stored``.

    Mirrors ``append_brainstorm_turn`` in supabase/migrations: nothing until
    the window would overflow, then at least one block.
    """
    total = stored + new
    if total <= MAX_SESSION_MESSAGES:
        return 0
    return min(max(total - MAX_SESSION_MESSAGES, FOLD_BLOCK), total)


@dataclass(frozen=True)
class AppendResult:
    """What one append did. ``status`` is ``ok``, ``conflict`` (another turn
    saved first; ``version`` is the current one) or ``missing``."""

    status: str
    version: int = 0
    folded: int = 0
    message_count: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _new_message_rows(turns: list[MessageTurn], now: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for turn in turns:
        role, content, ui_payload = _message_turn_parts(turn)
        text = content.strip()
        if role not in ("user", "assistant") or not text:
            continue
        row: dict[str, Any] = {"role": role, "content": text, "created_at": now}
        if ui_payload:
            row["ui_payload"] = ui_payload
        rows.append(row)
    return rows


def _union(existing: list[Any], added: list[Any]) -> list[str]:
    """``existing`` then each new non-blank name, first seen first."""
    names = (str(name or "").strip() for name in [*existing, *added])
    return list(dict.fromkeys(name for name in names if name))


def _first_user_title(turns: list[MessageTurn]) -> str | None:
    first_user = next(
        (_message_turn_parts(turn)[1] for turn in turns if turn[0] == "user"), ""
    )
    return _session_title_hint(first_user) if first_user else None


@dataclass
class BrainstormStore:
    """High-level API used by server.py for Brainstorm mode."""

    def list_sessions(
        self,
        user_id: str,
        *,
        graph_id: str | None = None,
        limit: int | None = None,
        session_id: str | None = None,
    ) -> list[BrainstormSession]:
        """The user's sessions, most recently updated first.

        ``limit`` caps how many come back (the page asks for one more than it
        shows, to know whether there is a next page); ``session_id`` narrows
        the listing to that one session, to ask whether it is in the graph.
        """
        raise NotImplementedError

    def get_session(self, session_id: str) -> BrainstormSession | None:
        raise NotImplementedError

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def get_session_with_messages(
        self, session_id: str
    ) -> tuple[BrainstormSession | None, list[dict[str, Any]]]:
        """The session row and its visible turns, for reopening a thread."""
        session = self.get_session(session_id)
        if session is None:
            return None, []
        return session, self.get_messages(session_id)

    def get_active_session_id(self, user_id: str) -> str | None:
        raise NotImplementedError

    def set_active_session_id(self, user_id: str, session_id: str | None) -> None:
        raise NotImplementedError

    def create_session(
        self,
        user_id: str,
        *,
        title: str = "",
        graph_id: str = "",
        session_id: str = "",
    ) -> BrainstormSession:
        """``session_id`` is one the page already opened the chat under; the
        store mints one when it is empty."""
        raise NotImplementedError

    def update_session(self, session_id: str, **fields: Any) -> None:
        raise NotImplementedError

    def delete_session(self, session_id: str) -> None:
        raise NotImplementedError

    def append_messages(
        self,
        session_id: str,
        user_id: str,
        turns: list[MessageTurn],
    ) -> None:
        """Append unconditionally (no version check)."""
        self.append_turn(session_id, user_id, turns)

    def append_turn(
        self,
        session_id: str,
        user_id: str,
        turns: list[MessageTurn],
        *,
        expected_version: int | None = None,
        considered_node_names: list[str] | None = None,
        considered_edge_ids: list[str] | None = None,
        working_set: dict[str, Any] | None = None,
    ) -> AppendResult:
        """Append turns in one atomic step, folding overflow into the archive.

        With ``expected_version`` the append happens only if no other turn
        saved since that version was read; otherwise it reports ``conflict``.
        Considered lists are this turn's; they join the stored sets, first
        seen first, so two turns saving together keep both. ``working_set``,
        when given, replaces the stored one.
        """
        raise NotImplementedError

    def archived_turns(self, session_id: str, *, from_seq: int) -> list[dict[str, Any]]:
        """Turns that left the window, oldest first, from position ``from_seq``:
        ``{"seq", "role", "content"}``."""
        raise NotImplementedError

    def set_summary(
        self, session_id: str, *, summary: str, covers: int, expected_covers: int
    ) -> bool:
        """Store a summary of archived turns up to ``covers``, unless another
        write moved the summary past ``expected_covers`` first."""
        raise NotImplementedError

    def ensure_active_session(
        self, user_id: str, *, title_hint: str = "", graph_id: str = ""
    ) -> BrainstormSession:
        gid = str(graph_id or "").strip()
        if not gid:
            raise ValueError("library graph_id is required")
        active_id = self.get_active_session_id(user_id)
        if active_id:
            existing = self.get_session(active_id)
            if (
                existing is not None
                and existing.status == "active"
                and existing.graph_id == gid
            ):
                return existing
        title = _session_title_hint(title_hint)
        session = self.create_session(user_id, title=title, graph_id=gid)
        self.set_active_session_id(user_id, session.session_id)
        return session


class JsonFileBrainstormStore(BrainstormStore):
    def __init__(self, root: Path = _DATA_DIR) -> None:
        self._root = root
        self._lock = threading.Lock()

    def _path(self, user_id: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in user_id)
        return self._root / f"{safe}.json"

    def _read(self, user_id: str) -> dict[str, Any]:
        path = self._path(user_id)
        if not path.exists():
            return {"active_session_id": None, "sessions": [], "messages": []}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("brainstorm read failed for %s: %s", user_id, exc)
            return {"active_session_id": None, "sessions": [], "messages": []}
        if not isinstance(raw, dict):
            return {"active_session_id": None, "sessions": [], "messages": []}
        return raw

    def _write(self, user_id: str, doc: dict[str, Any]) -> None:
        with self._lock:
            self._write_unlocked(user_id, doc)

    def _write_unlocked(self, user_id: str, doc: dict[str, Any]) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        self._path(user_id).write_text(
            json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _user_id_for_session(self, session_id: str) -> str | None:
        for path in self._root.glob("*.json"):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            for row in doc.get("sessions") or []:
                if isinstance(row, dict) and row.get("session_id") == session_id:
                    return str(row.get("user_id") or "")
        return None

    def list_sessions(
        self,
        user_id: str,
        *,
        graph_id: str | None = None,
        limit: int | None = None,
        session_id: str | None = None,
    ) -> list[BrainstormSession]:
        doc = self._read(user_id)
        sessions = [
            BrainstormSession.from_row(row)
            for row in (doc.get("sessions") or [])
            if isinstance(row, dict)
        ]
        gid = str(graph_id or "").strip()
        if gid:
            sessions = [s for s in sessions if s.graph_id == gid]
        if session_id:
            sessions = [s for s in sessions if s.session_id == session_id]
        ordered = sorted(sessions, key=lambda s: s.updated_at or s.created_at, reverse=True)
        return ordered[:limit] if limit is not None else ordered

    def get_session(self, session_id: str) -> BrainstormSession | None:
        uid = self._user_id_for_session(session_id)
        if not uid:
            return None
        for session in self.list_sessions(uid):
            if session.session_id == session_id:
                return session
        return None

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        uid = self._user_id_for_session(session_id)
        if not uid:
            return []
        doc = self._read(uid)
        rows = [
            row
            for row in (doc.get("messages") or [])
            if isinstance(row, dict) and row.get("session_id") == session_id
        ]
        rows.sort(key=lambda r: str(r.get("created_at") or ""))
        return _visible_messages(rows)

    def get_active_session_id(self, user_id: str) -> str | None:
        value = self._read(user_id).get("active_session_id")
        return str(value) if value else None

    def set_active_session_id(self, user_id: str, session_id: str | None) -> None:
        doc = self._read(user_id)
        doc["active_session_id"] = session_id
        self._write(user_id, doc)

    def create_session(
        self,
        user_id: str,
        *,
        title: str = "",
        graph_id: str = "",
        session_id: str = "",
    ) -> BrainstormSession:
        gid = str(graph_id or "").strip()
        if not gid:
            raise ValueError("library graph_id is required")
        now = _utc_now_iso()
        session_id = session_id or str(uuid.uuid4())
        row = {
            "session_id": session_id,
            "user_id": user_id,
            "graph_id": gid,
            "title": title or "New brainstorm",
            "thesis_preview": "",
            "message_count": 0,
            "status": "active",
            "pending_thesis_save": None,
            "current_thesis": None,
            "thesis_versions": [],
            "considered_node_names": [],
            "considered_edge_ids": [],
            "created_at": now,
            "updated_at": now,
        }
        doc = self._read(user_id)
        doc.setdefault("sessions", []).append(row)
        self._write(user_id, doc)
        return BrainstormSession.from_row(row)

    def update_session(self, session_id: str, **fields: Any) -> None:
        uid = self._user_id_for_session(session_id)
        if not uid:
            return
        doc = self._read(uid)
        now = _utc_now_iso()
        for row in doc.get("sessions") or []:
            if not isinstance(row, dict) or row.get("session_id") != session_id:
                continue
            row.update(fields)
            row["updated_at"] = now
            break
        self._write(uid, doc)

    def delete_session(self, session_id: str) -> None:
        uid = self._user_id_for_session(session_id)
        if not uid:
            return
        doc = self._read(uid)
        doc["sessions"] = [
            row
            for row in (doc.get("sessions") or [])
            if not (isinstance(row, dict) and row.get("session_id") == session_id)
        ]
        for key in ("messages", "archive"):
            doc[key] = [
                row
                for row in (doc.get(key) or [])
                if not (isinstance(row, dict) and row.get("session_id") == session_id)
            ]
        if doc.get("active_session_id") == session_id:
            doc["active_session_id"] = None
        self._write(uid, doc)

    def append_turn(
        self,
        session_id: str,
        user_id: str,
        turns: list[MessageTurn],
        *,
        expected_version: int | None = None,
        considered_node_names: list[str] | None = None,
        considered_edge_ids: list[str] | None = None,
        working_set: dict[str, Any] | None = None,
    ) -> AppendResult:
        with self._lock:
            doc = self._read(user_id)
            row = next(
                (
                    r
                    for r in (doc.get("sessions") or [])
                    if isinstance(r, dict) and r.get("session_id") == session_id
                ),
                None,
            )
            if row is None:
                return AppendResult("missing")
            version = int(row.get("version") or 0)
            if expected_version is not None and version != expected_version:
                return AppendResult("conflict", version=version)
            now = _utc_now_iso()
            new_rows = [
                {"id": str(uuid.uuid4()), "session_id": session_id, "user_id": user_id, **message}
                for message in _new_message_rows(turns, now)
            ]
            others = [
                m
                for m in (doc.get("messages") or [])
                if not (isinstance(m, dict) and m.get("session_id") == session_id)
            ]
            mine = [
                m
                for m in (doc.get("messages") or [])
                if isinstance(m, dict) and m.get("session_id") == session_id
            ]
            folded = fold_count(len(mine), len(new_rows))
            combined = mine + new_rows
            first_seq = int(row.get("archived_count") or 0)
            doc.setdefault("archive", []).extend(
                {**message, "seq": first_seq + index}
                for index, message in enumerate(combined[:folded])
            )
            doc["messages"] = others + combined[folded:]
            row["archived_count"] = first_seq + folded
            row["message_count"] = int(row.get("message_count") or 0) + len(new_rows)
            row["version"] = version + 1
            row["updated_at"] = now
            title = _first_user_title(turns)
            if title and (not row.get("title") or row.get("title") == "New brainstorm"):
                row["title"] = title
            for key, added in (
                ("considered_node_names", considered_node_names),
                ("considered_edge_ids", considered_edge_ids),
            ):
                if added:
                    row[key] = _union(row.get(key) or [], added)
            if working_set is not None:
                row["working_set"] = dict(working_set)
            self._write_unlocked(user_id, doc)
            return AppendResult(
                "ok", version=version + 1, folded=folded, message_count=row["message_count"]
            )

    def archived_turns(self, session_id: str, *, from_seq: int) -> list[dict[str, Any]]:
        uid = self._user_id_for_session(session_id)
        if not uid:
            return []
        rows = [
            row
            for row in (self._read(uid).get("archive") or [])
            if isinstance(row, dict)
            and row.get("session_id") == session_id
            and int(row.get("seq") or 0) >= from_seq
        ]
        rows.sort(key=lambda r: int(r.get("seq") or 0))
        return [
            {
                "seq": int(r.get("seq") or 0),
                "role": str(r.get("role") or ""),
                "content": str(r.get("content") or ""),
            }
            for r in rows
        ]

    def _update_where(self, session_id: str, matches: Any, fields: dict[str, Any]) -> bool:
        uid = self._user_id_for_session(session_id)
        if not uid:
            return False
        with self._lock:
            doc = self._read(uid)
            for row in doc.get("sessions") or []:
                if isinstance(row, dict) and row.get("session_id") == session_id:
                    if not matches(row):
                        return False
                    row.update(fields)
                    row["updated_at"] = _utc_now_iso()
                    self._write_unlocked(uid, doc)
                    return True
        return False

    def set_summary(
        self, session_id: str, *, summary: str, covers: int, expected_covers: int
    ) -> bool:
        return self._update_where(
            session_id,
            lambda row: int(row.get("summary_covers") or 0) == expected_covers,
            {"summary": summary, "summary_covers": covers},
        )


class SupabaseBrainstormStore(BrainstormStore):
    """PostgREST session store on the v2 schema.

    Sessions bind to a user-owned library graph (many sessions per graph).
    Brainstorm never mints an anchor graph of its own.
    """

    def __init__(self, url: str, service_key: str) -> None:
        base = url.rstrip("/")
        self._sessions_endpoint = f"{base}/rest/v1/brainstorm_sessions"
        self._profiles_endpoint = f"{base}/rest/v1/user_profiles"
        self._append_endpoint = f"{base}/rest/v1/rpc/append_brainstorm_turn"
        self._archive_endpoint = f"{base}/rest/v1/brainstorm_messages_archive"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }
        # Module-level httpx.get/post/patch open a new TLS connection every
        # call, and opening a Desk chat costs several of them back to back.
        # httpx.Client is thread-safe and get_brainstorm_store caches one
        # instance per process; every call site keeps passing its own timeout=.
        self._client = httpx.Client(
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=10,
                keepalive_expiry=300.0,
            ),
        )

    def list_sessions(
        self,
        user_id: str,
        *,
        graph_id: str | None = None,
        limit: int | None = None,
        session_id: str | None = None,
    ) -> list[BrainstormSession]:
        params: dict[str, str] = {
            "user_id": f"eq.{user_id}",
            "select": _SESSION_LIST_COLUMNS,
            "order": "updated_at.desc",
        }
        gid = str(graph_id or "").strip()
        if gid:
            params["graph_id"] = f"eq.{gid}"
        if session_id:
            params["session_id"] = f"eq.{session_id}"
        if limit is not None:
            params["limit"] = str(max(0, int(limit)))
        resp = self._client.get(
            self._sessions_endpoint,
            headers=self._headers,
            params=params,
            timeout=10.0,
        )
        resp.raise_for_status()
        return [
            BrainstormSession.from_row(row)
            for row in resp.json()
            if isinstance(row, dict)
        ]

    def get_session(self, session_id: str) -> BrainstormSession | None:
        resp = self._client.get(
            self._sessions_endpoint,
            headers=self._headers,
            params={
                "session_id": f"eq.{session_id}",
                "select": _SESSION_COLUMNS,
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            return None
        return BrainstormSession.from_row(rows[0])

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        """Turns live in the session's ``messages`` jsonb in the v2 schema."""
        resp = self._client.get(
            self._sessions_endpoint,
            headers=self._headers,
            params={"session_id": f"eq.{session_id}", "select": "messages", "limit": "1"},
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows or not isinstance(rows[0], dict):
            return []
        return _visible_messages(rows[0].get("messages"))

    def get_session_with_messages(
        self, session_id: str
    ) -> tuple[BrainstormSession | None, list[dict[str, Any]]]:
        """One read for the row and its turns instead of get_session + get_messages."""
        resp = self._client.get(
            self._sessions_endpoint,
            headers=self._headers,
            params={
                "session_id": f"eq.{session_id}",
                "select": f"{_SESSION_COLUMNS},messages",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows or not isinstance(rows[0], dict):
            return None, []
        return BrainstormSession.from_row(rows[0]), _visible_messages(rows[0].get("messages"))

    def get_active_session_id(self, user_id: str) -> str | None:
        resp = self._client.get(
            self._profiles_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "select": "last_brainstorm_session_id",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            return None
        value = rows[0].get("last_brainstorm_session_id")
        return str(value) if value else None

    def set_active_session_id(self, user_id: str, session_id: str | None) -> None:
        now = _utc_now_iso()
        resp = self._client.patch(
            self._profiles_endpoint,
            headers=self._headers,
            params={"user_id": f"eq.{user_id}"},
            json={
                "last_brainstorm_session_id": session_id,
                "last_mode": "brainstorm" if session_id else None,
                "updated_at": now,
                "last_active_at": now,
            },
            timeout=10.0,
        )
        if resp.status_code == 404 or (resp.status_code == 200 and not resp.content):
            return
        resp.raise_for_status()

    def create_session(
        self,
        user_id: str,
        *,
        title: str = "",
        graph_id: str = "",
        session_id: str = "",
    ) -> BrainstormSession:
        gid = str(graph_id or "").strip()
        if not gid:
            raise ValueError("library graph_id is required")
        now = _utc_now_iso()
        payload: dict[str, Any] = {
            "graph_id": gid,
            "messages": [],
            "user_id": user_id,
            "title": title or "New brainstorm",
            "thesis_preview": "",
            "message_count": 0,
            "status": "active",
            "pending_thesis_save": None,
            "current_thesis": None,
            "thesis_versions": [],
            "considered_node_names": [],
            "considered_edge_ids": [],
            "created_at": now,
            "updated_at": now,
        }
        if session_id:
            payload["session_id"] = session_id
        resp = self._client.post(
            self._sessions_endpoint,
            headers={**self._headers, "Prefer": "return=representation"},
            json=[payload],
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        row = rows[0] if isinstance(rows, list) and rows else payload
        return BrainstormSession.from_row(row)

    def update_session(self, session_id: str, **fields: Any) -> None:
        patch = dict(fields)
        patch["updated_at"] = _utc_now_iso()
        resp = self._client.patch(
            self._sessions_endpoint,
            headers=self._headers,
            params={"session_id": f"eq.{session_id}"},
            json=patch,
            timeout=10.0,
        )
        resp.raise_for_status()

    def delete_session(self, session_id: str) -> None:
        session = self.get_session(session_id)
        resp = self._client.delete(
            self._sessions_endpoint,
            headers=self._headers,
            params={"session_id": f"eq.{session_id}"},
            timeout=10.0,
        )
        resp.raise_for_status()
        if session is not None:
            active = self.get_active_session_id(session.user_id)
            if active == session_id:
                self.set_active_session_id(session.user_id, None)

    def append_turn(
        self,
        session_id: str,
        user_id: str,
        turns: list[MessageTurn],
        *,
        expected_version: int | None = None,
        considered_node_names: list[str] | None = None,
        considered_edge_ids: list[str] | None = None,
        working_set: dict[str, Any] | None = None,
    ) -> AppendResult:
        """One RPC: append, fold overflow into the archive, bump the version.

        Replaces a read of the row, a read of its messages and a write of the
        whole array, which also let two turns saving together lose one.
        """
        new_messages = _new_message_rows(turns, _utc_now_iso())
        resp = self._client.post(
            self._append_endpoint,
            headers=self._headers,
            json={
                "p_session_id": session_id,
                "p_expected_version": expected_version,
                "p_messages": new_messages,
                "p_title": _first_user_title(turns),
                "p_considered_node_names": considered_node_names,
                "p_considered_edge_ids": considered_edge_ids,
                "p_working_set": working_set,
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        body = resp.json() if resp.content else {}
        body = body if isinstance(body, dict) else {}
        return AppendResult(
            status=str(body.get("status") or "missing"),
            version=int(body.get("version") or 0),
            folded=int(body.get("folded") or 0),
            message_count=int(body.get("message_count") or 0),
        )

    def archived_turns(self, session_id: str, *, from_seq: int) -> list[dict[str, Any]]:
        resp = self._client.get(
            self._archive_endpoint,
            headers=self._headers,
            params={
                "session_id": f"eq.{session_id}",
                "seq": f"gte.{int(from_seq)}",
                "select": "seq,message",
                "order": "seq.asc",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        turns: list[dict[str, Any]] = []
        for row in resp.json() or []:
            message = row.get("message") if isinstance(row, dict) else None
            if isinstance(message, dict):
                turns.append({
                    "seq": int(row.get("seq") or 0),
                    "role": str(message.get("role") or ""),
                    "content": str(message.get("content") or ""),
                })
        return turns

    def _patch_where(self, filters: dict[str, str], fields: dict[str, Any]) -> bool:
        """PATCH the session rows ``filters`` match; whether one did."""
        resp = self._client.patch(
            self._sessions_endpoint,
            headers={**self._headers, "Prefer": "return=representation"},
            params=filters,
            json=fields,
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json() if resp.content else []
        return bool(rows)

    def set_summary(
        self, session_id: str, *, summary: str, covers: int, expected_covers: int
    ) -> bool:
        return self._patch_where(
            {"session_id": f"eq.{session_id}", "summary_covers": f"eq.{int(expected_covers)}"},
            {"summary": summary, "summary_covers": int(covers)},
        )


_store: BrainstormStore | None = None


def get_brainstorm_store() -> BrainstormStore | None:
    global _store
    url = (os.getenv("SUPABASE_URL") or "").strip()
    service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if url and service_key:
        if _store is None or not isinstance(_store, SupabaseBrainstormStore):
            _store = SupabaseBrainstormStore(url, service_key)
            logger.info("brainstorm sessions: Supabase store (%s)", url)
        return _store
    if _store is None or not isinstance(_store, JsonFileBrainstormStore):
        _store = JsonFileBrainstormStore()
        logger.info("brainstorm sessions: local JSON store (%s)", _DATA_DIR)
    return _store


def save_confirmed_thesis(
    *,
    user_id: str,
    brainstorm_session_id: str | None,
    thesis: dict[str, Any],
    memory_text: str,
    zep_episode_id: str | None = None,
) -> str | None:
    """Persist the confirmed snapshot after its successful Zep memory write."""
    statement = str(thesis.get("statement") or "").strip()
    if not user_id or not statement:
        return None
    if not brainstorm_session_id:
        return None
    store = get_brainstorm_store()
    if store is None:
        return None
    session = store.get_session(brainstorm_session_id)
    if session is None or session.user_id != user_id:
        return None
    versions = list(session.thesis_versions)
    snapshot = dict(thesis)
    snapshot.update(
        {
            "version": len(versions) + 1,
            "status": "confirmed",
            "confirmed_at": _utc_now_iso(),
            "zep_episode_id": zep_episode_id,
            "memory_text": memory_text,
        }
    )
    versions.append(snapshot)
    store.update_session(
        brainstorm_session_id,
        current_thesis=snapshot,
        thesis_versions=versions,
        thesis_preview=statement,
    )
    return f"thesis-{snapshot['version']}"


def save_thesis_draft(
    *,
    user_id: str,
    brainstorm_session_id: str | None,
    thesis: dict[str, Any],
) -> dict[str, Any] | None:
    """Persist the latest reviewable draft without promoting it to memory."""
    statement = str(thesis.get("statement") or "").strip()
    if not user_id or not brainstorm_session_id or not statement:
        return None
    store = get_brainstorm_store()
    if store is None:
        return None
    session = store.get_session(brainstorm_session_id)
    if session is None or session.user_id != user_id:
        return None
    draft = dict(thesis)
    draft.update(
        {
            "version": len(session.thesis_versions) + 1,
            "status": "draft",
            "updated_at": _utc_now_iso(),
        }
    )
    store.update_session(
        brainstorm_session_id,
        current_thesis=draft,
        thesis_preview=statement,
    )
    return draft
