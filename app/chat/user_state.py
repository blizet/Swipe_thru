"""Per-user runtime state — the multi-tenant replacement for server globals.

One `UserSession` per authenticated user holds everything that used to live
as module globals in server.py (conversation history, pending market
selection, pending thesis save, last market lookup, queued voice UI payload)
plus the user's Zep thread id. Sessions are created on first touch and
evicted after a long idle window so the process doesn't accumulate state for
users who signed out.

Zep provisioning (`ensure_user_provisioned`) creates the Zep user + web
thread once per process per user and caches the result on the session.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Idle sessions older than this are dropped on the next access sweep.
SESSION_IDLE_TTL_S = float(6 * 3600)
# Users seen within this window count as "active" for background graph refresh.
ACTIVE_WINDOW_S = 15 * 60.0

_lock = threading.Lock()
_sessions: dict[str, "UserSession"] = {}


@dataclass
class UserSession:
    user_id: str
    thread_id: str | None = None
    provisioned: bool = False
    conversation_history: list[dict[str, str]] = field(default_factory=list)
    pending_market_selection: dict[str, Any] | None = None
    pending_thesis_save: dict[str, Any] | None = None
    last_market_lookup: dict[str, Any] | None = None
    pending_voice_market_lookup: dict[str, Any] | None = None
    last_seen: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        self.last_seen = time.monotonic()


def get_session(user_id: str) -> UserSession:
    """Return (creating if needed) the session for one user."""
    now = time.monotonic()
    with _lock:
        session = _sessions.get(user_id)
        if session is None:
            session = UserSession(user_id=user_id)
            _sessions[user_id] = session
        session.last_seen = now
        _evict_idle_locked(now)
        return session


def active_user_ids(within_s: float = ACTIVE_WINDOW_S) -> list[str]:
    """Users with activity inside the window — used by background refreshers."""
    cutoff = time.monotonic() - within_s
    with _lock:
        return [uid for uid, s in _sessions.items() if s.last_seen >= cutoff]


def drop_session(user_id: str) -> None:
    with _lock:
        _sessions.pop(user_id, None)


def _evict_idle_locked(now: float) -> None:
    stale = [
        uid for uid, s in _sessions.items()
        if now - s.last_seen > SESSION_IDLE_TTL_S
    ]
    for uid in stale:
        del _sessions[uid]
    if stale:
        logger.info("evicted %d idle user sessions", len(stale))


def ensure_user_provisioned(zep, user) -> str:
    """Create the Zep user + web thread for `user` once; return the thread id.

    `user` is an `auth.AuthedUser`. Safe to call on every chat turn — after
    the first successful provisioning it only reads the cached thread id.
    Also upserts the user's ``user_profiles`` row in Supabase when configured.
    The profile deliberately does not cache the Zep thread id — it is
    recomputed deterministically per user, so a stored copy can only drift.
    """
    from storage.user_profile_store import ensure_user_profile

    session = get_session(user.user_id)
    if session.provisioned and session.thread_id:
        ensure_user_profile(user, touch_only=True)
        return session.thread_id

    from graph.zep_client import ensure_thread, get_or_create_user, web_thread_id

    # Zep identities are the legacy sb-prefixed projection of the auth uuid;
    # the app/db user id stays the raw uuid (v2 schema keys).
    from providers.supabase_auth import zep_user_id_for_sub

    zep_user = (
        user.user_id
        if str(user.user_id or "").startswith("sb-")
        else zep_user_id_for_sub(user.user_id)
    )
    get_or_create_user(
        zep,
        zep_user,
        first_name=getattr(user, "first_name", None),
        last_name=getattr(user, "last_name", None),
        email=getattr(user, "email", None),
    )
    thread_id = web_thread_id(zep_user)
    ensure_thread(zep, thread_id, zep_user)
    session.thread_id = thread_id
    session.provisioned = True
    ensure_user_profile(user, touch_only=False)
    logger.info("provisioned Zep user %s (thread %s)", user.user_id, thread_id)
    return thread_id
