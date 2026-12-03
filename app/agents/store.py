"""Per-user orchestrator agent registry with isolated Zep agent graphs.

Durable storage
---------------
The registry's source of truth is pluggable:

- ``SupabaseAgentStore`` — used automatically when ``SUPABASE_URL`` and
  ``SUPABASE_SERVICE_ROLE_KEY`` are set. Agent rows live in ``agent_registry``
  (config jsonb without open markets). Watchlists and positions live in
  ``agent_markets`` (status watching|open|closed).

- ``JsonFileAgentStore`` — default fallback; one JSON file per user under
  ``data/agents/``. Fine for local single-instance deployments.

Dedicated agent graph
---------------------
Every agent is provisioned in the dedicated agents Zep project and mirrored
only to its own graph. The original user graph is never written here.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from core import http_pool

from core.model_catalog import normalize_provider_group
from core.paths import data_dir
from agents.config import (
    AgentConfig,
    GraphBinding,
    OpenMarket,
    normalize_agent_name,
    normalize_trading_mode,
)
from contracts.runtime.position import SimulatedPosition

logger = logging.getLogger(__name__)

_DATA_DIR = data_dir("agents")

MAX_AGENTS_PER_USER = 10

#: What the stop watcher reads of a live row: enough to price and claim its stop.
_LIVE_STOP_COLUMNS = (
    "market_id,user_id,agent_id,condition_id,token_id,side,status,trading_mode,"
    "exit_plan,live_order_status,shares,updated_at"
)
#: PostgREST's default row cap; the watcher's fleet-wide reads page at it.
_LIVE_PAGE = 1000
_MARKET_WRITE_CHUNK = 200
_MARKET_DELETE_CHUNK = 100
_AGENT_ID_CHUNK = 100


_list_cache_lock = threading.Lock()
_list_cache: dict[tuple[int, str], tuple[float, list[AgentConfig]]] = {}


def _list_cache_ttl_s() -> float:
    try:
        return max(0.0, float(os.getenv("AGENT_REGISTRY_CACHE_S", "45")))
    except ValueError:
        return 45.0


def _list_cache_key(registry: "AgentRegistry") -> tuple[int, str]:
    return (id(registry._store), registry.user_id)


def _invalidate_list_cache(registry: "AgentRegistry") -> None:
    with _list_cache_lock:
        _list_cache.pop(_list_cache_key(registry), None)


def invalidate_user_list_cache(user_id: str) -> None:
    """Drop every AgentRegistry list-cache entry for ``user_id`` immediately."""
    uid = str(user_id or "").strip()
    if not uid:
        return
    with _list_cache_lock:
        stale = [key for key in _list_cache if key[1] == uid]
        for key in stale:
            _list_cache.pop(key, None)


class AgentStoreError(Exception):
    pass


def _postgrest_in(values: list[str]) -> str:
    """A PostgREST ``in.(...)`` filter value with each id double-quoted."""
    quoted = ",".join(
        '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"' for v in values
    )
    return f"in.({quoted})"


def _market_key(condition_id: str, title: str) -> str:
    cid = (condition_id or "").strip().lower()
    if cid:
        return f"cid:{cid}"
    return f"title:{(title or '').strip().lower()}"


def _watchlist_rank(row: dict[str, Any]) -> int:
    """Which of one market's rows the watchlist sync writes to: open, then any
    other active status, and a closed row only when nothing else exists."""
    status = str(row.get("status") or "").strip().lower()
    if status == "open":
        return 2
    if status == "closed":
        return 0
    return 1


def _stable_market_id(user_id: str, agent_id: str, condition_id: str, title: str) -> str:
    cid = (condition_id or "").strip().lower()
    if cid:
        digest = hashlib.sha1(f"{user_id}|{agent_id}|{cid}".encode()).hexdigest()[:16]
        return f"mkt-{digest}"
    title_norm = (title or "").strip().lower()
    digest = hashlib.sha1(f"{user_id}|{agent_id}|t:{title_norm}".encode()).hexdigest()[:16]
    return f"mkt-{digest}"


def _open_market_row(
    user_id: str, agent_id: str, market: OpenMarket, *, trading_mode: str = "paper"
) -> dict[str, Any]:
    return {
        "market_id": _stable_market_id(
            user_id, agent_id, market.condition_id, market.title
        ),
        "user_id": user_id,
        "agent_id": agent_id,
        "condition_id": market.condition_id,
        "title": market.title,
        "slug": market.slug,
        "market_url": market.market_url,
        "platform": market.platform,
        "trading_mode": normalize_trading_mode(trading_mode),
        "status": "watching",
        "source_goal": market.source_goal,
        "graph_synced": market.graph_synced,
        "added_at": market.added_at,
        "last_price": market.last_price,
        "last_checked_at": market.last_checked_at,
    }


def _open_market_from_row(row: dict[str, Any]) -> OpenMarket:
    return OpenMarket.from_dict(row)


def _sim_position_row(position: SimulatedPosition, *, trading_mode: str = "paper") -> dict[str, Any]:
    """Map SimulatedPosition DTO → agent_markets row."""
    market_id = position.position_id or _stable_market_id(
        position.user_id, position.agent_id, position.condition_id, position.title
    )
    status = str(position.status or "open").strip().lower()
    if status not in {"open", "closed"}:
        status = "open"
    row = {
        "market_id": market_id,
        "user_id": position.user_id,
        "agent_id": position.agent_id,
        "condition_id": position.condition_id,
        "title": position.title,
        "slug": position.slug,
        "market_url": getattr(position, "market_url", None),
        "platform": position.platform or "Polymarket",
        "trading_mode": normalize_trading_mode(trading_mode),
        "status": status,
        "source_goal": position.source_goal,
        "last_price": position.last_mark_price,
        "last_checked_at": position.last_checked_at,
        # Keep added_at aligned with open time so panel sorting/display work
        # even when the row never went through a watching→open watchlist path.
        "added_at": int(position.entry_at or 0),
        "side": position.side or "yes",
        "stake_usd": position.stake_usd,
        "entry_price": position.entry_price,
        "entry_at": position.entry_at,
        "entry_thesis": position.entry_thesis,
        "entry_event_headline": position.entry_event_headline,
        "entry_conditions": list(position.entry_conditions or []),
        "exit_plan": list(position.exit_plan or []),
        "exit_price": position.exit_price,
        "exit_at": position.exit_at,
        "exit_reason": position.exit_reason,
        "exit_criteria_met": list(position.exit_criteria_met or []),
        "lifecycle_events": list(position.lifecycle_events or []),
        "realized_pnl_usd": position.realized_pnl_usd,
        "realized_pnl_pct": position.realized_pnl_pct,
        "trigger_id": position.trigger_id or "",
        "entry_run_id": position.entry_run_id or "",
        "exit_run_id": position.exit_run_id or "",
        "current_conviction": position.current_conviction,
        "current_thesis": position.current_thesis or position.entry_thesis or "",
        "conviction_updated_at": position.conviction_updated_at or "",
        "conviction_run_id": position.conviction_run_id or "",
        "position_version": int(position.position_version or 1),
        "entry_estimated_probability": position.entry_estimated_probability,
        "entry_confidence": position.entry_confidence,
        "tags": list(position.tags or []),
    }
    live_fields = {
        "token_id": str(getattr(position, "token_id", "") or ""),
        "exchange_order_id": str(getattr(position, "exchange_order_id", "") or ""),
        "target_sell_order_id": str(getattr(position, "target_sell_order_id", "") or ""),
        "live_order_status": str(getattr(position, "live_order_status", "") or ""),
        "shares": getattr(position, "shares", None),
        "idempotency_key": str(getattr(position, "idempotency_key", "") or ""),
    }
    for key, value in live_fields.items():
        # An upsert leaves an omitted column as it was, so an empty value is
        # left out and cannot erase what another path stored. The one exception
        # is a take-profit id its caller explicitly cleared (``clear_target_sell``):
        # without that a cancelled sell would stay recorded for good.
        cleared = key == "target_sell_order_id" and getattr(position, "_target_cleared", False)
        if cleared or value not in (None, ""):
            row[key] = value
    return row


def _row_position_id(row: dict[str, Any]) -> str:
    """A stored row's position identity.

    There is no ``position_id`` column — ``_sim_position_row`` writes the DTO's
    id as ``market_id`` — so reading it back has to fall through those keys in
    this order. Shared rather than inlined because the JSON store's dedup filter
    once read only ``position_id``/``id``: it therefore compared ``""`` against
    every real id, matched nothing, and appended a duplicate row on every single
    write instead of replacing one.
    """
    return str(row.get("position_id") or row.get("market_id") or row.get("id") or "")


def _sim_position_from_row(row: dict[str, Any]) -> SimulatedPosition:
    payload = dict(row)
    payload["position_id"] = _row_position_id(row)
    payload["last_mark_price"] = row.get("last_mark_price", row.get("last_price"))
    return SimulatedPosition.from_dict(payload)


def _realized_summary_from_pnls(pnls: Any) -> dict[str, Any]:
    """Roll a stream of closed-position P&Ls into the bankroll summary.

    A position that closed exactly flat is neither a win nor a loss, so the
    counts deliberately do not sum to ``closed_positions``.
    """
    total = 0.0
    closed = 0
    wins = 0
    losses = 0
    for raw in pnls:
        closed += 1
        try:
            pnl = float(raw or 0.0)
        except (TypeError, ValueError):
            continue
        total += pnl
        if pnl > 0:
            wins += 1
        elif pnl < 0:
            losses += 1
    return {
        "realized_pnl_usd": round(total, 4),
        "closed_positions": closed,
        "wins": wins,
        "losses": losses,
    }


class JsonFileAgentStore:
    """One JSON document per user: {"agents": [...], "open_markets": [...]}."""

    def __init__(self, root: Path = _DATA_DIR) -> None:
        self._root = root
        self._lock = threading.Lock()

    def _path(self, user_id: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in user_id)
        return self._root / f"{safe}.json"

    def _read_doc(self, user_id: str) -> dict[str, Any]:
        path = self._path(user_id)
        if not path.exists():
            return {"agents": [], "open_markets": [], "simulated_positions": []}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent registry read failed for %s: %s", user_id, exc)
            return {"agents": [], "open_markets": [], "simulated_positions": []}
        if not isinstance(raw, dict):
            return {"agents": [], "open_markets": [], "simulated_positions": []}
        raw.setdefault("simulated_positions", [])
        return raw

    def _write_doc(self, user_id: str, doc: dict[str, Any]) -> None:
        with self._lock:
            self._root.mkdir(parents=True, exist_ok=True)
            self._path(user_id).write_text(
                json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    def load(self, user_id: str) -> list[AgentConfig]:
        raw = self._read_doc(user_id)
        return [
            AgentConfig.from_dict(item)
            for item in raw.get("agents") or []
            if isinstance(item, dict)
        ]

    def save_all(self, user_id: str, agents: list[AgentConfig]) -> None:
        doc = self._read_doc(user_id)
        doc["agents"] = [a.to_registry_dict() for a in agents]
        self._write_doc(user_id, doc)

    def exists(self, user_id: str, agent_id: str) -> bool:
        return any(a.agent_id == agent_id for a in self.load(user_id))

    def upsert(self, config: AgentConfig) -> None:
        config.refresh_derived_fields()
        agents = [a for a in self.load(config.user_id) if a.agent_id != config.agent_id]
        agents.append(config)
        self.save_all(config.user_id, agents)

    def delete(self, user_id: str, agent_id: str) -> None:
        agents = [a for a in self.load(user_id) if a.agent_id != agent_id]
        self.save_all(user_id, agents)
        self.delete_open_markets_for_agent(user_id, agent_id)

    def load_open_markets(self, user_id: str) -> dict[str, list[OpenMarket]]:
        grouped: dict[str, list[OpenMarket]] = {}
        for row in self._read_doc(user_id).get("open_markets") or []:
            if not isinstance(row, dict):
                continue
            agent_id = str(row.get("agent_id") or "").strip()
            if not agent_id:
                continue
            grouped.setdefault(agent_id, []).append(_open_market_from_row(row))
        for markets in grouped.values():
            markets.sort(key=lambda m: m.added_at)
        return grouped

    def replace_agent_open_markets(
        self, user_id: str, agent_id: str, markets: list[OpenMarket]
    ) -> None:
        doc = self._read_doc(user_id)
        rows = [
            row
            for row in (doc.get("open_markets") or [])
            if isinstance(row, dict) and str(row.get("agent_id") or "") != agent_id
        ]
        for market in markets:
            rows.append({"agent_id": agent_id, **_open_market_row(user_id, agent_id, market)})
        doc["open_markets"] = rows
        self._write_doc(user_id, doc)

    def delete_open_markets_for_agent(self, user_id: str, agent_id: str) -> None:
        doc = self._read_doc(user_id)
        doc["open_markets"] = [
            row
            for row in (doc.get("open_markets") or [])
            if isinstance(row, dict) and str(row.get("agent_id") or "") != agent_id
        ]
        self._write_doc(user_id, doc)

    def find_market_owner(
        self,
        user_id: str,
        *,
        condition_id: str = "",
        title: str = "",
        agent_id: str = "",
    ) -> str | None:
        """Return agent_id if *this* agent already watches the market."""
        key = _market_key(condition_id, title)
        agent_filter = (agent_id or "").strip()
        for row in self._read_doc(user_id).get("open_markets") or []:
            if not isinstance(row, dict):
                continue
            row_agent = str(row.get("agent_id") or "")
            if agent_filter and row_agent != agent_filter:
                continue
            row_key = _market_key(
                str(row.get("condition_id") or ""),
                str(row.get("title") or ""),
            )
            if row_key == key:
                return row_agent or None
        return None

    def release_market(
        self, user_id: str, *, condition_id: str = "", title: str = ""
    ) -> None:
        key = _market_key(condition_id, title)
        doc = self._read_doc(user_id)
        doc["open_markets"] = [
            row
            for row in (doc.get("open_markets") or [])
            if not isinstance(row, dict)
            or _market_key(
                str(row.get("condition_id") or ""),
                str(row.get("title") or ""),
            )
            != key
        ]
        self._write_doc(user_id, doc)


    def load_simulated_positions(
        self, user_id: str, *, agent_id: str = "", status: str = ""
    ) -> list[SimulatedPosition]:
        rows = self._read_doc(user_id).get("simulated_positions") or []
        out: list[SimulatedPosition] = []
        agent_filter = agent_id.strip()
        status_filter = status.strip().lower()
        for row in rows:
            if not isinstance(row, dict):
                continue
            if agent_filter and str(row.get("agent_id") or "") != agent_filter:
                continue
            if status_filter and str(row.get("status") or "").lower() != status_filter:
                continue
            out.append(_sim_position_from_row(row))
        out.sort(key=lambda p: p.entry_at)
        return out

    def load_realized_summary(self, user_id: str, *, agent_id: str) -> dict[str, Any]:
        closed = self.load_simulated_positions(user_id, agent_id=agent_id, status="closed")
        return _realized_summary_from_pnls(p.realized_pnl_usd for p in closed)

    def find_simulated_position(
        self, user_id: str, *, agent_id: str, condition_id: str
    ) -> SimulatedPosition | None:
        cid = (condition_id or "").strip().lower()
        if not cid:
            return None
        rows = [
            row
            for row in (self._read_doc(user_id).get("simulated_positions") or [])
            if isinstance(row, dict)
            and str(row.get("agent_id") or "") == agent_id
            and str(row.get("condition_id") or "").strip().lower() == cid
        ]
        return _sim_position_from_row(rows[-1]) if rows else None

    def upsert_simulated_position(self, position: SimulatedPosition) -> None:
        doc = self._read_doc(position.user_id)
        rows = [
            row
            for row in (doc.get("simulated_positions") or [])
            if not isinstance(row, dict)
            or _row_position_id(row) != position.position_id
        ]
        rows.append(_sim_position_row(position))
        doc["simulated_positions"] = rows
        self._write_doc(position.user_id, doc)

    def list_open_position_owners(
        self, *, trading_modes: tuple[str, ...] = ("paper",)
    ) -> dict[str, set[str]]:
        """``{user_id: {agent_id}}`` for every user's open positions in these modes."""
        owners: dict[str, set[str]] = {}
        if not self._root.exists():
            return owners
        wanted = {m.strip().lower() for m in trading_modes}
        for path in self._root.glob("*.json"):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            rows = doc.get("simulated_positions") if isinstance(doc, dict) else None
            for row in rows or []:
                if not isinstance(row, dict) or str(row.get("status") or "") != "open":
                    continue
                if str(row.get("trading_mode") or "paper").strip().lower() not in wanted:
                    continue
                user_id = str(row.get("user_id") or "")
                agent_id = str(row.get("agent_id") or "")
                if user_id and agent_id:
                    owners.setdefault(user_id, set()).add(agent_id)
        return owners

    def list_live_position_rows(self, *, updated_since: str = "") -> list[dict[str, Any]]:
        """No live rows: this store writes every position as paper (``_sim_position_row``)."""
        return []

    def claim_stop_exit(self, user_id: str, market_id: str, *, stale_before: str) -> bool:
        return False

    def upsert_user_wallet(self, user_id: str, row: dict[str, Any]) -> None:
        """Persist trading-wallet state in the user's local profile document."""
        doc = self._read_doc(user_id)
        existing = doc.get("user_profile")
        if not isinstance(existing, dict):
            # Local development data predates profile-owned wallet state. Read it
            # once so the next update completes the same consolidation as the DB.
            existing = dict(doc.get("user_wallet") or {})
        else:
            existing = dict(existing)
        existing.update({k: v for k, v in row.items() if v is not None})
        existing["user_id"] = user_id
        doc["user_profile"] = existing
        doc.pop("user_wallet", None)
        self._write_doc(user_id, doc)

    def load_user_wallet(self, user_id: str) -> dict[str, Any] | None:
        doc = self._read_doc(user_id)
        row = doc.get("user_profile") or doc.get("user_wallet")
        if not isinstance(row, dict):
            return None
        if not row.get("privy_wallet_id"):
            return None
        return dict(row)

    def record_credential_access(self, user_id: str, agent_id: str, *, reason: str) -> None:
        doc = self._read_doc(user_id)
        rows = list(doc.get("wallet_credential_access") or [])
        rows.append(
            {
                "agent_id": agent_id,
                "user_id": user_id,
                "reason": reason,
                "accessed_at": int(time.time() * 1000),
            }
        )
        doc["wallet_credential_access"] = rows[-500:]
        self._write_doc(user_id, doc)


