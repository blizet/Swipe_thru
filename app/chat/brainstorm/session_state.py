"""A Brainstorm session's context, signed and held by the browser between turns.

A turn used to start by reading the session row and its messages from
Supabase before anything else could run. The control plane now hands the page
a signed copy of what the next turn needs, after each turn and when a session
is opened; the page sends it back with its next message, and a valid copy
means that turn reads nothing. A missing, expired, tampered or foreign copy
falls back to one read, never to trusting the page: a copy the page could edit
would let it plant assistant turns the model reads as its own, or market ids
that drive tool calls.

The signature is an HMAC-SHA256 over the canonical JSON of the copy, keyed by
``BRAINSTORM_STATE_SIGNING_KEY``. With no key configured, a random key this
process makes at start signs instead: nothing outside the process can forge a
copy, and a restart or another instance only costs the turn its one read.
Configure the key to keep copies valid across those.
``BRAINSTORM_STATE_SIGNING_KEY_PREVIOUS`` keeps copies signed with the last key
valid through a rotation.

Pure: the clock and the keys are arguments, so nothing here reads the
environment except :func:`signing_keys`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from chat.brainstorm.working_set import WorkingSet

KEY_ENV = "BRAINSTORM_STATE_SIGNING_KEY"
PREVIOUS_KEY_ENV = "BRAINSTORM_STATE_SIGNING_KEY_PREVIOUS"

#: Bumped when the copy's shape changes, so an old copy is re-read, not misread.
FORMAT = 3
#: A copy older than this is re-read. Long enough for a working session; short
#: enough that an archived session or a changed graph cannot ride one for days.
MAX_AGE = timedelta(hours=12)
#: Clock skew allowed between the process that signed and the one verifying.
_FUTURE_SKEW = timedelta(minutes=5)
#: The page returns what it was given; anything larger was not issued here.
MAX_BLOB_CHARS = 262_144
#: Stored turns a session keeps (the schema's cap).
MAX_MESSAGES = 15

_BODY_KEYS = ("format", "issued_at", "kid", "state")


@dataclass(frozen=True)
class SessionState:
    """What a Brainstorm turn needs about its session before the reply.

    ``messages`` are the stored turns as ``(role, content)``, text only: the
    rendered cards stay in the database. ``version`` is the row version they
    were read at; the turn saves with it expected. ``summary_pending`` means a
    summary was being written when this was read, so the next turn reads the
    row again instead of trusting this copy.
    """

    user_id: str
    session_id: str
    graph_id: str
    zep_user_id: str
    graph_thread_id: str
    version: int
    messages: tuple[tuple[str, str], ...] = ()
    considered_node_names: tuple[str, ...] = ()
    considered_edge_ids: tuple[str, ...] = ()
    pending_thesis_save: dict[str, Any] | None = None
    summary: str = ""
    summary_pending: bool = False
    working_set: WorkingSet = WorkingSet()

    def history(self) -> list[dict[str, str]]:
        return [{"role": role, "content": content} for role, content in self.messages]

    def last_assistant_turn(self) -> str | None:
        for role, content in reversed(self.messages):
            if role == "assistant" and content.strip():
                return content
        return None


    def after_turn(
        self,
        turns: list[tuple[str, str]],
        *,
        version: int,
        considered_node_names: list[str] | None = None,
        considered_edge_ids: list[str] | None = None,
        working_set: WorkingSet | None = None,
    ) -> SessionState:
        """The copy for the next turn, once ``turns`` saved as ``version``
        with nothing folded out of the window."""
        messages = (*self.messages, *((str(r), str(c)) for r, c in turns))
        return SessionState(
            user_id=self.user_id,
            session_id=self.session_id,
            graph_id=self.graph_id,
            zep_user_id=self.zep_user_id,
            graph_thread_id=self.graph_thread_id,
            version=version,
            messages=messages[-MAX_MESSAGES:],
            considered_node_names=tuple(
                considered_node_names
                if considered_node_names is not None
                else self.considered_node_names
            ),
            considered_edge_ids=tuple(
                considered_edge_ids if considered_edge_ids is not None else self.considered_edge_ids
            ),
            pending_thesis_save=self.pending_thesis_save,
            summary=self.summary,
            summary_pending=self.summary_pending,
            working_set=working_set if working_set is not None else self.working_set,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "session_id": self.session_id,
            "graph_id": self.graph_id,
            "zep_user_id": self.zep_user_id,
            "graph_thread_id": self.graph_thread_id,
            "version": self.version,
            "messages": [[role, content] for role, content in self.messages],
            "considered_node_names": list(self.considered_node_names),
            "considered_edge_ids": list(self.considered_edge_ids),
            "pending_thesis_save": self.pending_thesis_save,
            "summary": self.summary,
            "summary_pending": self.summary_pending,
            "working_set": self.working_set.to_dict(),
        }

    @classmethod
    def from_stored(
        cls,
        row: Any,
        messages: list[dict[str, Any]],
        *,
        graph_id: str,
        zep_user_id: str,
        graph_thread_id: str,
    ) -> SessionState:
        """The copy for a session row and its visible turns, as just read."""
        turns = tuple(
            (str(m.get("role")), str(m.get("content") or ""))
            for m in messages
            if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
        )
        archived = int(getattr(row, "archived_count", 0) or 0)
        covered = int(getattr(row, "summary_covers", 0) or 0)
        return cls(
            user_id=row.user_id,
            session_id=row.session_id,
            graph_id=graph_id,
            zep_user_id=zep_user_id,
            graph_thread_id=graph_thread_id,
            version=int(getattr(row, "version", 0) or 0),
            messages=turns[-MAX_MESSAGES:],
            considered_node_names=tuple(getattr(row, "considered_node_names", None) or ()),
            considered_edge_ids=tuple(getattr(row, "considered_edge_ids", None) or ()),
            pending_thesis_save=getattr(row, "pending_thesis_save", None),
            summary=str(getattr(row, "summary", "") or ""),
            summary_pending=archived > covered,
            working_set=WorkingSet.from_dict(getattr(row, "working_set", None)),
        )

    @classmethod
    def from_dict(cls, raw: Any) -> SessionState:
        """Rebuild a copy. Raises ``ValueError`` on any shape it did not issue."""
        if not isinstance(raw, dict):
            raise ValueError("state must be an object")
        messages = raw.get("messages")
        if not isinstance(messages, list) or len(messages) > MAX_MESSAGES:
            raise ValueError("messages must be a list of at most the window")
        turns: list[tuple[str, str]] = []
        for item in messages:
            if (
                not isinstance(item, list)
                or len(item) != 2
                or item[0] not in ("user", "assistant")
                or not isinstance(item[1], str)
            ):
                raise ValueError("each message must be [role, content]")
            turns.append((item[0], item[1]))
        pending = raw.get("pending_thesis_save")
        if pending is not None and not isinstance(pending, dict):
            raise ValueError("pending_thesis_save must be an object")
        version = raw.get("version")
        if not isinstance(version, int) or isinstance(version, bool):
            raise ValueError("version must be an integer")
        summary = raw.get("summary")
        summary_pending = raw.get("summary_pending")
        working_set = raw.get("working_set")
        if not isinstance(summary, str) or not isinstance(summary_pending, bool):
            raise ValueError("summary must be a string and summary_pending a boolean")
        if not isinstance(working_set, dict):
            raise ValueError("working_set must be an object")
        return cls(
            user_id=_text(raw, "user_id"),
            session_id=_text(raw, "session_id"),
            graph_id=_text(raw, "graph_id"),
            zep_user_id=_text(raw, "zep_user_id"),
            graph_thread_id=_text(raw, "graph_thread_id"),
            version=version,
            messages=tuple(turns),
            considered_node_names=_strings(raw, "considered_node_names"),
            considered_edge_ids=_strings(raw, "considered_edge_ids"),
            pending_thesis_save=pending,
            summary=summary,
            summary_pending=summary_pending,
            working_set=WorkingSet.from_dict(working_set),
        )


def _text(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _strings(raw: dict[str, Any], key: str) -> tuple[str, ...]:
    value = raw.get(key) or []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{key} must be a list of strings")
    return tuple(value)


#: Signs when no key is configured. Never leaves the process.
_PROCESS_KEY = secrets.token_bytes(32)


def signing_keys() -> tuple[bytes, ...]:
    """The current key, then the previous one. The current key is this
    process's own when none is configured, so the feature is always on."""
    current = (os.environ.get(KEY_ENV) or "").strip()
    previous = (os.environ.get(PREVIOUS_KEY_ENV) or "").strip()
    keys = [current.encode("utf-8") if current else _PROCESS_KEY]
    if previous:
        keys.append(previous.encode("utf-8"))
    return tuple(keys)


