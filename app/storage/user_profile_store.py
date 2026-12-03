"""Durable per-user app profile rows in Supabase ``user_profiles``.

Populated on first authenticated request (alongside Zep provisioning). Supabase
Auth owns identity in ``auth.users``; this table holds app state: Zep thread
cache, active brainstorm session, preferences, and last activity.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, TYPE_CHECKING

from core import http_pool

if TYPE_CHECKING:
    from providers.supabase_auth import AuthedUser

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_email(email: str | None) -> str | None:
    """Lowercased, trimmed — the form the unique email index stores."""
    normalized = str(email or "").strip().lower()
    return normalized or None


def _email_for_profile(user: AuthedUser) -> str:
    """The v2 schema requires a non-null, unique email on every profile row.

    Phone-authenticated Supabase users have no email; synthesize a stable,
    impossible-to-collide one from the auth id so the unique index and the
    NOT NULL constraint both hold.
    """
    return _normalize_email(user.email) or f"{user.user_id}@conduence.local"


def _display_name(user: AuthedUser) -> str | None:
    parts = [
        str(getattr(user, "first_name", None) or "").strip(),
        str(getattr(user, "last_name", None) or "").strip(),
    ]
    name = " ".join(p for p in parts if p).strip()
    return name or None


# Must stay in lockstep with frontend/lib/avatars.ts (same djb2, same pool).
AVATAR_COUNT = 10


def _js_int32(value: int) -> int:
    """JavaScript ``| 0``: wrap into signed 32-bit."""
    value &= 0xFFFFFFFF
    if value >= 0x80000000:
        value -= 0x100000000
    return value


def avatar_id_for_user(user_id: str) -> int:
    """Stable 1..10 pick used only when a profile has no avatar yet.

    The stored ``user_profiles.avatar_id`` wins after the first write. This
    function is the assignment, not the lookup.
    """
    key = str(user_id or "").strip() or "anon"
    digest = 5381
    for char in key:
        digest = _js_int32((digest << 5) + digest + ord(char))
    return (abs(digest) % AVATAR_COUNT) + 1


def coerce_avatar_id(value: object) -> int | None:
    """A stored pool index, or None when the row has never been assigned one."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if 1 <= value <= AVATAR_COUNT:
        return value
    return None