_WALLET_COLUMNS = (
    "user_id",
    "privy_wallet_id",
    "privy_user_id",
    "owner_quorum_id",
    "signer_address",
    "wallet_address",
    "withdraw_to",
    "trading_approvals_set_at",
)


class SupabaseAgentStore:
    """PostgREST-backed registry and profile-owned trading state."""

    def __init__(self, url: str, service_key: str) -> None:
        base = url.rstrip("/")
        self._agents_endpoint = f"{base}/rest/v1/agent_registry"
        self._configs_endpoint = f"{base}/rest/v1/agent_configs"
        self._markets_endpoint = f"{base}/rest/v1/agent_markets"
        self._credential_access_endpoint = f"{base}/rest/v1/agent_wallet_credential_access"
        self._user_profiles_endpoint = f"{base}/rest/v1/user_profiles"
        self._graphs_endpoint = f"{base}/rest/v1/graphs"
        self._triggers_endpoint = f"{base}/rest/v1/triggers"
        self._headers = {
            "apikey": service_key,
            "Authorization": f"Bearer {service_key}",
            "Content-Type": "application/json",
        }

    def _agent_trading_mode(self, user_id: str, agent_id: str) -> str:
        try:
            resp = http_pool.get(
                self._agents_endpoint,
                headers=self._headers,
                params={
                    "user_id": f"eq.{user_id}",
                    "agent_id": f"eq.{agent_id}",
                    "select": "trading_mode",
                    "limit": "1",
                },
                timeout=10.0,
            )
            if resp.status_code < 400:
                rows = resp.json() or []
                if rows and isinstance(rows[0], dict):
                    return normalize_trading_mode(str(rows[0].get("trading_mode") or "paper"))
        except Exception:  # noqa: BLE001
            pass
        return "paper"

    def load(self, user_id: str) -> list[AgentConfig]:
        # Disambiguate the embed: agent_registry ↔ agent_configs has two FKs
        # (agent_id and agent_config_id). An unqualified embed returns PGRST201
        # with HTTP 300, which is not >= 400, so a bare select silently yielded
        # zero agents and every ownership route (including /events) 404'd.
        resp = http_pool.get(
            self._agents_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "select": (
                    "agent_id,"
                    "agent_configs:agent_configs!agent_configs_agent_id_fkey(config)"
                ),
            },
            timeout=10.0,
        )
        # Pre-join schemas / ambiguous embeds: the config lives on
        # agent_configs keyed by agent_id; batch-read it back per agent
        # instead of dropping agents. Treat any non-list body the same as an
        # error — PostgREST's 300 multi-choice payload is a dict.
        joined_rows: Any = None
        if resp.status_code == 200:
            try:
                joined_rows = resp.json()
            except Exception:  # noqa: BLE001
                joined_rows = None
        if not isinstance(joined_rows, list):
            rows: list[dict[str, Any]] = []
            try:
                reg_resp = http_pool.get(
                    self._agents_endpoint,
                    headers=self._headers,
                    params={
                        "user_id": f"eq.{user_id}",
                        "select": "agent_id",
                        "order": "created_at.desc",
                    },
                    timeout=10.0,
                )
                if reg_resp.status_code < 400:
                    rows = [
                        {"agent_id": str(r.get("agent_id") or ""), "config": {}}
                        for r in (reg_resp.json() or [])
                        if isinstance(r, dict) and str(r.get("agent_id") or "")
                    ]
                    ids = [r["agent_id"] for r in rows]
                    for i in range(0, len(ids), 100):
                        chunk = ",".join(f'"{aid}"' for aid in ids[i : i + 100])
                        cfg_resp = http_pool.get(
                            self._configs_endpoint,
                            headers=self._headers,
                            params={
                                "agent_id": f"in.({chunk})",
                                "select": "agent_id,config",
                            },
                            timeout=10.0,
                        )
                        if cfg_resp.status_code < 400:
                            by_id = {
                                str(r.get("agent_id") or ""): r.get("config")
                                for r in (cfg_resp.json() or [])
                                if isinstance(r, dict)
                            }
                            for row in rows:
                                if isinstance(by_id.get(row["agent_id"]), dict):
                                    row["config"] = by_id[row["agent_id"]]
            except Exception:  # noqa: BLE001
                rows = []
        else:
            rows = joined_rows
        agents: list[AgentConfig] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            config_raw = row.get("config")
            joined = row.get("agent_configs")
            # one-to-one embeds arrive as an object; older/many shapes as a list
            if isinstance(joined, dict) and joined.get("config") is not None:
                config_raw = joined.get("config")
            elif isinstance(joined, list) and joined:
                joined_row = joined[0]
                if isinstance(joined_row, dict) and joined_row.get("config") is not None:
                    config_raw = joined_row.get("config")
            if isinstance(config_raw, list):
                config_raw = config_raw[0] if config_raw else {}
            if not isinstance(config_raw, dict):
                continue
            payload = dict(config_raw)
            payload["agent_id"] = str(row.get("agent_id") or payload.get("agent_id") or "")
            payload["user_id"] = str(user_id)
            agents.append(AgentConfig.from_dict(payload))
        return agents

    def exists(self, user_id: str, agent_id: str) -> bool:
        resp = http_pool.get(
            self._agents_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "agent_id": f"eq.{agent_id}",
                "select": "agent_id",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json() or []
        return bool(rows)

    def upsert(self, config: AgentConfig) -> None:
        config.refresh_derived_fields()
        row = {
            "agent_id": config.agent_id,
            "user_id": config.user_id,
            # v2 NOT NULL columns: never send an explicit NULL.
            "name": config.name or "",
            "role": config.role or "Orchestration",
            "user_prompt": config.user_prompt or "",
            "status": config.status or "Active",
            "trading_mode": normalize_trading_mode(config.trading_mode),
            "trading_paused": bool(getattr(config, "trading_paused", False)),
            "tool_catalog": list(config.tool_catalog or []),
            # Mirrored on every save so the columns cannot drift from config.
            # Normalized because 'anthropic' is a catalog alias for 'openai',
            # and only the canonical group is storable.
            "llm_provider": normalize_provider_group(config.llm_provider) or None,
            "model": config.model or "",
            "max_slots": int(config.max_slots or 1),
        }
        resp = http_pool.post(
            self._agents_endpoint,
            headers={**self._headers, "Prefer": "resolution=merge-duplicates"},
            json=[row],
            timeout=10.0,
        )
        # A registry that rejects the mirror columns still needs the config
        # kept durable; the config table is its canonical home either way.
        if resp.status_code >= 400:
            http_pool.post(
                self._configs_endpoint,
                headers={**self._headers, "Prefer": "resolution=merge-duplicates"},
                params={"on_conflict": "agent_id"},
                json=[{
                    "agent_id": config.agent_id,
                    "config": config.to_registry_dict(),
                }],
                timeout=10.0,
            )
        resp.raise_for_status()

        # The v2 schema promotes typed mirrors onto agent_configs (name,
        # status, tool_access, graph_ids, trigger_ids, scoring_constants) and
        # keys the row by its own uuid. ``agent_id`` links it back to the
        # registry row; a DB trigger fills registry.agent_config_id.
        #
        # graph_ids/trigger_ids are validated server-side against the owner's
        # graphs/triggers rows, so only ids that verifiably exist are mirrored;
        # anything else would make the config save trip a foreign-key check.
        # If the lookups fail, mirrors are skipped rather than saving stale ids.
        scoring = getattr(config, "scoring_policy", None)
        scoring_dict = (
            scoring.to_dict() if scoring is not None and hasattr(scoring, "to_dict")
            else {}
        )
        graph_ids = self._existing_user_ids(
            self._graphs_endpoint,
            user_id=config.user_id,
            candidates=[
                str(getattr(binding, "graph_id", "") or "").strip()
                for binding in (getattr(config, "graphs", None) or [])
            ],
        )
        trigger_ids = self._existing_user_ids(
            self._triggers_endpoint,
            user_id=config.user_id,
            candidates=[
                str(t).strip()
                for t in (getattr(config, "enabled_triggers", None) or [])
            ],
        )
        status = "active" if str(config.status).strip().lower() == "active" else "paused"
        config_resp = http_pool.post(
            self._configs_endpoint,
            headers={**self._headers, "Prefer": "resolution=merge-duplicates"},
            params={"on_conflict": "agent_id"},
            json=[{
                "agent_id": config.agent_id,
                "config": config.to_registry_dict(),
                "name": config.name or "",
                "status": status,
                "llm_provider": normalize_provider_group(config.llm_provider) or "",
                "model": config.model or "",
                "max_slots": int(config.max_slots),
                "tool_access": list(config.tool_catalog),
                "user_prompt": config.user_prompt or "",
                "trading_mode": normalize_trading_mode(config.trading_mode),
                "graph_ids": graph_ids,
                "trigger_ids": trigger_ids,
                "scoring_constants": scoring_dict if isinstance(scoring_dict, dict) else {},
            }],
            timeout=10.0,
        )
        config_resp.raise_for_status()

    def _existing_user_ids(
        self, endpoint: str, *, user_id: str, candidates: list[str]
    ) -> list[str]:
        """Filter candidate ids to ones that exist for this user in a table.

        Used to populate agent_configs.graph_ids / trigger_ids mirrors: the v2
        schema validates each array item against the owner's rows, so a stale
        or legacy binding id must not be mirrored. Lookup failure is not a
        save failure — mirrors are simply skipped.
        """
        wanted = {c for c in candidates if c.strip()}
        if not wanted:
            return []
        id_column = "graph_id" if endpoint.rstrip("/").endswith("graphs") else "trigger_id"
        try:
            resp = http_pool.get(
                endpoint,
                headers=self._headers,
                params={
                    "user_id": f"eq.{user_id}",
                    "select": id_column,
                    "limit": "1000",
                },
                timeout=10.0,
            )
            if resp.status_code >= 400:
                return []
            rows = resp.json() or []
        except Exception:  # noqa: BLE001
            return []
        valid: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            rid = str(row.get(id_column) or "").strip()
            if rid and rid in wanted and rid not in valid:
                valid.append(rid)
        return valid

    def delete(self, user_id: str, agent_id: str) -> None:
        self.delete_open_markets_for_agent(user_id, agent_id)
        resp = http_pool.delete(
            self._agents_endpoint,
            headers=self._headers,
            params={"agent_id": f"eq.{agent_id}", "user_id": f"eq.{user_id}"},
            timeout=10.0,
        )
        resp.raise_for_status()

    def load_open_markets(self, user_id: str) -> dict[str, list[OpenMarket]]:
        """Active watchlist = non-closed agent_markets rows."""
        resp = http_pool.get(
            self._markets_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "status": "neq.closed",
                "select": (
                    "agent_id,condition_id,title,slug,market_url,platform,source_goal,"
                    "graph_synced,added_at,last_price,last_checked_at,status"
                ),
                "order": "added_at.asc",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        grouped: dict[str, list[OpenMarket]] = {}
        for row in resp.json():
            if not isinstance(row, dict):
                continue
            agent_id = str(row.get("agent_id") or "").strip()
            if not agent_id:
                continue
            grouped.setdefault(agent_id, []).append(_open_market_from_row(row))
        return grouped

    def replace_agent_open_markets(
        self, user_id: str, agent_id: str, markets: list[OpenMarket]
    ) -> None:
        """Sync watching watchlist; never delete open/closed position rows."""
        trading_mode = self._agent_trading_mode(user_id, agent_id)
        new_keys = {_market_key(m.condition_id, m.title) for m in markets}

        current_resp = http_pool.get(
            self._markets_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "agent_id": f"eq.{agent_id}",
                "select": "market_id,condition_id,title,status",
            },
            timeout=10.0,
        )
        current_resp.raise_for_status()
        current_rows = [r for r in current_resp.json() if isinstance(r, dict)]
        # One market can hold several rows: an agent switched from paper to
        # live keeps its paper close beside the live position, and a market
        # re-entered after a close has the old closed row too. The active row
        # must win. A plain dict kept whichever row came back last, so when
        # that was the CLOSED one this re-watched it under its own id: with
        # the live row present that hit the "status <> 'closed'" unique index
        # (409, "already on this agent's watchlist") and failed every settings
        # save; without one it would have turned a finished trade back into a
        # watchlist row.
        current_by_key: dict[str, dict[str, Any]] = {}
        for row in current_rows:
            key = _market_key(str(row.get("condition_id") or ""), str(row.get("title") or ""))
            prior = current_by_key.get(key)
            if prior is None or _watchlist_rank(row) > _watchlist_rank(prior):
                current_by_key[key] = row

        # Upsert watchlist fields. Keep open/closed status if a position exists.
        # Built first and sent as ONE request (it used to be one POST per
        # market). Keyed by market_id, last entry winning, because Postgres
        # rejects an upsert that touches the same row twice in one statement.
        payloads: dict[str, dict[str, Any]] = {}
        for market in markets:
            key = _market_key(market.condition_id, market.title)
            existing = current_by_key.get(key)
            existing_status = str((existing or {}).get("status") or "watching")
            # Keep open positions; re-watch closed markets as watching
            status = "open" if existing_status == "open" else "watching"
            market_id = str((existing or {}).get("market_id") or "") or _stable_market_id(
                user_id, agent_id, market.condition_id, market.title
            )
            payloads[market_id] = {
                "market_id": market_id,
                "user_id": user_id,
                "agent_id": agent_id,
                "condition_id": market.condition_id,
                "title": market.title,
                "slug": market.slug,
                "platform": market.platform,
                "trading_mode": trading_mode,
                "status": status,
                "source_goal": market.source_goal,
                "graph_synced": market.graph_synced,
                "added_at": market.added_at,
                "last_price": market.last_price,
                "last_checked_at": market.last_checked_at,
            }
        rows = list(payloads.values())
        for start in range(0, len(rows), _MARKET_WRITE_CHUNK):
            insert_resp = http_pool.post(
                self._markets_endpoint,
                headers={
                    **self._headers,
                    "Prefer": "resolution=merge-duplicates,return=minimal",
                },
                params={"on_conflict": "market_id"},
                json=rows[start : start + _MARKET_WRITE_CHUNK],
                timeout=15.0,
            )
            if insert_resp.status_code == 409:
                raise AgentStoreError(
                    "One or more markets are already on this agent's watchlist."
                )
            insert_resp.raise_for_status()

        # Delete only watching rows that dropped off the watchlist, in one
        # request per chunk instead of one per row.
        dropped: list[str] = []
        for row in current_rows:
            if str(row.get("status") or "") != "watching":
                continue
            key = _market_key(
                str(row.get("condition_id") or ""), str(row.get("title") or "")
            )
            if key in new_keys:
                continue
            market_id = str(row.get("market_id") or "").strip()
            if market_id:
                dropped.append(market_id)
        for start in range(0, len(dropped), _MARKET_DELETE_CHUNK):
            http_pool.delete(
                self._markets_endpoint,
                headers=self._headers,
                params={
                    "market_id": _postgrest_in(dropped[start : start + _MARKET_DELETE_CHUNK])
                },
                timeout=10.0,
            ).raise_for_status()

    def delete_open_markets_for_agent(self, user_id: str, agent_id: str) -> None:
        resp = http_pool.delete(
            self._markets_endpoint,
            headers=self._headers,
            params={"user_id": f"eq.{user_id}", "agent_id": f"eq.{agent_id}"},
            timeout=10.0,
        )
        resp.raise_for_status()

    def find_market_owner(
        self,
        user_id: str,
        *,
        condition_id: str = "",
        title: str = "",
        agent_id: str = "",
    ) -> str | None:
        cid = (condition_id or "").strip().lower()
        title_norm = (title or "").strip()
        params: dict[str, str] = {
            "user_id": f"eq.{user_id}",
            "status": "neq.closed",
            "select": "agent_id",
            "limit": "1",
        }
        if agent_id.strip():
            params["agent_id"] = f"eq.{agent_id.strip()}"
        if cid:
            params["condition_id"] = f"eq.{cid}"
        elif title_norm:
            params["title"] = f"ilike.{title_norm}"
        else:
            return None
        resp = http_pool.get(
            self._markets_endpoint,
            headers=self._headers,
            params=params,
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            return None
        return str(rows[0].get("agent_id") or "") or None

    def release_market(
        self, user_id: str, *, condition_id: str = "", title: str = ""
    ) -> None:
        """Remove watching rows; mark open positions closed instead of hard-delete."""
        cid = (condition_id or "").strip().lower()
        title_norm = (title or "").strip()
        params: dict[str, str] = {
            "user_id": f"eq.{user_id}",
            "status": "neq.closed",
            "select": "market_id,status",
        }
        if cid:
            params["condition_id"] = f"eq.{cid}"
        elif title_norm:
            params["title"] = f"ilike.{title_norm}"
        else:
            return
        resp = http_pool.get(
            self._markets_endpoint,
            headers=self._headers,
            params=params,
            timeout=10.0,
        )
        resp.raise_for_status()
        for row in resp.json() or []:
            if not isinstance(row, dict):
                continue
            market_id = str(row.get("market_id") or "").strip()
            if not market_id:
                continue
            if str(row.get("status") or "") == "open":
                http_pool.patch(
                    self._markets_endpoint,
                    headers=self._headers,
                    params={"market_id": f"eq.{market_id}"},
                    json={"status": "closed"},
                    timeout=10.0,
                ).raise_for_status()
            else:
                http_pool.delete(
                    self._markets_endpoint,
                    headers=self._headers,
                    params={"market_id": f"eq.{market_id}"},
                    timeout=10.0,
                ).raise_for_status()

    def load_simulated_positions(
        self, user_id: str, *, agent_id: str = "", status: str = ""
    ) -> list[SimulatedPosition]:
        params: dict[str, str] = {
            "user_id": f"eq.{user_id}",
            "status": "in.(open,closed)",
            "select": "*",
            # ``market_id`` is unique: without it two rows with the same
            # ``entry_at`` can swap between pages and one is read twice, one never.
            "order": "entry_at.asc,market_id.asc",
        }
        if agent_id.strip():
            params["agent_id"] = f"eq.{agent_id.strip()}"
        status_filter = status.strip().lower()
        if status_filter in {"open", "closed"}:
            params["status"] = f"eq.{status_filter}"
        # Paged: a user-wide read (no ``agent_id``) can pass PostgREST's
        # 1000-row response cap, and a capped read would silently drop positions.
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            resp = http_pool.get(
                self._markets_endpoint,
                headers=self._headers,
                params={**params, "limit": str(_LIVE_PAGE), "offset": str(offset)},
                timeout=10.0,
            )
            resp.raise_for_status()
            page = [row for row in resp.json() if isinstance(row, dict)]
            rows.extend(page)
            if len(page) < _LIVE_PAGE:
                break
            offset += _LIVE_PAGE
        return [_sim_position_from_row(row) for row in rows]

    def list_open_position_owners(
        self, *, trading_modes: tuple[str, ...] = ("paper",)
    ) -> dict[str, set[str]]:
        """``{user_id: {agent_id}}`` for agents with no running book worker that
        hold an open position in these modes.

        This is how the reconcile sweep learns which books are worth looking at.
        Active agents are settled by their own book worker, and they are most of
        the fleet, so the paused agents are found first (a small read of
        ``agent_registry``) and only their positions are listed. The cost then
        follows the number of paused agents, not the size of the whole fleet's
        books. ``neq.Active`` is a superset of what ``book_worker_runs`` calls
        not-running, so the caller still applies that test.
        """
        paused: set[tuple[str, str]] = set()
        offset = 0
        while True:
            resp = http_pool.get(
                self._agents_endpoint,
                headers=self._headers,
                params={
                    "status": "neq.Active",
                    "select": "user_id,agent_id",
                    "order": "agent_id.asc,user_id.asc",
                    "limit": str(_LIVE_PAGE),
                    "offset": str(offset),
                },
                timeout=15.0,
            )
            resp.raise_for_status()
            page = [row for row in resp.json() if isinstance(row, dict)]
            for row in page:
                user_id = str(row.get("user_id") or "")
                agent_id = str(row.get("agent_id") or "")
                if user_id and agent_id:
                    paused.add((user_id, agent_id))
            if len(page) < _LIVE_PAGE:
                break
            offset += _LIVE_PAGE

        owners: dict[str, set[str]] = {}
        if not paused:
            return owners
        modes = ",".join(m.strip().lower() for m in trading_modes if m.strip())
        agent_ids = sorted({agent_id for _, agent_id in paused})
        for start in range(0, len(agent_ids), _AGENT_ID_CHUNK):
            params = {
                "status": "eq.open",
                "trading_mode": f"in.({modes})",
                "agent_id": _postgrest_in(agent_ids[start : start + _AGENT_ID_CHUNK]),
                "select": "user_id,agent_id",
                # ``market_id`` is unique, so pages never overlap or skip a row.
                "order": "market_id.asc",
            }
            offset = 0
            while True:
                resp = http_pool.get(
                    self._markets_endpoint,
                    headers=self._headers,
                    params={**params, "limit": str(_LIVE_PAGE), "offset": str(offset)},
                    timeout=15.0,
                )
                resp.raise_for_status()
                page = [row for row in resp.json() if isinstance(row, dict)]
                for row in page:
                    pair = (str(row.get("user_id") or ""), str(row.get("agent_id") or ""))
                    if pair in paused:
                        owners.setdefault(pair[0], set()).add(pair[1])
                if len(page) < _LIVE_PAGE:
                    break
                offset += _LIVE_PAGE
        return owners

    def list_live_position_rows(self, *, updated_since: str = "") -> list[dict[str, Any]]:
        """Live rows across every user, sparse, for ``trading.stop_watcher``.

        With ``updated_since`` this is the delta: every live row changed at or
        after that instant, closed ones included so a close drops its stop.
        Without it, every open live row. Paged, because one read spans the
        whole fleet; served by ``agent_markets_live_updated_idx``.
        """
        params: dict[str, str] = {
            "trading_mode": "eq.live",
            "select": _LIVE_STOP_COLUMNS,
            "order": "updated_at.asc,market_id.asc",
        }
        if updated_since:
            params["updated_at"] = f"gte.{updated_since}"
        else:
            params["status"] = "eq.open"
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            resp = http_pool.get(
                self._markets_endpoint,
                headers=self._headers,
                params={**params, "limit": str(_LIVE_PAGE), "offset": str(offset)},
                timeout=15.0,
            )
            resp.raise_for_status()
            page = [row for row in resp.json() if isinstance(row, dict)]
            rows.extend(page)
            if len(page) < _LIVE_PAGE:
                return rows
            offset += _LIVE_PAGE

    def claim_stop_exit(self, user_id: str, market_id: str, *, stale_before: str) -> bool:
        """Mark one open live row ``stopping`` unless another exit is unwinding it.

        One conditional PATCH, so of two claimants exactly one gets the row
        back. A ``stopping`` claim older than ``stale_before`` belonged to a
        process that died mid-exit and may be taken over.
        """
        from trading.stop_index import STATUS_STOPPING, WATCHED_STATUSES

        watched = ",".join(sorted(WATCHED_STATUSES))
        resp = http_pool.patch(
            self._markets_endpoint,
            headers={**self._headers, "Prefer": "return=representation"},
            params={
                "market_id": f"eq.{market_id}",
                "user_id": f"eq.{user_id}",
                "status": "eq.open",
                "or": (
                    f"(live_order_status.in.({watched}),"
                    f'and(live_order_status.eq.{STATUS_STOPPING},updated_at.lt."{stale_before}"))'
                ),
                "select": "market_id",
            },
            json={"live_order_status": STATUS_STOPPING},
            timeout=10.0,
        )
        resp.raise_for_status()
        return bool(resp.json() or [])

    def load_realized_summary(self, user_id: str, *, agent_id: str) -> dict[str, Any]:
        """Closed-position P&L totals, scalars only.

        Deliberately not ``load_simulated_positions(status="closed")``: that
        selects ``*`` and would drag every exit_plan / entry_conditions jsonb
        blob across the wire for the whole history just to add up one column.
        Served by the existing (user_id, agent_id, status) index.
        """
        resp = http_pool.get(
            self._markets_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "agent_id": f"eq.{agent_id.strip()}",
                "status": "eq.closed",
                "select": "realized_pnl_usd",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = [r for r in resp.json() if isinstance(r, dict)]
        return _realized_summary_from_pnls(r.get("realized_pnl_usd") for r in rows)

    def find_simulated_position(
        self, user_id: str, *, agent_id: str, condition_id: str
    ) -> SimulatedPosition | None:
        """The most recently touched row for one condition_id, any status.

        Hydrates a sparse position patch — a close writes only the columns it
        changed (see ``loop.record``), so applying it needs the rest of the
        row read back first. Any status, not only open: a replayed close (the
        sandbox outbox re-posts on delivery failure) finds the row already
        closed, and that closed row — not an open one, which no longer exists
        — is exactly what the second application must hydrate from. Scoped to
        one condition_id server-side rather than ``load_simulated_positions``'
        whole-history pull, and ordered by ``updated_at`` so a stale, older
        closed row from an earlier open→close cycle on the same market never
        wins over the row this patch actually belongs to.
        """
        cid = (condition_id or "").strip().lower()
        if not cid:
            return None
        resp = http_pool.get(
            self._markets_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "agent_id": f"eq.{agent_id}",
                "condition_id": f"eq.{cid}",
                "status": "in.(open,closed)",
                "select": "*",
                "order": "updated_at.desc",
                "limit": "1",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        rows = [r for r in resp.json() if isinstance(r, dict)]
        return _sim_position_from_row(rows[0]) if rows else None

    def _market_row_exists(self, market_id: str) -> bool:
        """Whether a row with this exact market_id is already stored, any status.

        Only consulted on the close-with-no-open-row path, so the extra round
        trip is rare. Fails CLOSED (returns True) when the lookup itself errors:
        the caller uses this to decide whether to refuse a write, and refusing
        on a network blip would silently drop a legitimate close. An unnecessary
        upsert is idempotent; a dropped close is not recoverable.
        """
        mid = str(market_id or "").strip()
        if not mid:
            return False
        try:
            resp = http_pool.get(
                self._markets_endpoint,
                headers=self._headers,
                params={
                    "market_id": f"eq.{mid}",
                    "select": "market_id",
                    "limit": "1",
                },
                timeout=10.0,
            )
            if resp.status_code >= 400:
                return True
            return bool(resp.json() or [])
        except Exception:  # noqa: BLE001
            return True

    def upsert_simulated_position(self, position: SimulatedPosition) -> None:
        trading_mode = self._agent_trading_mode(position.user_id, position.agent_id)
        row = _sim_position_row(position, trading_mode=trading_mode)
        # Prefer matching an existing active market by condition/title so watchlist
        # and position share one row.
        cid = (position.condition_id or "").strip().lower()
        find_params: dict[str, str] = {
            "user_id": f"eq.{position.user_id}",
            "agent_id": f"eq.{position.agent_id}",
            "status": "neq.closed",
            "select": "market_id,position_version,status",
            "limit": "1",
        }
        if cid:
            find_params["condition_id"] = f"eq.{cid}"
        elif position.title.strip():
            find_params["title"] = f"ilike.{position.title.strip()}"
        existing = None
        try:
            find_resp = http_pool.get(
                self._markets_endpoint,
                headers=self._headers,
                params=find_params,
                timeout=10.0,
            )
            if find_resp.status_code < 400:
                rows = find_resp.json() or []
                if rows and isinstance(rows[0], dict):
                    existing = rows[0]
        except Exception:  # noqa: BLE001
            existing = None
        if existing:
            row["market_id"] = str(existing.get("market_id") or row["market_id"])
            try:
                row["position_version"] = int(existing.get("position_version") or 1) + 1
            except (TypeError, ValueError):
                row["position_version"] = int(position.position_version or 1) + 1
        elif row["status"] == "closed" and not self._market_row_exists(row["market_id"]):
            # A close is always an update to a row that already exists; it must
            # never INSERT. The find above only sees non-closed rows, so a
            # REPLAYED close (the row is closed by now) matches nothing and
            # would insert a second closed row under the DTO's own id.
            #
            # That is reachable: the run-payload POST applies patches before it
            # can still fail, and the sandbox outbox re-posts the identical
            # payload. It is also invisible — load_realized_summary sums every
            # closed row, and the unique index is `where status <> 'closed'`, so
            # nothing catches the duplicate and the position's P&L is banked
            # twice into equity, which is what Kelly sizes against.
            #
            # The ids differ in exactly the case that matters: a position opened
            # inside a sandbox adopts the watchlist row's `mkt-<sha1>` market_id
            # in the DB, while the sandbox's local book still carries the DTO's
            # `sim-<uuid>` — so the replayed close's market_id finds nothing.
            logger.warning(
                "refusing to insert a closed position with no row to close "
                "agent_id=%s condition_id=%s market_id=%s",
                position.agent_id,
                position.condition_id,
                row["market_id"],
            )
            return
        resp = http_pool.post(
            self._markets_endpoint,
            headers={
                **self._headers,
                "Prefer": "resolution=merge-duplicates,return=minimal",
            },
            params={"on_conflict": "market_id"},
            json=[row],
            timeout=10.0,
        )
        if resp.status_code not in (200, 201):
            resp.raise_for_status()

    def upsert_user_wallet(self, user_id: str, row: dict[str, Any]) -> None:
        """Update trading fields on the existing ``user_profiles`` row.

        Authentication creates the profile before wallet provisioning. Do not
        insert a partial profile here: its required identity fields remain owned
        by ``ensure_user_profile`` rather than being blanked by a wallet retry.
        """
        payload = {k: v for k, v in row.items() if v is not None}
        if not payload:
            return
        patched = http_pool.patch(
            self._user_profiles_endpoint,
            headers={**self._headers, "Prefer": "return=representation"},
            params={"user_id": f"eq.{user_id}"},
            json=payload,
            timeout=10.0,
        )
        if patched.status_code < 400:
            try:
                updated = patched.json()
            except Exception:  # noqa: BLE001
                updated = None
            if isinstance(updated, list) and updated:
                return
        if patched.status_code >= 400:
            patched.raise_for_status()
        raise AgentStoreError(
            "Cannot save trading-wallet state because the user profile does not exist"
        )

    def load_user_wallet(self, user_id: str) -> dict[str, Any] | None:
        resp = http_pool.get(
            self._user_profiles_endpoint,
            headers=self._headers,
            params={
                "user_id": f"eq.{user_id}",
                "select": ",".join(_WALLET_COLUMNS),
                "limit": "1",
            },
            timeout=10.0,
        )
        if resp.status_code >= 400:
            return None
        rows = [r for r in (resp.json() or []) if isinstance(r, dict)]
        if not rows:
            return None
        row = dict(rows[0])
        # The logical wallet view has historically exposed this name. Keep that
        # in-process compatibility while the database has one profile column.
        row["approvals_set_at"] = row.pop("trading_approvals_set_at", None)
        return row

    def record_credential_access(self, user_id: str, agent_id: str, *, reason: str) -> None:
        try:
            http_pool.post(
                self._credential_access_endpoint,
                headers={**self._headers, "Prefer": "return=minimal"},
                json=[
                    {
                        "agent_id": agent_id,
                        "user_id": user_id,
                        "reason": str(reason or "")[:200],
                    }
                ],
                timeout=5.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("credential access audit failed agent_id=%s: %s", agent_id, exc)


def _build_store():
    url = (os.getenv("SUPABASE_URL") or "").strip()
    service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if url and service_key:
        logger.info("agent registry: Supabase store (%s)", url)
        return SupabaseAgentStore(url, service_key)
    logger.info("agent registry: local JSON store (%s)", _DATA_DIR)
    return JsonFileAgentStore()


_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    with _store_lock:
        if _store is None:
            _store = _build_store()
        return _store


def list_live_position_rows(*, updated_since: str = "") -> list[dict[str, Any]]:
    """Every user's live position rows (see ``SupabaseAgentStore.list_live_position_rows``)."""
    return get_store().list_live_position_rows(updated_since=updated_since)


def list_open_position_owners(
    *, trading_modes: tuple[str, ...] = ("paper",)
) -> dict[str, set[str]]:
    """Every user's agents that hold an open position (see the store methods)."""
    return get_store().list_open_position_owners(trading_modes=trading_modes)


class AgentRegistry:
    """Per-user view over durable configuration and isolated agent graphs."""

    def __init__(self, user_id: str, *, zep=None) -> None:
        self.user_id = user_id
        # Reusable memory graphs live in ``zep``.
        self._zep = zep
        self._store = get_store()

    # ── reads ────────────────────────────────────────────────────────────

    def _hydrate_open_markets(self, agents: list[AgentConfig]) -> list[AgentConfig]:
        stored = self._store.load_open_markets(self.user_id)
        if stored:
            for agent in agents:
                agent.open_markets = list(stored.get(agent.agent_id, []))
            return agents

        # Legacy: markets embedded in agent config — migrate into open_markets store.
        migrated = False
        for agent in agents:
            legacy = list(agent.open_markets)
            if not legacy:
                continue
            agent.open_markets = list(legacy)
            migrated = True
        if migrated:
            for agent in agents:
                if agent.open_markets:
                    self._store.replace_agent_open_markets(
                        self.user_id, agent.agent_id, agent.open_markets
                    )
                self._store.upsert(agent)
        return agents

    def list_agents(self, include_archived: bool = False) -> list[AgentConfig]:
        del include_archived
        ttl = _list_cache_ttl_s()
        cache_key = _list_cache_key(self)
        if ttl > 0:
            now = time.monotonic()
            with _list_cache_lock:
                cached = _list_cache.get(cache_key)
                if cached and now - cached[0] < ttl:
                    return cached[1]
        agents = self._hydrate_open_markets(self._store.load(self.user_id))
        agents = sorted(agents, key=lambda a: a.created_at)
        if ttl > 0:
            with _list_cache_lock:
                _list_cache[cache_key] = (time.monotonic(), agents)
        return agents

    def get(self, agent_id: str) -> AgentConfig | None:
        for agent in self.list_agents(include_archived=True):
            if agent.agent_id == agent_id:
                return agent
        return None

    def find_by_name(self, name: str) -> AgentConfig | None:
        target = normalize_agent_name(name).lower()
        if not target:
            return None
        for agent in self.list_agents(include_archived=True):
            if agent.name.lower() == target:
                return agent
        return None

    def market_owner(
        self, *, condition_id: str = "", title: str = "", agent_id: str = ""
    ) -> str | None:
        """Return agent_id if the given agent already watches this market."""
        return self._store.find_market_owner(
            self.user_id,
            condition_id=condition_id,
            title=title,
            agent_id=agent_id,
        )

    # ── open markets ─────────────────────────────────────────────────────

    def monitor_market(
        self,
        config: AgentConfig,
        market: dict[str, Any],
        *,
        source_goal: str = "",
        graph_synced: bool = False,
    ) -> bool:
        """Add a market to one agent's watchlist (per-agent exclusivity only)."""
        condition_id = str(
            market.get("conditionId") or market.get("condition_id") or ""
        ).strip().lower()
        title = str(market.get("question") or market.get("title") or "")
        owner = self.market_owner(
            condition_id=condition_id, title=title, agent_id=config.agent_id
        )
        if owner == config.agent_id:
            return False
        if not config.monitor_market(
            market, source_goal=source_goal, graph_synced=graph_synced
        ):
            return False
        try:
            self._store.replace_agent_open_markets(
                self.user_id, config.agent_id, config.open_markets
            )
        except AgentStoreError:
            config.open_markets.pop()
            config.touch()
            return False
        _invalidate_list_cache(self)
        return True

    def unmonitor_market(
        self,
        config: AgentConfig,
        *,
        condition_id: str = "",
        title: str = "",
    ) -> bool:
        if not config.unmonitor_market(condition_id=condition_id, title=title):
            return False
        self._store.replace_agent_open_markets(
            self.user_id, config.agent_id, config.open_markets
        )
        _invalidate_list_cache(self)
        return True

    def sync_open_markets(self, config: AgentConfig) -> None:
        """Persist the agent's in-memory open_markets list (e.g. after price updates)."""
        self._store.replace_agent_open_markets(
            self.user_id, config.agent_id, config.open_markets
        )
        _invalidate_list_cache(self)

    def _reassign_market_to_agent(
        self,
        from_agent: AgentConfig,
        to_config: AgentConfig,
        *,
        condition_id: str = "",
        title: str = "",
    ) -> bool:
        """Move one watchlist row from a redeployed agent id to the current one."""
        key = _market_key(condition_id, title)
        moved: OpenMarket | None = None
        for market in list(from_agent.open_markets):
            if _market_key(market.condition_id, market.title) != key:
                continue
            moved = market
            from_agent.unmonitor_market(
                condition_id=market.condition_id, title=market.title
            )
            break
        self._store.replace_agent_open_markets(
            self.user_id, from_agent.agent_id, from_agent.open_markets
        )
        if moved is None:
            return False
        if not to_config.monitor_market(
            {
                "conditionId": moved.condition_id,
                "question": moved.title,
                "slug": moved.slug,
                "platform": moved.platform,
            },
            source_goal=moved.source_goal,
            graph_synced=moved.graph_synced,
        ):
            return False
        if moved.last_price is not None:
            to_config.open_markets[-1].last_price = moved.last_price
        if moved.last_checked_at:
            to_config.open_markets[-1].last_checked_at = moved.last_checked_at
        try:
            self._store.replace_agent_open_markets(
                self.user_id, to_config.agent_id, to_config.open_markets
            )
        except AgentStoreError:
            to_config.open_markets.pop()
            to_config.touch()
            return False
        logger.info(
            "reassigned market from %s to %s user=%s market=%s",
            from_agent.agent_id,
            to_config.agent_id,
            self.user_id,
            condition_id or title,
        )
        return True

    # ── simulated positions ──────────────────────────────────────────────

    def list_simulated_positions(
        self,
        *,
        agent_id: str = "",
        status: str = "",
    ) -> list[SimulatedPosition]:
        return self._store.load_simulated_positions(
            self.user_id, agent_id=agent_id, status=status
        )

    def realized_summary(self, *, agent_id: str) -> dict[str, Any]:
        """Closed-position P&L totals for one agent — the bankroll read."""
        return self._store.load_realized_summary(self.user_id, agent_id=agent_id)

    def has_open_simulated_position(self, agent_id: str, condition_id: str) -> bool:
        cid = (condition_id or "").strip().lower()
        if not cid:
            return False
        for position in self.list_simulated_positions(agent_id=agent_id, status="open"):
            if position.condition_id == cid:
                return True
        return False

    def open_simulated_position(self, position: SimulatedPosition) -> SimulatedPosition:
        if self.has_open_simulated_position(position.agent_id, position.condition_id):
            return position
        # Enforce registry's user_id — never trust the position's embedded user_id
        position.user_id = self.user_id
        self._store.upsert_simulated_position(position)
        position._target_cleared = False  # written; a later save must not repeat it
        # ``agent_markets`` also hydrates the process-wide list/get cache. A
        # newly opened position must be visible to the next API/dashboard read,
        # rather than only after its TTL expires.
        _invalidate_list_cache(self)
        return position

    def save_simulated_position(self, position: SimulatedPosition) -> SimulatedPosition:
        # Enforce registry's user_id — never trust the position's embedded user_id
        position.user_id = self.user_id
        self._store.upsert_simulated_position(position)
        position._target_cleared = False  # written; a later save must not repeat it
        # Covers close and adjustment patches as well as ordinary updates.
        _invalidate_list_cache(self)
        return position

    def apply_position_patch(self, patch: dict[str, Any]) -> SimulatedPosition:
        """Hydrate a sparse position patch against the stored row, then write.

        ``patch`` carries only the columns this wake's write actually changed,
        plus an identity header (position_id, condition_id, user_id, agent_id).
        ``SimulatedPosition.from_dict`` cannot tell "absent" from "default", so
        every column the patch omits is filled in here from the row already on
        file — never left to ``from_dict``'s own defaults, which would blank
        provenance columns (``market_url``, ``source_goal``,
        ``entry_conditions``, ...) on every close or adjust, since those
        defaults are real values (``None``/``""``/``[]``) once serialized, not
        an absence the write path can distinguish from a deliberate blank.

        Routing mirrors ``open_simulated_position``/``save_simulated_position``:
        a close or an update to an already-open row always writes; a genuinely
        new open goes through ``open_simulated_position``'s own guard against a
        replayed duplicate double-bumping ``position_version``. Reuses the one
        lookup this needs instead of calling ``has_open_simulated_position``
        and then writing separately — that pattern already fetched these rows
        once per patch; this fetches them once too, just for both purposes.
        """
        agent_id = str(patch.get("agent_id") or "")
        condition_id = str(patch.get("condition_id") or "")
        status = str(patch.get("status") or "open").strip().lower()
        stored = self.find_simulated_position(agent_id=agent_id, condition_id=condition_id)
        merged = {**stored.to_dict(), **patch} if stored is not None else dict(patch)
        position = SimulatedPosition.from_dict(merged)
        if patch.get("_clear_target_sell"):
            position.clear_target_sell()
        if status == "closed":
            return self.save_simulated_position(position)
        if stored is not None and stored.status == "open":
            # Mark / freshness / adjustment update to a row already open.
            return self.save_simulated_position(position)
        return self.open_simulated_position(position)

    def find_simulated_position(
        self, *, agent_id: str, condition_id: str
    ) -> SimulatedPosition | None:
        return self._store.find_simulated_position(
            self.user_id, agent_id=agent_id, condition_id=condition_id
        )

    def claim_stop_exit(self, position_id: str, *, stale_before: str) -> bool:
        """Claim one of this user's open live rows for a stop exit (``stopping``)."""
        claimed = self._store.claim_stop_exit(
            self.user_id, position_id, stale_before=stale_before
        )
        _invalidate_list_cache(self)
        return claimed

    def save_user_wallet(self, **fields: Any) -> None:
        """Upsert this user's wallet row. Only the fields given are written."""
        self._store.upsert_user_wallet(self.user_id, dict(fields))

    def load_user_wallet(self) -> dict[str, Any] | None:
        """This user's Privy wallet, or ``None`` if none is provisioned."""
        return self._store.load_user_wallet(self.user_id)

    def record_credential_access(self, agent_id: str, *, reason: str) -> None:
        """Audit one moment this process gained power over the owner's funds."""
        self._store.record_credential_access(self.user_id, agent_id, reason=reason)

    def record_wallet_access(self, *, reason: str) -> None:
        """The same audit, for a user-scoped action with no agent attached."""
        self._store.record_credential_access(self.user_id, "", reason=reason)

    def has_user_wallet(self) -> bool:
        wallet = self.load_user_wallet() or {}
        return bool(str(wallet.get("wallet_address") or "").strip())

    # ── writes ───────────────────────────────────────────────────────────

    def create(self, config: AgentConfig) -> AgentConfig:
        config.name = normalize_agent_name(config.name)
        if not config.name:
            raise AgentStoreError("Agent needs a name.")
        if self.find_by_name(config.name) is not None:
            raise AgentStoreError(f"You already have an agent named {config.name}.")
        if len(self.list_agents(include_archived=True)) >= MAX_AGENTS_PER_USER:
            raise AgentStoreError(
                f"Agent limit reached ({MAX_AGENTS_PER_USER}). Remove one first."
            )
        config.user_id = self.user_id
        open_markets = list(config.open_markets)
        config.open_markets = []
        write_started = False
        try:
            # A create is not successful until both the registry row and its
            # config row are durable.  In particular, do not mask a failed
            # agent_configs write: callers would otherwise schedule a
            # provision for an agent that the next registry load cannot see.
            # Supabase writes the registry before agent_configs.  Start the
            # compensation boundary before that call because a config failure
            # can raise after the registry row has already committed.
            write_started = True
            self._store.upsert(config)
            if open_markets:
                deduped: list[OpenMarket] = []
                seen: set[str] = set()
                for market in open_markets:
                    key = _market_key(market.condition_id, market.title)
                    if key in seen:
                        continue
                    if self.market_owner(
                        condition_id=market.condition_id, title=market.title
                    ):
                        continue
                    seen.add(key)
                    deduped.append(market)
                config.open_markets = deduped
                if deduped:
                    self._store.replace_agent_open_markets(
                        self.user_id, config.agent_id, deduped
                    )
            self._provision_memory_graphs(config)
            # Public creation receives both Zep clients.  Do not persist a
            # deployable configuration until their provisioning calls returned
            # the identifiers the runtime needs.  Maintenance callers without
            # graph clients remain supported above.
            if self._zep is not None and any(
                not str(binding.zep_user_id or "").strip()
                for binding in (config.graphs or [])
            ):
                raise AgentStoreError(
                    "Knowledge-graph provisioning did not return an ID."
                )
            self._store.upsert(config)
        except Exception as exc:  # noqa: BLE001
            if write_started:
                try:
                    self._store.delete(self.user_id, config.agent_id)
                except Exception as delete_exc:  # noqa: BLE001
                    logger.warning(
                        "failed to roll back incomplete agent create %s: %s",
                        config.agent_id,
                        delete_exc,
                    )
            _invalidate_list_cache(self)
            if isinstance(exc, AgentStoreError):
                raise
            raise AgentStoreError(
                "Could not save the agent configuration. Please try again."
            ) from exc
        _invalidate_list_cache(self)
        return config

    def update(self, config: AgentConfig, *, mirror: bool = True) -> AgentConfig:
        # Bypass the list cache — a stale in-memory AgentConfig must not
        # recreate a row that was deleted from the durable store.
        if not self._store.exists(self.user_id, config.agent_id):
            logger.warning(
                "skip update for missing agent %s (stale cache?)", config.agent_id
            )
            _invalidate_list_cache(self)
            return config
        config.touch()
        open_markets = list(config.open_markets)
        config.open_markets = []
        self._store.upsert(config)
        config.open_markets = open_markets
        self.sync_open_markets(config)
        if mirror:
            self._provision_memory_graphs(config, tolerant=True)
        _invalidate_list_cache(self)
        return config

    def delete(self, agent_id: str) -> None:
        # Unlink only — shared library graphs are not destroyed with the agent.
        self._store.delete(self.user_id, agent_id)
        _invalidate_list_cache(self)

    # ── Memory bindings ────────────────────────────────────────────────────

    def _index_profile_graph(self, config: AgentConfig) -> None:
        """No-op: graph registry is ``agent_graphs`` only (no profile jsonb index)."""
        del config

    def _provision_memory_graphs(self, config: AgentConfig, *, tolerant: bool = False) -> None:
        """Provision this agent's selected memory bindings.

        Memory bindings are reusable and live in ``ZEP_API_KEY``. That is now
        the only Zep project: the per-agent instruction graph this method also
        provisioned was removed along with the instruction feature.

        ``tolerant`` is for re-mirroring an agent that already exists: a
        binding that already carries its Zep ids keeps them when Zep cannot be
        reached (a rate limit, an outage), instead of failing the whole save.
        Those ids came from a provisioning that succeeded, and re-confirming
        them is a courtesy, not a precondition.
        """
        from graph.store import (
            ensure_graph_provisioned,
            get_user_graph,
        )

        config.sync_primary_graph_fields()
        bindings = config.graphs or []
        if not bindings:
            # Registry-only callers (maintenance/tests) may persist agents
            # without graph clients. Public agent creation is validated before
            # this point and always supplies selected memory bindings.
            if self._zep is None:
                return
            raise AgentStoreError(
                "Select or create a knowledge graph before creating an agent."
            )

        if self._zep is None:
            raise AgentStoreError("Memory graph is not configured (ZEP_API_KEY).")

        resolved = []
        for binding in bindings:
            graph = get_user_graph(config.user_id, binding.graph_id)
            if graph is None:
                raise AgentStoreError(
                    f"Graph '{binding.graph_id}' was not found for this user."
                )
            try:
                graph = ensure_graph_provisioned(memory_zep=self._zep, graph=graph)
            except Exception as exc:  # noqa: BLE001 - see ``tolerant``
                if not (tolerant and str(binding.zep_user_id or "").strip()):
                    raise
                logger.warning(
                    "memory graph %s re-check failed; keeping its provisioned ids: %s",
                    binding.graph_id,
                    exc,
                )
                resolved.append(binding)
                continue
            resolved.append(
                GraphBinding(
                    graph_id=graph.graph_id,
                    priority=binding.priority,
                    zep_user_id=graph.zep_user_id,
                )
            )
        config.graphs = resolved
        config.sync_primary_graph_fields()

        self._index_profile_graph(config)
        if self._store.exists(self.user_id, config.agent_id):
            self._store.upsert(config)
        else:
            logger.warning(
                "skip graph persist for missing agent %s", config.agent_id
            )
            _invalidate_list_cache(self)