def _key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:12]


def _canonical(body: dict[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def sign(state: SessionState, *, key: bytes, issued_at: datetime) -> dict[str, Any]:
    """The copy the page holds and sends back with its next message."""
    body = {
        "format": FORMAT,
        "issued_at": issued_at.isoformat(),
        "kid": _key_id(key),
        "state": state.to_dict(),
    }
    return {**body, "sig": hmac.new(key, _canonical(body), hashlib.sha256).hexdigest()}


def verify(
    blob: Any,
    *,
    keys: tuple[bytes, ...],
    now: datetime,
    user_id: str,
    session_id: str,
    graph_id: str,
) -> SessionState | None:
    """The state inside ``blob`` if this process issued it, recently, for this
    user, session and graph; otherwise ``None`` and the turn reads instead."""
    if not keys or not isinstance(blob, dict):
        return None
    try:
        if len(json.dumps(blob, default=str)) > MAX_BLOB_CHARS:
            return None
    except (TypeError, ValueError):
        return None
    signature = blob.get("sig")
    body = {key: blob.get(key) for key in _BODY_KEYS}
    key = next((k for k in keys if _key_id(k) == body["kid"]), None)
    if key is None or not isinstance(signature, str):
        return None
    expected = hmac.new(key, _canonical(body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    if body["format"] != FORMAT:
        return None
    try:
        issued_at = datetime.fromisoformat(str(body["issued_at"]))
    except ValueError:
        return None
    if issued_at.tzinfo is None or not (now - MAX_AGE <= issued_at <= now + _FUTURE_SKEW):
        return None
    try:
        state = SessionState.from_dict(body["state"])
    except ValueError:
        return None
    if (state.user_id, state.session_id, state.graph_id) != (user_id, session_id, graph_id):
        return None
    return state
