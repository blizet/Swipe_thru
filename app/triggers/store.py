"""Persist user triggers (local-first) and optional agent links.

Triggers are stored under the Conduence user. NewsLiquid remote ids are
optional. Agents select triggers via ``enabled_triggers`` on deploy.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core import http_pool

from core.paths import data_dir

logger = logging.getLogger(__name__)

_DATA_DIR = data_dir("triggers")
_LEGACY_DATA_DIR = data_dir("strategies")


def new_trigger_id() -> str:
    """Plain UUID — ``triggers.trigger_id`` is a uuid PK in the v2 schema."""
    return str(uuid.uuid4())


TRIGGER_LIFECYCLES = ("draft", "active", "paused", "completed", "archived")


def _form_bool(form: dict[str, Any], *keys: str) -> bool | None:
    """The first present form flag, or None when the caller omitted every key."""
    for key in keys:
        if key in form and form[key] is not None:
            return bool(form[key])
    return None


def _telegram_notify_from_raw(raw: dict[str, Any]) -> bool:
    """Column when present, otherwise the flag saved on the trigger form."""
    if "telegram_notify" in raw and raw.get("telegram_notify") is not None:
        return bool(raw["telegram_notify"])
    config = raw.get("raw_config") if isinstance(raw.get("raw_config"), dict) else {}
    form = config.get("form") if isinstance(config.get("form"), dict) else {}
    flag = _form_bool(form, "telegram_notify", "telegramNotify")
    return True if flag is None else flag


class TriggerIndexError(RuntimeError):
    """The on-disk trigger index exists but cannot be parsed."""


@dataclass
class AgentTriggerLink:
    user_id: str
    trigger_id: str
    agent_id: str = ""
    newsliquid_strategy_id: int | None = None
    name: str = ""
    source_type: str = "news"
    enabled: bool = True
    # Telegram delivery only. ``enabled`` stays the strategy's own on/off.
    telegram_notify: bool = True
    lifecycle: str = "active"
    thesis_text: str = ""
    thesis_graph_id: str = ""
    entry_confidence_threshold: float = 0.65
    exit_confidence_threshold: float = 0.40
    entry_conviction_threshold: float = 0.60
    exit_conviction_threshold: float = 0.35
    valid_from: str | None = None
    invalid_from: str | None = None
    expires_at: str | None = None
    enabled_capabilities: list[str] = field(default_factory=list)
    version: int = 1
    raw_config: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        lifecycle = self.lifecycle if self.lifecycle in TRIGGER_LIFECYCLES else (
            "active" if self.enabled else "paused"
        )
        return {
            "user_id": self.user_id,
            "trigger_id": self.trigger_id or new_trigger_id(),
            "agent_id": self.agent_id or "",
            "newsliquid_strategy_id": self.newsliquid_strategy_id,
            "name": self.name,
            "source_type": self.source_type,
            "enabled": bool(self.enabled),
            "telegram_notify": bool(self.telegram_notify),
            "lifecycle": lifecycle,
            "thesis_text": self.thesis_text or "",
            "thesis_graph_id": self.thesis_graph_id or "",
            "entry_confidence_threshold": self.entry_confidence_threshold,
            "exit_confidence_threshold": self.exit_confidence_threshold,
            "entry_conviction_threshold": self.entry_conviction_threshold,
            "exit_conviction_threshold": self.exit_conviction_threshold,
            "valid_from": self.valid_from,
            "invalid_from": self.invalid_from,
            "expires_at": self.expires_at,
            "enabled_capabilities": list(self.enabled_capabilities or []),
            "version": int(self.version or 1),
            "raw_config": dict(self.raw_config or {}),
            "created_at": self.created_at or time.time(),
            "updated_at": self.updated_at or time.time(),
        }

    def to_api_dict(self) -> dict[str, Any]:
        return self.to_dict()

    @property
    def is_active(self) -> bool:
        return self.lifecycle == "active" and bool(self.enabled)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AgentTriggerLink":
        created = raw.get("created_at") or 0
        updated = raw.get("updated_at") or 0

        def _parse_ts(value: Any) -> float:
            if value in (None, "", 0):
                return 0.0
            if isinstance(value, (int, float)):
                try:
                    return float(value)
                except (TypeError, ValueError):
                    return 0.0
            text = str(value).strip()
            if not text:
                return 0.0
            try:
                return float(text)
            except (TypeError, ValueError):
                pass
            # ISO / timestamptz from Supabase
            try:
                from datetime import datetime

                normalized = text.replace("Z", "+00:00")
                return datetime.fromisoformat(normalized).timestamp()
            except (TypeError, ValueError):
                return 0.0

        created_f = _parse_ts(created)
        updated_f = _parse_ts(updated)

        nl_raw = raw.get("newsliquid_strategy_id")
        nl_id: int | None
        try:
            nl_id = int(nl_raw) if nl_raw not in (None, "") else None
        except (TypeError, ValueError):
            nl_id = None

        trigger_id = str(
            raw.get("trigger_id") or raw.get("strategy_id") or ""
        ).strip()
        if not trigger_id:
            # Legacy rows keyed only by NewsLiquid id.
            trigger_id = f"trig-nl-{nl_id}" if nl_id else new_trigger_id()

        lifecycle = str(raw.get("lifecycle") or "").strip().lower()
        enabled = bool(raw.get("enabled", True))
        if lifecycle not in TRIGGER_LIFECYCLES:
            lifecycle = "active" if enabled else "paused"

        caps = raw.get("enabled_capabilities") or []
        if not isinstance(caps, list):
            caps = []

        return cls(
            user_id=str(raw.get("user_id") or ""),
            trigger_id=trigger_id,
            agent_id=str(raw.get("agent_id") or ""),
            newsliquid_strategy_id=nl_id,
            name=str(raw.get("name") or ""),
            source_type=str(raw.get("source_type") or "news"),
            enabled=enabled,
            telegram_notify=_telegram_notify_from_raw(raw),
            lifecycle=lifecycle,
            thesis_text=str(raw.get("thesis_text") or ""),
            thesis_graph_id=str(raw.get("thesis_graph_id") or ""),
            entry_confidence_threshold=float(
                raw.get("entry_confidence_threshold")
                if raw.get("entry_confidence_threshold") is not None
                else 0.65
            ),
            exit_confidence_threshold=float(
                raw.get("exit_confidence_threshold")
                if raw.get("exit_confidence_threshold") is not None
                else 0.40
            ),
            entry_conviction_threshold=float(
                raw.get("entry_conviction_threshold")
                if raw.get("entry_conviction_threshold") is not None
                else 0.60
            ),
            exit_conviction_threshold=float(
                raw.get("exit_conviction_threshold")
                if raw.get("exit_conviction_threshold") is not None
                else 0.35
            ),
            valid_from=raw.get("valid_from"),
            invalid_from=raw.get("invalid_from"),
            expires_at=raw.get("expires_at"),
            enabled_capabilities=[str(c) for c in caps if str(c).strip()],
            version=int(raw.get("version") or 1),
            raw_config=dict(raw.get("raw_config") or {})
            if isinstance(raw.get("raw_config"), dict)
            else {},
            created_at=created_f,
            updated_at=updated_f,
        )


def _row_trigger_id(row: dict[str, Any]) -> str:
    return str(row.get("trigger_id") or row.get("strategy_id") or "").strip()


class JsonFileTriggerStore:
    def __init__(self, root: Path = _DATA_DIR) -> None:
        self._root = root
        self._lock = threading.Lock()
        self._index_path = root / "_index.json"
        self._legacy_index_path = _LEGACY_DATA_DIR / "_index.json"

    def _read_index(self) -> list[dict[str, Any]]:
        path = self._index_path if self._index_path.exists() else self._legacy_index_path
        if not path.exists():
            # Legitimately empty: no index written yet.
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            # A present-but-unreadable index is NOT an empty one, and the
            # difference is destructive: ``upsert`` read-modify-writes this
            # list, so returning [] would persist the truncation and wipe
            # every other trigger link on the next save. Fail loudly and
            # leave the file for a human instead.
            raise TriggerIndexError(
                f"trigger index at {path} is unreadable; refusing to treat it "
                f"as empty because callers rewrite this file: {exc}"
            ) from exc
        return [row for row in (raw if isinstance(raw, list) else []) if isinstance(row, dict)]

    def _write_index(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self._root.mkdir(parents=True, exist_ok=True)
            self._index_path.write_text(
                json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    def upsert(self, link: AgentTriggerLink) -> AgentTriggerLink:
        now = time.time()
        link.created_at = link.created_at or now
        link.updated_at = now
        if not link.trigger_id:
            link.trigger_id = new_trigger_id()
        rows = [
            row
            for row in self._read_index()
            if _row_trigger_id(row) != link.trigger_id
        ]
        rows.append(link.to_dict())
        self._write_index(rows)
        return link

    def list_for_user(self, user_id: str) -> list[AgentTriggerLink]:
        return [
            AgentTriggerLink.from_dict(row)
            for row in self._read_index()
            if str(row.get("user_id") or "") == user_id
        ]

    def get_by_trigger_id(self, trigger_id: str) -> AgentTriggerLink | None:
        sid = str(trigger_id or "").strip()
        if not sid:
            return None
        for row in self._read_index():
            if _row_trigger_id(row) == sid:
                return AgentTriggerLink.from_dict(row)
        return None

    def get_by_newsliquid_id(self, trigger_id: int) -> AgentTriggerLink | None:
        sid = int(trigger_id)
        for row in self._read_index():
            try:
                if int(row.get("newsliquid_strategy_id") or 0) == sid:
                    return AgentTriggerLink.from_dict(row)
            except (TypeError, ValueError):
                continue
        return None

    def delete_by_trigger_id(self, trigger_id: str) -> bool:
        sid = str(trigger_id or "").strip()
        rows = self._read_index()
        kept = [row for row in rows if _row_trigger_id(row) != sid]
        if len(kept) == len(rows):
            return False
        self._write_index(kept)
        return True


class SupabaseTriggerStore:
    def __init__(self, url: str, service_key: str) -> None:
        self._endpoint = f"{url.rstrip('/')}/rest/v1/triggers"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=representation",
        }

    def upsert(self, link: AgentTriggerLink) -> AgentTriggerLink:
        now = time.time()
        link.created_at = link.created_at or now
        link.updated_at = now
        if not link.trigger_id:
            link.trigger_id = new_trigger_id()
        lifecycle = (
            link.lifecycle if link.lifecycle in TRIGGER_LIFECYCLES
            else ("active" if link.enabled else "paused")
        )
        row = {
            "user_id": link.user_id,
            "trigger_id": link.trigger_id,
            "agent_id": link.agent_id or "",
            "newsliquid_strategy_id": link.newsliquid_strategy_id,
            "name": link.name,
            "source_type": link.source_type,
            "enabled": link.enabled,
            "telegram_notify": bool(link.telegram_notify),
            "lifecycle": lifecycle,
            # v2 mirror: the rebuild added a two-state status column beside
            # the legacy lifecycle/enabled pair.
            "status": "active" if lifecycle == "active" and link.enabled else "paused",
            "thesis_text": link.thesis_text or "",
            "thesis_graph_id": link.thesis_graph_id or "",
            "entry_confidence_threshold": link.entry_confidence_threshold,
            "exit_confidence_threshold": link.exit_confidence_threshold,
            "entry_conviction_threshold": link.entry_conviction_threshold,
            "exit_conviction_threshold": link.exit_conviction_threshold,
            "valid_from": link.valid_from,
            "invalid_from": link.invalid_from,
            "expires_at": link.expires_at,
            "enabled_capabilities": list(link.enabled_capabilities or []),
            "version": int(link.version or 1),
            "raw_config": link.raw_config,
        }
        resp = http_pool.post(
            self._endpoint,
            headers=self._headers,
            params={"on_conflict": "trigger_id"},
            json=row,
            timeout=15.0,
        )
        # The form copy in raw_config still carries the flag if this column
        # has not been migrated yet.
        if (
            resp.status_code >= 400
            and "telegram_notify" in resp.text
            and "schema cache" in resp.text
        ):
            row.pop("telegram_notify", None)
            resp = http_pool.post(
                self._endpoint,
                headers=self._headers,
                params={"on_conflict": "trigger_id"},
                json=row,
                timeout=15.0,
            )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and data:
            return AgentTriggerLink.from_dict(data[0])
        return link

    def list_for_user(self, user_id: str) -> list[AgentTriggerLink]:
        resp = http_pool.get(
            self._endpoint,
            headers=self._headers,
            params={"user_id": f"eq.{user_id}", "select": "*", "order": "updated_at.desc"},
            timeout=15.0,
        )
        resp.raise_for_status()
        return [
            AgentTriggerLink.from_dict(row) for row in resp.json() if isinstance(row, dict)
        ]

    def get_by_trigger_id(self, trigger_id: str) -> AgentTriggerLink | None:
        sid = str(trigger_id or "").strip()
        if not sid:
            return None
        resp = http_pool.get(
            self._endpoint,
            headers=self._headers,
            params={"trigger_id": f"eq.{sid}", "select": "*", "limit": "1"},
            timeout=15.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows:
            return AgentTriggerLink.from_dict(rows[0])
        return None

    def get_by_newsliquid_id(self, trigger_id: int) -> AgentTriggerLink | None:
        resp = http_pool.get(
            self._endpoint,
            headers=self._headers,
            params={
                "newsliquid_strategy_id": f"eq.{int(trigger_id)}",
                "select": "*",
                "limit": "1",
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows:
            return AgentTriggerLink.from_dict(rows[0])
        return None

    def delete_by_trigger_id(self, trigger_id: str) -> bool:
        sid = str(trigger_id or "").strip()
        if not sid:
            return False
        resp = http_pool.delete(
            self._endpoint,
            headers=self._headers,
            params={"trigger_id": f"eq.{sid}"},
            timeout=15.0,
        )
        resp.raise_for_status()
        return True


def _default_store() -> JsonFileTriggerStore | SupabaseTriggerStore:
    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not (url and key):
        return JsonFileTriggerStore()
    store = SupabaseTriggerStore(url, key)
    # Prefer Supabase only when local-first columns exist; otherwise JSON.
    try:
        resp = http_pool.get(
            store._endpoint,
            headers=store._headers,
            params={"select": "trigger_id", "limit": "1"},
            timeout=10.0,
        )
        if resp.status_code < 400:
            return store
        logger.warning(
            "triggers missing trigger_id column (HTTP %s); "
            "using local JSON store until consolidated init schema is applied",
            resp.status_code,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("trigger store probe failed (%s); using local JSON", exc)
    return JsonFileTriggerStore()


_store: JsonFileTriggerStore | SupabaseTriggerStore | None = None


def trigger_store() -> JsonFileTriggerStore | SupabaseTriggerStore:
    global _store
    if _store is None:
        _store = _default_store()
    return _store


def save_user_trigger(
    *,
    user_id: str,
    form: dict[str, Any],
    agent_id: str = "",
    newsliquid_data: dict[str, Any] | None = None,
) -> AgentTriggerLink:
    """Persist a trigger under the user (DB-first)."""
    nl = newsliquid_data if isinstance(newsliquid_data, dict) else {}
    name = str(nl.get("name") or form.get("name") or "").strip()
    source_type = str(
        nl.get("sourceType") or form.get("sourceType") or form.get("source_type") or "news"
    ).strip().lower() or "news"
    enabled = form.get("enabled")
    if enabled is None:
        enabled = nl.get("enabled", True)

    nl_id: int | None = None
    if nl.get("id") is not None:
        try:
            nl_id = int(nl["id"])
        except (TypeError, ValueError):
            nl_id = None

    existing_id = str(form.get("trigger_id") or "").strip()
    link = AgentTriggerLink(
        user_id=user_id,
        trigger_id=existing_id or new_trigger_id(),
        agent_id=str(agent_id or form.get("agent_id") or "").strip(),
        newsliquid_strategy_id=nl_id,
        name=name,
        source_type=source_type,
        enabled=bool(enabled),
        telegram_notify=_form_bool(form, "telegram_notify", "telegramNotify") is not False,
        raw_config={"form": form, "newsliquid": nl or None},
    )
    saved = trigger_store().upsert(link)
    if saved.agent_id and saved.newsliquid_strategy_id:
        try:
            from agents.lifecycle import sync_trigger_route

            sync_trigger_route(
                user_id=saved.user_id,
                trigger_id=saved.trigger_id,
                agent_id=saved.agent_id,
                provider_strategy_id=saved.newsliquid_strategy_id,
                enabled=bool(saved.enabled),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("route sync after trigger save failed: %s", exc)
    return saved


def update_user_trigger(
    *,
    user_id: str,
    trigger_id: str,
    form: dict[str, Any],
    newsliquid_data: dict[str, Any] | None = None,
) -> AgentTriggerLink | None:
    """Rewrite name, type, conditions, and enabled on an existing trigger row."""
    link = trigger_store().get_by_trigger_id(trigger_id)
    if link is None or link.user_id != user_id:
        return None
    nl = newsliquid_data if isinstance(newsliquid_data, dict) else {}
    name = str(nl.get("name") or form.get("name") or link.name).strip()
    source_type = str(
        nl.get("sourceType") or form.get("sourceType") or form.get("source_type") or link.source_type
    ).strip().lower() or link.source_type
    enabled = form.get("enabled")
    if enabled is None:
        enabled = nl.get("enabled", link.enabled)
    if nl.get("id") is not None:
        try:
            link.newsliquid_strategy_id = int(nl["id"])
        except (TypeError, ValueError):
            pass
    link.name = name or link.name
    link.source_type = source_type
    link.enabled = bool(enabled)
    telegram_notify = _form_bool(form, "telegram_notify", "telegramNotify")
    if telegram_notify is not None:
        link.telegram_notify = telegram_notify
    link.raw_config = {"form": form, "newsliquid": nl or None}
    saved = trigger_store().upsert(link)
    if saved.agent_id and saved.newsliquid_strategy_id:
        try:
            from agents.lifecycle import sync_trigger_route

            sync_trigger_route(
                user_id=saved.user_id,
                trigger_id=saved.trigger_id,
                agent_id=saved.agent_id,
                provider_strategy_id=saved.newsliquid_strategy_id,
                enabled=bool(saved.enabled),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("route sync after trigger update failed: %s", exc)
    return saved


def list_user_triggers(user_id: str) -> list[AgentTriggerLink]:
    return trigger_store().list_for_user(user_id)


def find_trigger_link(newsliquid_strategy_id: int) -> AgentTriggerLink | None:
    return trigger_store().get_by_newsliquid_id(int(newsliquid_strategy_id))


def find_trigger_by_id(trigger_id: str) -> AgentTriggerLink | None:
    return trigger_store().get_by_trigger_id(trigger_id)


def assign_triggers_to_agent(
    *,
    user_id: str,
    agent_id: str,
    trigger_ids: list[str],
) -> list[AgentTriggerLink]:
    """Attach selected user triggers to an orchestrator agent.

    This is only the UI/compatibility owner pointer. Durable route fan-out is
    reconciled by the agent lifecycle after its config/state bundle is
    accepted; doing it here used to swallow route failures and report PATCH
    success even though the new trigger could not wake the agent.
    """
    wanted = {str(s).strip() for s in trigger_ids if str(s).strip()}
    updated: list[AgentTriggerLink] = []
    store = trigger_store()
    for link in store.list_for_user(user_id):
        next_owner = (
            agent_id
            if link.trigger_id in wanted
            else ("" if link.agent_id == agent_id else link.agent_id)
        )
        if next_owner == link.agent_id:
            continue
        # Multiple agents can select a trigger. This pointer is deliberately
        # non-authoritative and never removes a sibling's durable route.
        link.agent_id = next_owner
        updated.append(store.upsert(link))
    return updated


def delete_user_trigger(trigger_id: str) -> bool:
    link = trigger_store().get_by_trigger_id(trigger_id)
    if link is None:
        return False
    if link.newsliquid_strategy_id:
        try:
            from fleet.route_store import get_route_store
            from fleet.ingestion_client import (
                ingestion_base_url,
                refresh_ingestion,
            )

            # A deleted trigger must not leave durable routes that can repopulate
            # the ingestion service after its next restart/reconcile.
            route_store = get_route_store(require=False)
            if route_store is not None:
                route_store.delete_routes_for_provider(
                    link.user_id, int(link.newsliquid_strategy_id)
                )
            # The live mapping is authoritative until the ingestion service
            # acknowledges removal. Do not remove the local trigger record on
            # a failed refresh: the user can retry the same delete operation.
            if ingestion_base_url() and not refresh_ingestion(
                {
                    "action": "remove_provider",
                    "provider_strategy_id": int(link.newsliquid_strategy_id),
                }
            ):
                raise RuntimeError("trigger-ingestion mapping removal failed")
        except Exception as exc:  # noqa: BLE001
            # Do not remove the trigger record when its durable routing cleanup
            # failed: the delete endpoint can be retried safely after the error.
            raise RuntimeError(f"trigger route cleanup failed: {exc}") from exc
    return trigger_store().delete_by_trigger_id(trigger_id)


_LIFECYCLE_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"active", "archived"},
    "active": {"paused", "completed", "archived"},
    "paused": {"active", "archived", "completed"},
    "completed": {"archived"},
    "archived": set(),
}


def set_trigger_lifecycle(
    trigger_id: str,
    lifecycle: str,
    *,
    invalidate_caches: bool = True,
) -> AgentTriggerLink | None:
    """Transition trigger lifecycle and sync routes/caches immediately.

    When a NewsLiquid strategy id exists, pause/resume flips their Enable
    Strategy switch (``.../enable`` / ``.../disable``) before the local row
    changes, so matching and billing stop without rewriting the strategy form.
    """
    next_life = str(lifecycle or "").strip().lower()
    if next_life not in TRIGGER_LIFECYCLES:
        raise ValueError(f"invalid lifecycle: {lifecycle}")
    store = trigger_store()
    link = store.get_by_trigger_id(trigger_id)
    if link is None:
        return None
    current = link.lifecycle if link.lifecycle in TRIGGER_LIFECYCLES else (
        "active" if link.enabled else "paused"
    )
    if next_life != current and next_life not in _LIFECYCLE_TRANSITIONS.get(current, set()):
        raise ValueError(f"cannot transition trigger from {current} to {next_life}")

    want_enabled = next_life == "active"
    nl_data: dict[str, Any] | None = None
    if link.newsliquid_strategy_id is not None:
        # Import inside the branch so unit tests that never touch NewsLiquid
        # do not need the client module on the path.
        from clients.newsliquid import set_trigger_enabled

        nl_data = set_trigger_enabled(str(link.newsliquid_strategy_id), want_enabled)

    link.lifecycle = next_life
    link.enabled = want_enabled
    link.version = int(link.version or 1) + 1
    if nl_data is not None:
        raw = dict(link.raw_config or {}) if isinstance(link.raw_config, dict) else {}
        form_snap = (
            dict(raw["form"]) if isinstance(raw.get("form"), dict) else {}
        )
        form_snap["enabled"] = want_enabled
        raw["form"] = form_snap
        stored = (
            dict(raw["newsliquid"])
            if isinstance(raw.get("newsliquid"), dict)
            else {}
        )
        stored.update(nl_data)
        stored["enabled"] = want_enabled
        raw["newsliquid"] = stored
        link.raw_config = raw
    saved = store.upsert(link)

    try:
        from agents.lifecycle import sync_trigger_route

        sync_trigger_route(
            user_id=saved.user_id,
            trigger_id=saved.trigger_id,
            agent_id=saved.agent_id if saved.is_active else "",
            provider_strategy_id=saved.newsliquid_strategy_id,
            enabled=bool(saved.is_active),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("route sync after lifecycle change failed: %s", exc)

    if invalidate_caches:
        try:
            from agents.store import invalidate_user_list_cache

            invalidate_user_list_cache(saved.user_id)
        except Exception:  # noqa: BLE001
            pass
        try:
            from fleet.ingestion_client import refresh_ingestion

            if saved.newsliquid_strategy_id:
                if saved.is_active and saved.agent_id:
                    refresh_ingestion(
                        {
                            "action": "upsert",
                            "provider_strategy_id": int(saved.newsliquid_strategy_id),
                            "trigger_id": saved.trigger_id,
                            "agent_id": saved.agent_id,
                            "user_id": saved.user_id,
                            "enabled": True,
                        }
                    )
                else:
                    refresh_ingestion(
                        {
                            "action": "remove_provider",
                            "provider_strategy_id": int(saved.newsliquid_strategy_id),
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("ingestion cache invalidate failed: %s", exc)
    return saved
