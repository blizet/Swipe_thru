"""Control-plane persistence for Blaxel runtime bindings and trigger routes.

Supabase is the source of truth. Local JSON is a development fallback for
bindings only; production ingestion and route mutations require Supabase.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any

import httpx

from core.model_catalog import normalize_provider_group


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _supabase_config() -> tuple[str, str] | None:
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not url or not key:
        return None
    return url, key


def supabase_required() -> bool:
    """Production ingestion / routing must fail closed without Supabase."""
    env = (os.getenv("CONDUENCE_ENV") or os.getenv("ENV") or "").strip().lower()
    if env in {"production", "prod", "staging"}:
        return True
    return bool(os.getenv("REQUIRE_SUPABASE_ROUTES", "").strip() in {"1", "true", "yes"})


@dataclass
class TriggerSandboxRoute:
    user_id: str
    agent_id: str
    trigger_id: str
    provider_strategy_id: int
    enabled: bool = True
    route_version: int = 1
    # Hot-cache field (refreshed via ingestion upsert; not a DB column).
    tool_catalog: list[str] | None = None
    # Hot-cache: AgentConfig.updated_at, the epoch the config snapshot carries.
    # Travels on the envelope so a sandbox can tell a fresh cached config from
    # a stale one without asking the control plane.
    config_version: int = 0
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_cache_entry(self) -> dict[str, Any]:
        entry = {
            "provider_strategy_id": self.provider_strategy_id,
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "trigger_id": self.trigger_id,
            "route_version": self.route_version,
            "enabled": self.enabled,
            "config_version": int(self.config_version or 0),
        }
        if self.tool_catalog is not None:
            entry["tool_catalog"] = list(self.tool_catalog)
        return entry

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TriggerSandboxRoute":
        tools_raw = raw.get("tool_catalog")
        tool_catalog: list[str] | None
        if isinstance(tools_raw, list):
            tool_catalog = [str(t) for t in tools_raw if str(t).strip()]
        else:
            tool_catalog = None
        return cls(
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            trigger_id=str(raw.get("trigger_id") or ""),
            provider_strategy_id=int(raw.get("provider_strategy_id") or 0),
            enabled=bool(raw.get("enabled", True)),
            route_version=int(raw.get("route_version") or 1),
            tool_catalog=tool_catalog,
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )


@dataclass
class AgentModelBinding:
    user_id: str
    agent_id: str
    llm_provider: str
    model: str
    created_at: str = ""
    updated_at: str = ""

    def to_api_dict(self) -> dict[str, Any]:
        return {
            "llm_provider": self.llm_provider,
            "model": self.model,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AgentModelBinding":
        return cls(
            user_id=str(raw.get("user_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            llm_provider=str(raw.get("llm_provider") or ""),
            model=str(raw.get("model") or ""),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )


class RouteStoreError(RuntimeError):
    pass


def _model_from_registry(row: dict[str, Any]) -> AgentModelBinding:
    """Map agent_registry LLM columns → AgentModelBinding DTO."""
    return AgentModelBinding(
        user_id=str(row.get("user_id") or ""),
        agent_id=str(row.get("agent_id") or ""),
        llm_provider=str(row.get("llm_provider") or ""),
        model=str(row.get("model") or ""),
        created_at=str(row.get("created_at") or ""),
        updated_at=str(row.get("updated_at") or ""),
    )


class _TimedClient:
    """Forwards to a shared ``httpx.Client``, applying one call site's timeout.

    Every method here used to open its own client, so each call paid a fresh
    TCP+TLS handshake — including the per-wake agent status read — which sits
    on the wake path. The timeouts differ per method by design
    (15s/20s/30s), and
    httpx takes a timeout per request, so this thin forwarder preserves each
    call site's budget while they all share one pool.

    Connection-reset-class failures get exactly one immediate retry. Supabase's
    pooler silently kills idle keep-alive sockets in the shared pool, so the
    next call can reuse a dead socket and eat an RST (``[Errno 104]`` /
    "Server disconnected") — these fail fast and the request never reached the
    server, and every write through this class is an upsert, an owner-checked
    RPC, or a column-set PATCH (idempotent), so one retry on a fresh socket is
    safe. Timeouts are deliberately NOT retried: each call site's budget is a
    contract, and doubling it would stall a call on the wake path.
    """

    __slots__ = ("_client", "_timeout")

    _RESET_RETRY_ERRORS = (
        httpx.ConnectError,
        httpx.ReadError,
        httpx.WriteError,
        httpx.RemoteProtocolError,
    )

    def __init__(self, client: httpx.Client, timeout: float) -> None:
        self._client = client
        self._timeout = timeout

    def _request(self, method: str, *args: Any, **kwargs: Any) -> httpx.Response:
        kwargs.setdefault("timeout", self._timeout)
        call = getattr(self._client, method)
        try:
            return call(*args, **kwargs)
        except self._RESET_RETRY_ERRORS:
            return call(*args, **kwargs)

    def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return self._request("get", *args, **kwargs)

    def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return self._request("post", *args, **kwargs)

    def patch(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return self._request("patch", *args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return self._request("delete", *args, **kwargs)


class SupabaseRouteStore:
    def __init__(self, base_url: str, service_key: str):
        self._base = base_url.rstrip("/")
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        }
        # One keep-alive pool for the process. httpx.Client is documented as
        # thread-safe for concurrent requests, which is what this store needs:
        # it is called from asyncio.to_thread workers on both the control plane
        # and the ingestion agent.
        self._client = httpx.Client(
            limits=httpx.Limits(
                max_connections=_env_int("SUPABASE_MAX_CONNECTIONS", 50),
                max_keepalive_connections=_env_int(
                    "SUPABASE_MAX_KEEPALIVE_CONNECTIONS", 20
                ),
                # httpx defaults to 5s, which would drop the connection between
                # sparse wake events and re-handshake on the next one.
                keepalive_expiry=_env_float("SUPABASE_KEEPALIVE_EXPIRY_S", 300.0),
            ),
        )

    @contextmanager
    def _http(self, timeout: float) -> "Iterator[_TimedClient]":
        """Yield the shared pool under one call site's timeout.

        Deliberately does not close anything on exit — the pool outlives the
        call. The ``with`` shape is kept so every call site reads unchanged.
        """
        yield _TimedClient(self._client, timeout)

    def close(self) -> None:
        """Release the pool. Only for process shutdown or test teardown."""
        try:
            self._client.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("closing Supabase route store client failed: %s", exc)

    def _url(self, path: str) -> str:
        return f"{self._base}/rest/v1/{path.lstrip('/')}"

    def _rpc(self, name: str, body: dict[str, Any]) -> Any:
        with self._http(20.0) as client:
            res = client.post(
                f"{self._base}/rest/v1/rpc/{name}",
                headers=self._headers,
                json=body,
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"rpc {name} failed: {res.status_code} {res.text[:300]}")
        if not res.content:
            return None
        return res.json()

    def get_agent_status(self, user_id: str, agent_id: str) -> str | None:
        """Read ``status`` straight from Supabase; never trust a process cache."""
        uid = str(user_id or "").strip()
        aid = str(agent_id or "").strip()
        if not uid or not aid:
            return None
        with self._http(15.0) as client:
            res = client.get(
                self._url("agent_registry"),
                headers=self._headers,
                params={
                    "user_id": f"eq.{uid}",
                    "agent_id": f"eq.{aid}",
                    "select": "status",
                    "limit": "1",
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"get agent status failed: {res.status_code} {res.text[:300]}"
            )
        rows = res.json() if res.content else []
        if not isinstance(rows, list) or not rows:
            return None
        return str(rows[0].get("status") or "Active")

    def list_enabled_routes(self) -> list[TriggerSandboxRoute]:
        with self._http(30.0) as client:
            res = client.get(
                self._url("trigger_sandbox_routes"),
                headers=self._headers,
                params={"enabled": "eq.true", "select": "*", "order": "provider_strategy_id.asc"},
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"list routes failed: {res.status_code} {res.text[:300]}")
        return [TriggerSandboxRoute.from_dict(r) for r in res.json() or []]

    def list_tool_catalog_by_agent_ids(
        self, agent_ids: list[str] | set[str]
    ) -> dict[str, list[str]]:
        """Batch-read create-time tool catalogs from agent_registry.

        Used on route-cache reload/reconcile only — never on the wake path.
        """
        ids = sorted({str(a).strip() for a in agent_ids if str(a).strip()})
        if not ids:
            return {}
        out: dict[str, list[str]] = {}
        # PostgREST ``in`` filters stay manageable in chunks.
        chunk_size = 100
        with self._http(30.0) as client:
            for i in range(0, len(ids), chunk_size):
                chunk = ids[i : i + chunk_size]
                quoted = ",".join(f'"{aid}"' for aid in chunk)
                res = client.get(
                    self._url("agent_registry"),
                    headers=self._headers,
                    params={
                        "agent_id": f"in.({quoted})",
                        "select": "agent_id,tool_catalog",
                    },
                )
                if res.status_code >= 400:
                    raise RouteStoreError(
                        f"list tool_catalog failed: {res.status_code} {res.text[:300]}"
                    )
                for row in res.json() or []:
                    if not isinstance(row, dict):
                        continue
                    agent_id = str(row.get("agent_id") or "").strip()
                    if not agent_id:
                        continue
                    tools_raw = row.get("tool_catalog")
                    if isinstance(tools_raw, list):
                        tools = [str(t).strip() for t in tools_raw if str(t).strip()]
                    else:
                        tools = []
                    out[agent_id] = tools
        return out

    def list_config_versions_by_agent_ids(
        self, agent_ids: list[str] | set[str]
    ) -> dict[str, int]:
        """Batch-read agent_id -> config snapshot version.

        Deliberately ``config->>updated_at`` and NOT the ``updated_at`` column:
        the version a worker compares against is the one
        ``lifecycle.config_snapshot`` stamps, which is
        ``AgentConfig.updated_at`` -- epoch MILLISECONDS out of the jsonb. The
        column is a timestamptz touched by writes that do not change the
        config at all, so hydrating from it would both mismatch the units and
        invalidate a cache that was still correct.

        The version is what lets a pool sandbox trust -- or refuse -- a cached
        copy of an agent's config. Reload path only, never the wake path.
        """
        ids = sorted({str(a).strip() for a in agent_ids if str(a).strip()})
        if not ids:
            return {}
        out: dict[str, int] = {}
        chunk_size = 100
        with self._http(30.0) as client:
            for i in range(0, len(ids), chunk_size):
                chunk = ids[i : i + chunk_size]
                quoted = ",".join(f'"{aid}"' for aid in chunk)
                res = client.get(
                    self._url("agent_registry"),
                    headers=self._headers,
                    params={
                        "agent_id": f"in.({quoted})",
                        # Disambiguate: registry ↔ configs has two FKs; an
                        # unqualified embed returns PGRST201 (HTTP 300).
                        "select": (
                            "agent_id,"
                            "agent_configs:agent_configs!agent_configs_agent_id_fkey"
                            "(config->>updated_at)"
                        ),
                    },
                )
                if res.status_code != 200:
                    raise RouteStoreError(
                        f"list config versions failed: {res.status_code} {res.text[:300]}"
                    )
                body = res.json()
                if not isinstance(body, list):
                    raise RouteStoreError(
                        f"list config versions failed: non-list body {str(body)[:300]}"
                    )
                for row in body:
                    if not isinstance(row, dict):
                        continue
                    aid = str(row.get("agent_id") or "").strip()
                    if not aid:
                        continue
                    versions = row.get("agent_configs")
                    # one-to-one embeds arrive as an object; list otherwise
                    if isinstance(versions, dict):
                        raw_version = versions.get("updated_at")
                    elif isinstance(versions, list) and versions:
                        raw_version = (
                            versions[0].get("updated_at")
                            if isinstance(versions[0], dict)
                            else None
                        )
                    else:
                        raw_version = None
                    try:
                        version = int(raw_version or 0)
                    except (TypeError, ValueError):
                        continue
                    if version > 0:
                        out[aid] = version
        return out

    def user_ids_for_agent_routes(self, agent_id: str) -> list[str]:
        """Owners named on this agent's route rows, enabled or not.

        The authority for an orphan teardown: ``agent_registry`` may have no
        row at all (that is often why the agent is unservable), but the route
        rows do exist -- they are what has to be disabled -- and they carry
        ``user_id`` themselves.
        """
        aid = str(agent_id or "").strip()
        if not aid:
            return []
        with self._http(15.0) as client:
            res = client.get(
                self._url("trigger_sandbox_routes"),
                headers=self._headers,
                params={"agent_id": f"eq.{aid}", "select": "user_id"},
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"route owner lookup failed: {res.status_code} {res.text[:300]}"
            )
        seen: list[str] = []
        for row in res.json() or []:
            if not isinstance(row, dict):
                continue
            uid = str(row.get("user_id") or "").strip()
            if uid and uid not in seen:
                seen.append(uid)
        return seen

    def mark_agent_paused(self, user_id: str, agent_id: str) -> bool:
        """PATCH ``agent_registry.status`` to Paused. Nothing else.

        Deliberately NOT ``AgentRegistry.update``. When the config blob is
        null, ``SupabaseAgentStore.load``'s fallback path seeds
        ``{"config": {}}`` and hands back a defaults-only ``AgentConfig``;
        persisting that would write a defaults blob over the null, making the
        corruption permanent AND giving the next dispatcher hydrate a
        non-empty snapshot it would happily serve. A narrow column write
        cannot do that.
        """
        uid = str(user_id or "").strip()
        aid = str(agent_id or "").strip()
        if not aid:
            return False
        params = {"agent_id": f"eq.{aid}"}
        if uid:
            params["user_id"] = f"eq.{uid}"
        with self._http(15.0) as client:
            res = client.patch(
                self._url("agent_registry"),
                headers={**self._headers, "Prefer": "return=representation"},
                params=params,
                json={"status": "Paused", "updated_at": _now_iso()},
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"mark agent paused failed: {res.status_code} {res.text[:300]}"
            )
        rows = res.json() if res.content else []
        return bool(isinstance(rows, list) and rows)

    def list_user_ids_by_agent_ids(
        self, agent_ids: list[str] | set[str]
    ) -> dict[str, str]:
        """Batch-read agent_id -> user_id from agent_registry.

        Used on route-cache reload/reconcile only — never on the wake path.
        """
        ids = sorted({str(a).strip() for a in agent_ids if str(a).strip()})
        if not ids:
            return {}
        out: dict[str, str] = {}
        chunk_size = 100
        with self._http(30.0) as client:
            for i in range(0, len(ids), chunk_size):
                chunk = ids[i : i + chunk_size]
                quoted = ",".join(f'"{aid}"' for aid in chunk)
                res = client.get(
                    self._url("agent_registry"),
                    headers=self._headers,
                    params={
                        "agent_id": f"in.({quoted})",
                        "select": "agent_id,user_id",
                    },
                )
                if res.status_code >= 400:
                    raise RouteStoreError(
                        f"list user_ids failed: {res.status_code} {res.text[:300]}"
                    )
                for row in res.json() or []:
                    if not isinstance(row, dict):
                        continue
                    agent_id = str(row.get("agent_id") or "").strip()
                    user_id = str(row.get("user_id") or "").strip()
                    if agent_id and user_id:
                        out[agent_id] = user_id
        return out

    def list_routes_by_provider_id(
        self, provider_strategy_id: int
    ) -> list[TriggerSandboxRoute]:
        with self._http(15.0) as client:
            res = client.get(
                self._url("trigger_sandbox_routes"),
                headers=self._headers,
                params={
                    "provider_strategy_id": f"eq.{int(provider_strategy_id)}",
                    "enabled": "eq.true",
                    "select": "*",
                    "order": "agent_id.asc",
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"list routes by provider failed: {res.status_code}")
        return [TriggerSandboxRoute.from_dict(r) for r in res.json() or []]

    def upsert_route(
        self,
        *,
        user_id: str,
        agent_id: str,
        trigger_id: str,
        provider_strategy_id: int,
        enabled: bool = True,
    ) -> TriggerSandboxRoute:
        row = self._rpc(
            "upsert_trigger_sandbox_route",
            {
                "p_user_id": user_id,
                "p_agent_id": agent_id,
                "p_trigger_id": trigger_id,
                "p_provider_strategy_id": int(provider_strategy_id),
                "p_enabled": enabled,
            },
        )
        if isinstance(row, list) and row:
            return TriggerSandboxRoute.from_dict(row[0])
        if isinstance(row, dict):
            return TriggerSandboxRoute.from_dict(row)
        raise RouteStoreError("upsert_trigger_sandbox_route returned empty result")

    def disable_agent_routes(self, user_id: str, agent_id: str) -> int:
        result = self._rpc(
            "disable_agent_trigger_routes",
            {"p_user_id": user_id, "p_agent_id": agent_id},
        )
        return int(result or 0)

    def reconcile_agent_trigger_routes(
        self,
        *,
        user_id: str,
        agent_id: str,
        routes: list[dict[str, Any]],
    ) -> int:
        """Atomically make this agent's durable route set exactly ``routes``."""
        result = self._rpc(
            "reconcile_agent_trigger_routes",
            {
                "p_user_id": user_id,
                "p_agent_id": agent_id,
                "p_routes": routes,
            },
        )
        return int(result or 0)

    def list_agent_routes(
        self, user_id: str, agent_id: str
    ) -> list[TriggerSandboxRoute]:
        """Return enabled and disabled durable routes for one agent."""
        with self._http(15.0) as client:
            res = client.get(
                self._url("trigger_sandbox_routes"),
                headers=self._headers,
                params={
                    "user_id": f"eq.{user_id}",
                    "agent_id": f"eq.{agent_id}",
                    "select": "*",
                    "order": "provider_strategy_id.asc",
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"list agent routes failed: {res.status_code}")
        return [
            TriggerSandboxRoute.from_dict(row)
            for row in (res.json() or [])
            if isinstance(row, dict)
        ]

    def delete_routes_for_agent(self, user_id: str, agent_id: str) -> int:
        with self._http(20.0) as client:
            res = client.delete(
                self._url("trigger_sandbox_routes"),
                headers={**self._headers, "Prefer": "return=representation"},
                params={"user_id": f"eq.{user_id}", "agent_id": f"eq.{agent_id}"},
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"delete routes failed: {res.status_code}")
        rows = res.json() if res.content else []
        return len(rows) if isinstance(rows, list) else 0

    def delete_routes_for_provider(
        self, user_id: str, provider_strategy_id: int
    ) -> int:
        """Delete every sandbox route for one user-owned provider trigger."""
        with self._http(20.0) as client:
            res = client.delete(
                self._url("trigger_sandbox_routes"),
                headers={**self._headers, "Prefer": "return=representation"},
                params={
                    "user_id": f"eq.{user_id}",
                    "provider_strategy_id": f"eq.{int(provider_strategy_id)}",
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"delete provider routes failed: {res.status_code}"
            )
        rows = res.json() if res.content else []
        return len(rows) if isinstance(rows, list) else 0

    def upsert_model_binding(self, binding: AgentModelBinding) -> AgentModelBinding:
        """Patch LLM columns on agent_registry (keyed by agent_id)."""
        # The column stores a canonical PROVIDER_GROUPS value. 'anthropic' and
        # the other catalog aliases normalize to 'openai'; anything unknown is
        # written as NULL rather than failing the CHECK and stranding the row.
        provider = normalize_provider_group(binding.llm_provider) or None
        payload = {
            "llm_provider": provider,
            "model": binding.model or "",
            "updated_at": _now_iso(),
        }
        with self._http(20.0) as client:
            res = client.patch(
                self._url("agent_registry"),
                headers={**self._headers, "Prefer": "return=representation"},
                params={
                    "agent_id": f"eq.{binding.agent_id}",
                    "user_id": f"eq.{binding.user_id}",
                },
                json=payload,
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"upsert model binding failed: {res.status_code} {res.text[:300]}"
            )
        rows = res.json() if res.content else []
        if isinstance(rows, list) and rows:
            return _model_from_registry(rows[0])
        existing = self.get_model_binding(binding.user_id, binding.agent_id)
        if existing is not None:
            return existing
        raise RouteStoreError(
            f"upsert model binding failed: agent_registry row missing for {binding.agent_id}"
        )

    def get_model_binding(self, user_id: str, agent_id: str) -> AgentModelBinding | None:
        with self._http(15.0) as client:
            res = client.get(
                self._url("agent_registry"),
                headers=self._headers,
                params={
                    "user_id": f"eq.{user_id}",
                    "agent_id": f"eq.{agent_id}",
                    "select": (
                        "user_id,agent_id,llm_provider,model,created_at,updated_at"
                    ),
                    "limit": "1",
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"get model binding failed: {res.status_code}")
        rows = res.json()
        if not rows:
            return None
        row = rows[0]
        if not str(row.get("llm_provider") or "").strip() and not str(row.get("model") or "").strip():
            return None
        return _model_from_registry(row)

    def delete_model_binding(self, user_id: str, agent_id: str) -> None:
        """Clear LLM binding columns (does not delete the agent row)."""
        with self._http(15.0) as client:
            res = client.patch(
                self._url("agent_registry"),
                headers=self._headers,
                params={"user_id": f"eq.{user_id}", "agent_id": f"eq.{agent_id}"},
                json={
                    "llm_provider": None,
                    "model": "",
                    "updated_at": _now_iso(),
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"delete model binding failed: {res.status_code}")

    # ---- trigger events (the control plane's own NewsLiquid listener) ----

    def insert_trigger_event(self, row: dict[str, Any]) -> None:
        """Append the billable receipt for one firing via record_billable_trigger_event.

        The display row is the notification outbox, not a separate event table.
        The RPC only records the CP debit. Duplicates are no-ops. A follow-up
        profile read drives the pause floor when the owner's balance is at or
        below zero.
        """
        eid = str(row.get("event_id") or "").strip()
        tid = str(row.get("trigger_id") or "").strip()
        if not eid or not tid:
            return
        from billing.rates import INCOMING_EVENT_MILLICP, RATE_CARD_VERSION

        payload = row["payload"] if isinstance(row.get("payload"), dict) else {}
        triggered_at = str(row.get("triggered_at") or "") or None
        self._rpc(
            "record_billable_trigger_event",
            {
                "p_trigger_id": tid,
                "p_source_event_id": eid,
                "p_event_charge_millicp": int(INCOMING_EVENT_MILLICP),
                "p_event_type": str(row.get("event_type") or ""),
                "p_headline": (str(row.get("headline") or "") or None),
                "p_summary": (str(row.get("summary") or "") or None),
                "p_source_url": (str(row.get("source_url") or "") or None),
                "p_payload": payload,
                "p_triggered_at": triggered_at,
                "p_billing_breakdown": {
                    "event_charge_millicp": int(INCOMING_EVENT_MILLICP),
                },
                "p_rate_card_version": RATE_CARD_VERSION,
            },
        )
        user_id = str(row.get("user_id") or "").strip()
        if user_id:
            try:
                from billing.meter import pause_after_durable_debit

                pause_after_durable_debit(user_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "trigger-event pause follow-up failed trigger=%s: %s", tid, exc
                )

    # ---- position snapshot outbox ---------------------------------------

    def enqueue_position_snapshot(
        self,
        *,
        snapshot_id: str,
        user_id: str,
        agent_id: str,
        position_version: int,
        open_positions: list[dict[str, Any]],
    ) -> None:
        """Durably enqueue a full post-commit agent book for dispatcher delivery."""
        body = {
            "snapshot_id": str(snapshot_id),
            "user_id": str(user_id),
            "agent_id": str(agent_id),
            "position_version": int(position_version),
            "open_positions": [p for p in open_positions if isinstance(p, dict)],
        }
        with self._http(15.0) as client:
            res = client.post(
                self._url("position_snapshot_outbox"),
                headers={**self._headers, "Prefer": "return=minimal"},
                json=body,
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"enqueue position snapshot failed: {res.status_code} {res.text[:300]}"
            )

    def list_pending_position_snapshots(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._http(15.0) as client:
            res = client.get(
                self._url("position_snapshot_outbox"),
                headers=self._headers,
                params={
                    "select": "snapshot_id,user_id,agent_id,position_version,open_positions",
                    "delivered_at": "is.null",
                    "order": "position_version.asc",
                    "limit": str(max(1, int(limit))),
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"list pending position snapshots failed: {res.status_code} {res.text[:300]}"
            )
        rows = res.json() if res.content else []
        return [dict(row) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def mark_position_snapshot_attempt(self, snapshot_id: str) -> None:
        self._update_outbox_row(
            "position_snapshot_outbox",
            snapshot_id,
            {"last_attempt_at": _now_iso()},
        )

    def mark_position_snapshot_delivered(self, snapshot_id: str) -> None:
        self._update_outbox_row(
            "position_snapshot_outbox",
            snapshot_id,
            {"delivered_at": _now_iso(), "last_attempt_at": _now_iso()},
        )

    # ---- live order commit outbox ---------------------------------------

    def get_order_submission(self, key: str) -> dict[str, Any] | None:
        with self._http(15.0) as client:
            res = client.get(self._url("order_submissions"), headers=self._headers,
                             params={"idempotency_key": f"eq.{key}", "select": "*"})
        if res.status_code >= 400:
            raise RouteStoreError(f"read order submission failed: {res.status_code}")
        rows = res.json()
        return dict(rows[0]) if rows else None

    def list_target_submissions(self, position_id: str, *, user_id: str, agent_id: str) -> list[dict[str, Any]]:
        """All target attempts for a position, regardless of price or share count."""
        # Position ids are generated identifiers, not arbitrary PostgREST patterns.
        if any(c in position_id for c in "*%,()\\"):
            raise ValueError("invalid position id for target lookup")
        with self._http(15.0) as client:
            res = client.get(self._url("order_submissions"), headers=self._headers,
                             params={"idempotency_key": f"like.{position_id}:target:*",
                                     "user_id": f"eq.{user_id}", "agent_id": f"eq.{agent_id}",
                                     "select": "*"})
        if res.status_code >= 400:
            raise RouteStoreError(f"read target submissions failed: {res.status_code}")
        # ``_`` is a one-character wildcard in LIKE, so the filter can reach
        # another position's rows. Keep only this position's own.
        prefix = f"{position_id}:target:"
        return [
            dict(row) for row in res.json()
            if str(row.get("idempotency_key") or "").startswith(prefix)
        ]

    def begin_order_submission(
        self, key: str, *, user_id: str, agent_id: str, request: dict[str, Any]
    ) -> bool:
        with self._http(15.0) as client:
            res = client.post(
                self._url("order_submissions"),
                headers={**self._headers, "Prefer": "resolution=ignore-duplicates,return=representation"},
                params={"on_conflict": "idempotency_key"},
                json={"idempotency_key": key, "user_id": user_id, "agent_id": agent_id,
                      "request": request},
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"claim order submission failed: {res.status_code}")
        return bool(res.json())

    def record_order_submission(self, key: str, record: dict[str, Any]) -> None:
        with self._http(15.0) as client:
            res = client.patch(
                self._url("order_submissions"),
                headers={**self._headers, "Prefer": "return=representation"},
                params={"idempotency_key": f"eq.{key}", "status": "eq.submitting"},
                json={"status": "submitted", "record": record, "updated_at": _now_iso()},
            )
        if res.status_code >= 400 or not res.json():
            raise RouteStoreError(f"save order submission failed: {res.status_code}")

    def record_order_cancelled(self, key: str, record: dict[str, Any]) -> None:
        """Update an answered order we have since cancelled on the venue."""
        with self._http(15.0) as client:
            res = client.patch(
                self._url("order_submissions"),
                headers={**self._headers, "Prefer": "return=minimal"},
                params={"idempotency_key": f"eq.{key}", "status": "eq.submitted"},
                json={"record": record, "updated_at": _now_iso()},
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"journal order cancel failed: {res.status_code}")

    def release_order_submission(self, key: str) -> None:
        """Drop the claim of an order that provably never reached the venue.

        Only a row still ``submitting`` is deleted: a ``submitted`` row is a
        recorded answer and is never undone.
        """
        with self._http(15.0) as client:
            res = client.delete(
                self._url("order_submissions"),
                headers={**self._headers, "Prefer": "return=minimal"},
                params={"idempotency_key": f"eq.{key}", "status": "eq.submitting"},
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"release order submission failed: {res.status_code}")

    def enqueue_order_commit(
        self,
        *,
        idempotency_key: str,
        user_id: str,
        agent_id: str,
        order_request: dict[str, Any],
        stake_usd: float | None,
        entry: dict[str, Any],
    ) -> None:
        body = {
            "idempotency_key": str(idempotency_key),
            "user_id": str(user_id),
            "agent_id": str(agent_id),
            "order_request": dict(order_request),
            "stake_usd": stake_usd,
            "entry": dict(entry),
        }
        with self._http(15.0) as client:
            res = client.post(
                self._url("order_commit_outbox"),
                headers={
                    **self._headers,
                    "Prefer": "resolution=ignore-duplicates,return=minimal",
                },
                params={"on_conflict": "idempotency_key"},
                json=body,
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"enqueue order commit failed: {res.status_code} {res.text[:300]}"
            )

    def list_pending_order_commits(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._http(15.0) as client:
            res = client.get(
                self._url("order_commit_outbox"),
                headers=self._headers,
                params={
                    "select": "idempotency_key",
                    "or": f"(status.eq.pending,and(status.eq.processing,lease_expires_at.lt.{_now_iso()}))",
                    "order": "created_at.asc",
                    "limit": str(max(1, int(limit))),
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"list pending order commits failed: {res.status_code} {res.text[:300]}"
            )
        rows = res.json() if res.content else []
        return [dict(row) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def claim_order_commit(self, key: str, *, lease_seconds: int = 120) -> dict[str, Any] | None:
        from uuid import uuid4

        expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + lease_seconds))
        with self._http(15.0) as client:
            res = client.patch(
                self._url("order_commit_outbox"),
                headers={**self._headers, "Prefer": "return=representation"},
                params={"idempotency_key": f"eq.{key}",
                        "or": f"(status.eq.pending,and(status.eq.processing,lease_expires_at.lt.{_now_iso()}))"},
                json={"status": "processing", "lease_token": str(uuid4()), "lease_expires_at": expires},
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"claim order commit failed: {res.status_code}")
        rows = res.json()
        return dict(rows[0]) if rows else None

    def _finish_order_commit(self, key: str, token: str, patch: dict[str, Any]) -> None:
        with self._http(15.0) as client:
            res = client.patch(
                self._url("order_commit_outbox"), headers=self._headers,
                params={"idempotency_key": f"eq.{key}", "lease_token": f"eq.{token}"},
                json={**patch, "lease_token": None, "lease_expires_at": None},
            )
        if res.status_code >= 400:
            raise RouteStoreError(f"finish order commit failed: {res.status_code} {res.text[:300]}")

    def mark_order_commit_attempt(self, idempotency_key: str, *, lease_token: str, error: str = "") -> None:
        self._finish_order_commit(idempotency_key, lease_token,
                                  {"status": "pending", "last_attempt_at": _now_iso(), "last_error": error or None})

    def mark_order_commit_rejected(self, idempotency_key: str, *, lease_token: str, error: str = "") -> None:
        """Terminal: nothing was bought and the refusal cannot be recorded."""
        self._finish_order_commit(idempotency_key, lease_token,
                                  {"status": "rejected", "last_attempt_at": _now_iso(), "last_error": error or None})

    def mark_order_commit_uncertain(self, idempotency_key: str, *, lease_token: str,
                                    attempt_count: int, error: str, set_aside: bool = False) -> None:
        """``set_aside`` stops the retries: the owner was told, or could not be."""
        self._finish_order_commit(idempotency_key, lease_token,
                                  {"status": "reconcile_required" if set_aside else "pending",
                                   "uncertain_attempt_count": attempt_count,
                                   "last_attempt_at": _now_iso(), "last_error": error[:500]})

    def mark_order_commit_complete(self, idempotency_key: str, *, lease_token: str) -> None:
        self._finish_order_commit(idempotency_key, lease_token,
                                  {"status": "committed", "committed_at": _now_iso(), "last_error": None})

    # ---- high-level execution intent outbox -----------------------------

    def enqueue_execution_intent(
        self,
        *,
        intent_id: str,
        user_id: str,
        agent_id: str,
        intent: dict[str, Any],
    ) -> None:
        """Persist a worker decision before the control plane touches a venue."""
        with self._http(15.0) as client:
            res = client.post(
                self._url("execution_intent_outbox"),
                headers={
                    **self._headers,
                    "Prefer": "resolution=ignore-duplicates,return=minimal",
                },
                params={"on_conflict": "intent_id"},
                json={
                    "intent_id": str(intent_id),
                    "user_id": str(user_id),
                    "agent_id": str(agent_id),
                    "intent": dict(intent),
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"enqueue execution intent failed: {res.status_code} {res.text[:300]}"
            )

    def list_pending_execution_intents(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return work that a control-plane replica may atomically claim.

        The lease lives in the database because API replicas may all run the
        retry loop. It prevents two healthy replicas from submitting the same
        intent concurrently and lets a later replica recover a dead one's
        incomplete work.
        """
        now = _now_iso()
        with self._http(15.0) as client:
            expired = client.patch(
                self._url("execution_intent_outbox"),
                headers={**self._headers, "Prefer": "return=minimal"},
                params={
                    "status": "eq.processing",
                    "lease_expires_at": f"lt.{now}",
                },
                json={"status": "pending", "lease_expires_at": None},
            )
            if expired.status_code >= 400:
                raise RouteStoreError(
                    "recover execution intent leases failed: "
                    f"{expired.status_code} {expired.text[:300]}"
                )
            res = client.get(
                self._url("execution_intent_outbox"),
                headers=self._headers,
                params={
                    "select": "intent_id,user_id,agent_id,intent,attempt_count",
                    "status": "eq.pending",
                    "order": "created_at.asc",
                    "limit": str(max(1, int(limit))),
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"list pending execution intents failed: {res.status_code} {res.text[:300]}"
            )
        rows = res.json() if res.content else []
        return [dict(row) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def claim_execution_intent(
        self, intent_id: str, *, lease_seconds: int = 120
    ) -> dict[str, Any] | None:
        """Claim one pending intent, or return ``None`` when another replica won."""
        expires_at = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + max(1, int(lease_seconds)))
        )
        with self._http(15.0) as client:
            res = client.patch(
                self._url("execution_intent_outbox"),
                headers={**self._headers, "Prefer": "return=representation"},
                params={"intent_id": f"eq.{intent_id}", "status": "eq.pending"},
                json={"status": "processing", "lease_expires_at": expires_at},
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"claim execution intent failed: {res.status_code} {res.text[:300]}"
            )
        rows = res.json() if res.content else []
        return dict(rows[0]) if isinstance(rows, list) and rows else None

    def mark_execution_intent_attempt(
        self, intent_id: str, *, attempt_count: int, error: str = ""
    ) -> None:
        self._update_outbox_row(
            "execution_intent_outbox",
            intent_id,
            {
                "status": "pending",
                "attempt_count": max(0, int(attempt_count)),
                "last_attempt_at": _now_iso(),
                "last_error": error or None,
                "lease_expires_at": None,
            },
            key_name="intent_id",
        )

    def mark_execution_intent_uncertain(self, intent_id: str, *, attempt_count: int, error: str) -> None:
        self._update_outbox_row(
            "execution_intent_outbox", intent_id,
            {"status": "reconcile_required", "attempt_count": attempt_count,
             "last_attempt_at": _now_iso(), "last_error": error[:500], "lease_expires_at": None},
            key_name="intent_id",
        )

    def mark_execution_intent_complete(self, intent_id: str, *, error: str = "") -> None:
        """Completed. ``error`` names any operation that was rejected on its
        own while the rest of the intent went through."""
        self._update_outbox_row(
            "execution_intent_outbox",
            intent_id,
            {
                "status": "completed",
                "completed_at": _now_iso(),
                "last_error": str(error)[:500] or None,
                "lease_expires_at": None,
            },
            key_name="intent_id",
        )

    def mark_execution_intent_rejected(self, intent_id: str, *, error: str) -> None:
        self._update_outbox_row(
            "execution_intent_outbox",
            intent_id,
            {
                "status": "rejected",
                "completed_at": _now_iso(),
                "last_error": str(error)[:500],
                "lease_expires_at": None,
            },
            key_name="intent_id",
        )

    def _update_outbox_row(
        self,
        table: str,
        key: str,
        body: dict[str, Any],
        *,
        key_name: str = "snapshot_id",
    ) -> None:
        with self._http(15.0) as client:
            res = client.patch(
                self._url(table),
                headers={**self._headers, "Prefer": "return=minimal"},
                params={key_name: f"eq.{key}"},
                json=body,
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"update {table} failed: {res.status_code} {res.text[:300]}"
            )

    def list_triggered_notifications(
        self,
        trigger_id: str,
        *,
        limit: int,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Newest trigger firings for one trigger, from the notification outbox.

        ``detail.trigger_id`` is the trigger. An agent's events are the rows
        for the trigger ids in that agent's ``enabled_triggers``.
        """
        tid = str(trigger_id or "").strip()
        if not tid:
            return []
        with self._http(15.0) as client:
            res = client.get(
                self._url("notification_outbox"),
                headers=self._headers,
                params={
                    "event_type": "eq.triggered",
                    "detail->>trigger_id": f"eq.{tid}",
                    "select": "notification_id,detail,created_at",
                    "order": "created_at.desc",
                    "limit": str(max(1, min(200, int(limit or 50)))),
                    "offset": str(max(0, int(offset or 0))),
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"list trigger notifications failed: {res.status_code} {res.text[:300]}"
            )
        rows = res.json() if res.content else []
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def count_triggered_notifications(self, trigger_id: str) -> int:
        """Exact firing count for one trigger. Not the length of a page."""
        tid = str(trigger_id or "").strip()
        if not tid:
            return 0
        with self._http(15.0) as client:
            res = client.get(
                self._url("notification_outbox"),
                headers={
                    **self._headers,
                    "Prefer": "count=exact",
                    "Range": "0-0",
                    "Range-Unit": "items",
                },
                params={
                    "event_type": "eq.triggered",
                    "detail->>trigger_id": f"eq.{tid}",
                    "select": "notification_id",
                },
            )
        # An empty match is 416 with Content-Range ``*/0``.
        if res.status_code >= 400 and res.status_code != 416:
            raise RouteStoreError(
                f"count trigger notifications failed: {res.status_code} {res.text[:300]}"
            )
        return total_from_content_range(res.headers.get("content-range"))

    def list_triggered_notification_times(
        self,
        trigger_id: str,
        *,
        since: str,
        limit: int,
        offset: int = 0,
    ) -> list[str]:
        """``created_at`` values for firings at or after ``since``, oldest first."""
        tid = str(trigger_id or "").strip()
        stamp = str(since or "").strip()
        if not tid or not stamp:
            return []
        with self._http(15.0) as client:
            res = client.get(
                self._url("notification_outbox"),
                headers=self._headers,
                params={
                    "event_type": "eq.triggered",
                    "detail->>trigger_id": f"eq.{tid}",
                    "created_at": f"gte.{stamp}",
                    "select": "created_at",
                    "order": "created_at.asc",
                    "limit": str(max(1, min(1000, int(limit or 1)))),
                    "offset": str(max(0, int(offset or 0))),
                },
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"list trigger notification times failed: {res.status_code} {res.text[:300]}"
            )
        rows = res.json() if res.content else []
        if not isinstance(rows, list):
            return []
        times: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            created = str(row.get("created_at") or "").strip()
            if created:
                times.append(created)
        return times

    def patch_notification_detail(self, notification_id: str, detail: dict[str, Any]) -> None:
        """Replace one outbox ``detail`` object. Used to store English event copy."""
        nid = str(notification_id or "").strip()
        if not nid or not isinstance(detail, dict):
            return
        with self._http(15.0) as client:
            res = client.patch(
                self._url("notification_outbox"),
                headers={**self._headers, "Prefer": "return=minimal"},
                params={"notification_id": f"eq.{nid}"},
                json={"detail": detail},
            )
        if res.status_code >= 400:
            raise RouteStoreError(
                f"patch notification detail failed: {res.status_code} {res.text[:300]}"
            )

    # ---- sandbox pool -----------------------------------------------------

_store: SupabaseRouteStore | None = None


def total_from_content_range(header: str | None) -> int:
    """The exact total in a PostgREST ``Content-Range`` value.

    ``0-0/87`` and ``*/0`` both carry the count after the slash. A missing
    total (``*``) is not a count.
    """
    raw = str(header or "").strip()
    slash = raw.rfind("/")
    if slash < 0:
        raise RouteStoreError(f"content-range has no total: {raw[:80]}")
    total = raw[slash + 1 :].strip()
    if not total.isdigit():
        raise RouteStoreError(f"content-range total is not a count: {raw[:80]}")
    return int(total)


def get_route_store(*, require: bool | None = None) -> SupabaseRouteStore | None:
    global _store
    cfg = _supabase_config()
    must = supabase_required() if require is None else require
    if cfg is None:
        if must:
            raise RouteStoreError(
                "Supabase route registry required but SUPABASE_URL / "
                "SUPABASE_SERVICE_ROLE_KEY are not configured"
            )
        return None
    if _store is None:
        _store = SupabaseRouteStore(cfg[0], cfg[1])
    return _store