class SupabaseUserProfileStore:
    def __init__(self, url: str, service_key: str) -> None:
        self._endpoint = f"{url.rstrip('/')}/rest/v1/user_profiles"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }

    def get(self, user_id: str) -> dict[str, Any] | None:
        resp = http_pool.get(
            self._endpoint,
            headers=self._headers,
            params={"user_id": f"eq.{user_id}", "select": "*", "limit": "1"},
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            return None
        row = rows[0]
        return row if isinstance(row, dict) else None

    def get_by_email(self, email: str) -> dict[str, Any] | None:
        """Row for a normalized (lowercased, trimmed) email, if any."""
        resp = http_pool.get(
            self._endpoint,
            headers=self._headers,
            params={"email": f"eq.{email}", "select": "*", "limit": "1"},
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            return None
        row = rows[0]
        return row if isinstance(row, dict) else None

    def _claim_by_email(
        self, user_id: str, email: str, now: str
    ) -> dict[str, Any] | None:
        """Re-key the profile row an older auth id left behind for this email.

        The Supabase auth UUID is not stable across account deletion and
        re-signup; the email is. One profile per email: the existing row
        follows the currently signed-in identity instead of a second row
        being inserted beside it.
        """
        stale = self.get_by_email(email)
        if stale is None:
            return None
        stale_id = str(stale.get("user_id") or "")
        if stale_id == user_id:
            return stale
        if not stale_id:
            return None
        resp = http_pool.patch(
            self._endpoint,
            headers=self._headers,
            params={"user_id": f"eq.{stale_id}"},
            json={"user_id": user_id, "last_active_at": now, "updated_at": now},
            timeout=10.0,
        )
        if resp.status_code >= 400:
            logger.warning(
                "user_profiles re-key %s -> %s failed: HTTP %s",
                stale_id,
                user_id,
                resp.status_code,
            )
            return None
        logger.info(
            "re-keyed user_profiles row %s -> %s for %s", stale_id, user_id, email
        )
        return {
            **stale,
            "user_id": user_id,
            "last_active_at": now,
            "updated_at": now,
        }

    def ensure(
        self,
        user: AuthedUser,
        *,
        touch_only: bool = False,
        on_create: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        """``on_create`` runs once, after this call inserts the user's row."""
        now = _utc_now_iso()
        email = _email_for_profile(user)
        existing = self.get(user.user_id)

        if existing is None:
            existing = self._claim_by_email(user.user_id, email, now)

        if existing is None:
            payload = {
                "user_id": user.user_id,
                "email": email,
                # v2 name is NOT NULL: an explicit NULL would 23502 the insert
                # and silently take the whole profile row with it.
                "name": _display_name(user) or "",
                "avatar_id": avatar_id_for_user(user.user_id),
                "last_active_at": now,
                "updated_at": now,
            }
            resp = http_pool.post(
                self._endpoint,
                headers=self._headers,
                json=[payload],
                timeout=10.0,
            )
            if resp.status_code == 409:
                # Lost the insert race against the same email — claim that row,
                # then fall through so a missing avatar is filled once.
                claimed = self._claim_by_email(user.user_id, email, now)
                if claimed is not None:
                    existing = claimed
                else:
                    resp.raise_for_status()
            else:
                resp.raise_for_status()
                logger.info("created user_profiles row for %s", user.user_id)
                if on_create is not None:
                    on_create()
                return payload

        patch: dict[str, Any] = {
            "last_active_at": now,
            "updated_at": now,
        }
        # Assigned once. A later login, email change, or auth-id re-key must
        # not draw a new face.
        if coerce_avatar_id(existing.get("avatar_id")) is None:
            patch["avatar_id"] = avatar_id_for_user(user.user_id)
        if not touch_only:
            if email != _normalize_email(existing.get("email")):
                patch["email"] = email
            display_name = _display_name(user)
            if display_name and display_name != existing.get("name"):
                patch["name"] = display_name

        resp = http_pool.patch(
            self._endpoint,
            headers=self._headers,
            params={"user_id": f"eq.{user.user_id}"},
            json=patch,
            timeout=10.0,
        )
        if resp.status_code == 409 and "email" in patch:
            # Another profile owns that email; keep ours rather than duplicate.
            patch.pop("email")
            resp = http_pool.patch(
                self._endpoint,
                headers=self._headers,
                params={"user_id": f"eq.{user.user_id}"},
                json=patch,
                timeout=10.0,
            )
        resp.raise_for_status()
        return {**existing, **patch}

    def set_active_agent_id(self, user_id: str, agent_id: str | None) -> None:
        """Best-effort pointer to last-used orchestrator agent.

        ``last_agent_id`` is a uuid FK in the v2 schema: an empty value must be
        NULL, not the empty string, or the insert is rejected.
        """
        now = _utc_now_iso()
        resp = http_pool.patch(
            self._endpoint,
            headers=self._headers,
            params={"user_id": f"eq.{user_id}"},
            json={
                "last_agent_id": agent_id or None,
                "updated_at": now,
                "last_active_at": now,
            },
            timeout=10.0,
        )
        if resp.status_code >= 400:
            logger.warning(
                "set_active_agent_id failed for %s: HTTP %s", user_id, resp.status_code
            )

    def set_active_graph_id(self, user_id: str, graph_id: str | None) -> None:
        """Pointer to last-selected Session/Brainstorm library graph.

        ``last_shape_graph_id`` is a graph FK: an empty value must be NULL, not
        the empty string. Failures raise so the picker cannot silently desync.
        """
        now = _utc_now_iso()
        resp = http_pool.patch(
            self._endpoint,
            headers=self._headers,
            params={"user_id": f"eq.{user_id}"},
            json={
                "last_shape_graph_id": str(graph_id or "").strip() or None,
                "updated_at": now,
                "last_active_at": now,
            },
            timeout=10.0,
        )
        resp.raise_for_status()

    def get_agent_graph(self, user_id: str, agent_id: str) -> dict[str, Any] | None:
        """Legacy no-op — use ``graphs`` table / AgentConfig.graph_id."""
        del user_id, agent_id
        return None

    def upsert_agent_graph(
        self,
        user_id: str,
        agent_id: str,
        *,
        zep_user_id: str,
        thread_id: str,
        graph_id: str = "",
    ) -> dict[str, Any]:
        """Legacy no-op — graphs live in ``graphs``, not profile jsonb."""
        del user_id
        return {
            "graph_id": str(graph_id or "").strip(),
            "zep_user_id": zep_user_id,
            "thread_id": thread_id,
        }

    def remove_agent_graph(self, user_id: str, agent_id: str) -> None:
        """Legacy no-op — profile no longer stores a graphs jsonb index."""
        del user_id, agent_id


_store: SupabaseUserProfileStore | None = None


def get_profile_store() -> SupabaseUserProfileStore | None:
    global _store
    url = (os.getenv("SUPABASE_URL") or "").strip()
    service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not url or not service_key:
        return None
    if _store is None:
        _store = SupabaseUserProfileStore(url, service_key)
        logger.info("user profiles: Supabase store (%s)", url)
    return _store


def ensure_user_profile(
    user: AuthedUser,
    *,
    touch_only: bool = False,
) -> dict[str, Any] | None:
    """Insert or update the user's ``user_profiles`` row."""
    store = get_profile_store()
    if store is None:
        return None

    def welcome() -> None:
        from notify.welcome import welcome_new_user

        welcome_new_user(user.user_id, _normalize_email(user.email))

    try:
        row = store.ensure(user, touch_only=touch_only, on_create=welcome)
    except Exception as exc:  # noqa: BLE001
        logger.warning("user_profiles ensure failed for %s: %s", user.user_id, exc)
        return None
    try:
        from billing.service import grant_onboarding_cp

        grant_onboarding_cp(user.user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding CP grant failed for %s: %s", user.user_id, exc)
    return row


def resolve_owner_identity(user_id: str) -> tuple[str | None, str | None, str | None]:
    """Best-effort ``(first_name, last_name, email)`` for a bare ``user_id``.

    Used to attribute a Zep-provisioned graph to its real, currently logged-in
    owner when a call site only has the app ``user_id`` on hand (no
    ``AuthedUser`` in scope) — e.g. deep in agent/graph provisioning. Reads the
    durable ``user_profiles`` row populated on every authenticated request.
    """
    store = get_profile_store()
    if store is None:
        return None, None, None
    try:
        row = store.get(user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("resolve_owner_identity failed for %s: %s", user_id, exc)
        return None, None, None
    if not row:
        return None, None, None
    email = str(row.get("email") or "").strip() or None
    display_name = str(row.get("name") or "").strip()
    if not display_name:
        return None, None, email
    parts = display_name.split(None, 1)
    first_name = parts[0] if parts else None
    last_name = parts[1] if len(parts) > 1 else None
    return first_name, last_name, email
