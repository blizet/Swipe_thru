"""Read-only PostgREST hydrate of AGENT state for dispatcher boot/reconcile.

This is not a control-plane store. It issues GET requests only, never writes,
and is never called from the wake path. The control plane remains the sole
writer of routes, config and positions.

Agent state only. The fleet is deliberately absent: which standby sandboxes
exist is Blaxel's answer, not a control-plane table's, and it is read through
``sandbox_client.list_pool_nodes``.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx

from contracts.runtime.agent_snapshot import config_snapshot_from_mapping

logger = logging.getLogger(__name__)

_CHUNK = 100


@dataclass
class HydrateRoute:
    user_id: str
    agent_id: str
    trigger_id: str
    provider_strategy_id: int
    enabled: bool = True
    route_version: int = 1
    config_version: int = 0
    created_at: str = ""
    updated_at: str = ""

    def to_cache_entry(self) -> dict[str, Any]:
        return {
            "provider_strategy_id": self.provider_strategy_id,
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "trigger_id": self.trigger_id,
            "route_version": self.route_version,
            "enabled": self.enabled,
            "config_version": int(self.config_version or 0),
        }


@dataclass
class AgentHydrateRecord:
    agent_id: str
    user_id: str
    agent_status: str
    max_slots: int
    tool_catalog: list[str]
    config_snapshot: dict[str, Any] | None
    open_positions: list[dict[str, Any]] | None
    config_version: int = 0
    agent_status_epoch: int = 0
    #: The book GET for this agent's chunk returned. False means "unknown",
    #: never "flat" -- an empty list is a real, different answer.
    book_ok: bool = False
    #: The agent_registry / agent_configs GETs for this agent's chunk returned.
    #: False means "we could not read", which must never be mistaken for
    #: "this agent has no config" -- that distinction is what stops a Supabase
    #: outage from being reported as N agents needing a pause.
    config_read_ok: bool = True


class HydrateStoreError(RuntimeError):
    """A batched hydrate GET failed."""


class HydrateStore:
    """GET-only reader for trigger routes, agent snapshots and open books."""

    def __init__(self, url: str, service_key: str) -> None:
        self._base = url.rstrip("/")
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }

    def _url(self, table: str) -> str:
        return f"{self._base}/rest/v1/{table}"

    def _get(self, table: str, params: dict[str, str], *, timeout: float = 30.0) -> list[dict[str, Any]]:
        resp = httpx.get(
            self._url(table),
            headers=self._headers,
            params=params,
            timeout=timeout,
        )
        if resp.status_code >= 400:
            raise HydrateStoreError(
                f"GET {table} failed: {resp.status_code} {resp.text[:300]}"
            )
        rows = resp.json() if resp.content else []
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def list_enabled_routes(self) -> list[HydrateRoute]:
        rows = self._get(
            "trigger_sandbox_routes",
            {
                "enabled": "eq.true",
                "select": "user_id,agent_id,trigger_id,provider_strategy_id,enabled,route_version,created_at,updated_at",
                "order": "provider_strategy_id.asc",
            },
        )
        out: list[HydrateRoute] = []
        for row in rows:
            agent_id = str(row.get("agent_id") or "").strip()
            provider_id = int(row.get("provider_strategy_id") or 0)
            if not agent_id or not provider_id:
                continue
            out.append(
                HydrateRoute(
                    user_id=str(row.get("user_id") or ""),
                    agent_id=agent_id,
                    trigger_id=str(row.get("trigger_id") or ""),
                    provider_strategy_id=provider_id,
                    enabled=bool(row.get("enabled", True)),
                    route_version=int(row.get("route_version") or 1),
                    created_at=str(row.get("created_at") or ""),
                    updated_at=str(row.get("updated_at") or ""),
                )
            )
        return out

    def load_agent_records(self, agent_ids: list[str] | set[str]) -> dict[str, AgentHydrateRecord]:
        ids = sorted({str(a).strip() for a in agent_ids if str(a).strip()})
        if not ids:
            return {}
        registry, reg_failed = self._batched_rows(
            "agent_registry",
            ids,
            "agent_id,user_id,status,max_slots,tool_catalog,updated_at",
        )
        configs, cfg_failed = self._batched_rows(
            "agent_configs",
            ids,
            "agent_id,config,max_slots,tool_access,status,name,llm_provider,model,user_prompt,trading_mode,graph_ids,scoring_constants",
        )
        unreadable = reg_failed | cfg_failed
        books = self._batched_open_books(ids)
        out: dict[str, AgentHydrateRecord] = {}
        for agent_id in ids:
            reg = registry.get(agent_id) or {}
            cfg_row = configs.get(agent_id) or {}
            snapshot = _snapshot_from_rows(reg, cfg_row)
            book = books.get(agent_id)
            status = str(reg.get("status") or cfg_row.get("status") or "Active")
            tools = _tool_list(reg.get("tool_catalog") or cfg_row.get("tool_access"))
            version = _config_version(cfg_row, snapshot)
            out[agent_id] = AgentHydrateRecord(
                agent_id=agent_id,
                user_id=str(reg.get("user_id") or ""),
                agent_status=_agent_status_token(status),
                max_slots=int(reg.get("max_slots") or cfg_row.get("max_slots") or 0),
                tool_catalog=tools,
                config_snapshot=snapshot,
                open_positions=None if book is None else list(book),
                config_version=version,
                agent_status_epoch=version,
                book_ok=book is not None,
                config_read_ok=agent_id not in unreadable,
            )
        return out

    def _batched_rows(
        self, table: str, ids: list[str], select: str
    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """``(rows_by_agent_id, ids_whose_chunk_failed)``.

        Per chunk, not all-or-nothing, and the failure is *reported* rather
        than raised. A raised read used to be swallowed into ``records = {}``
        upstream, which is safe but silent: every agent then looked like it
        simply had no config row. Those are opposite facts and the caller
        pauses agents on one of them.
        """
        out: dict[str, dict[str, Any]] = {}
        failed: set[str] = set()
        for i in range(0, len(ids), _CHUNK):
            chunk = ids[i : i + _CHUNK]
            quoted = ",".join(f'"{aid}"' for aid in chunk)
            try:
                rows = self._get(
                    table,
                    {"agent_id": f"in.({quoted})", "select": select},
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "hydrate %s chunk failed for %d agent(s): %s", table, len(chunk), exc
                )
                failed.update(chunk)
                continue
            for row in rows:
                agent_id = str(row.get("agent_id") or "").strip()
                if agent_id:
                    out[agent_id] = row
        return out, failed

    def _batched_open_books(self, ids: list[str]) -> dict[str, list[dict[str, Any]] | None]:
        """``agent_id -> open rows``, or None for an agent whose chunk failed.

        Per chunk. This whole loop used to sit inside one ``try`` that
        returned ``{aid: None for aid in ids}`` on any failure -- so one bad
        GET marked the entire fleet's book unknown, and ``load_into`` then
        dropped every agent. Nine hundred agents lost their routes because
        one chunk of a hundred timed out.
        """
        out: dict[str, list[dict[str, Any]] | None] = {aid: [] for aid in ids}
        for i in range(0, len(ids), _CHUNK):
            chunk = ids[i : i + _CHUNK]
            quoted = ",".join(f'"{aid}"' for aid in chunk)
            try:
                rows = self._get(
                    "agent_markets",
                    {
                        "agent_id": f"in.({quoted})",
                        "status": "eq.open",
                        "select": "*",
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "hydrate open-book chunk failed for %d agent(s): %s", len(chunk), exc
                )
                for aid in chunk:
                    out[aid] = None
                continue
            for aid in chunk:
                out[aid] = []
            for row in rows:
                agent_id = str(row.get("agent_id") or "").strip()
                if isinstance(out.get(agent_id), list):
                    out[agent_id].append(row)
        return out


def _tool_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(t).strip() for t in raw if str(t).strip()]


def _agent_status_token(status: str) -> str:
    value = str(status or "active").strip()
    if value.lower() == "active":
        return "active"
    if value.lower() == "testing":
        return "testing"
    return value.lower() or "paused"


def _config_version(cfg_row: dict[str, Any], snapshot: dict[str, Any] | None) -> int:
    if snapshot and snapshot.get("version"):
        return int(snapshot["version"] or 0)
    blob = cfg_row.get("config")
    if isinstance(blob, dict) and blob.get("updated_at"):
        try:
            return int(blob.get("updated_at") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _snapshot_from_rows(
    registry: dict[str, Any], config_row: dict[str, Any]
) -> dict[str, Any] | None:
    blob = config_row.get("config")
    if not isinstance(blob, dict) or not blob:
        return None
    merged = dict(blob)
    if registry.get("user_id") and not merged.get("user_id"):
        merged["user_id"] = registry["user_id"]
    if registry.get("agent_id") and not merged.get("agent_id"):
        merged["agent_id"] = registry["agent_id"]
    if config_row.get("name") and not merged.get("name"):
        merged["name"] = config_row["name"]
    if config_row.get("tool_access") and not merged.get("tool_catalog"):
        merged["tool_catalog"] = config_row["tool_access"]
    if config_row.get("max_slots") and not merged.get("max_slots"):
        merged["max_slots"] = config_row["max_slots"]
    snapshot = config_snapshot_from_mapping(merged)
    if not snapshot.get("agent_id"):
        return None
    return snapshot


def get_hydrate_store(*, require: bool = False) -> HydrateStore | None:
    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if url and key:
        return HydrateStore(url, key)
    if require:
        raise HydrateStoreError("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY are required")
    return None
