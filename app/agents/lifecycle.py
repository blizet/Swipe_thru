"""Agent lifecycle: provision, delete, redeploy.

Keeps Blaxel sandbox bindings, trigger routes, and ingestion cache in sync
with AgentRegistry mutations. The Azure AI Foundry credential is
platform-owned and never accepted from the client.
"""
from __future__ import annotations

import logging
from typing import Any

from agents.config import (
    AgentConfig,
    GraphBinding,
    normalize_graph_bindings,
    normalize_status_value,
    normalize_trading_mode,
)
from contracts.agent.model_profiles import (
    SELECT_AGENT_MODEL_ERROR,
    model_binding_for_model,
    normalize_agent_model,
)
from fleet.ingestion_client import refresh_ingestion
from fleet.route_store import (
    TriggerSandboxRoute,
    get_route_store,
)
from fleet.manager import (
    get_sandbox_manager,
    mint_capability_token,
)
from agents.store import AgentRegistry
from triggers.store import (
    assign_triggers_to_agent,
    list_user_triggers,
    trigger_store,
)
from unified_mcp.manifest import RETIRED_TOOLS, TOOL_NAMES
from core.telemetry import incr

logger = logging.getLogger(__name__)


def _resolved_graphs_for_snapshot(config: AgentConfig) -> list[dict[str, Any]]:
    """Expand graph binds with zep_user_id so the sandbox never hits our DB."""
    # graph.identity, not graph.zep_client: the event dispatcher calls
    # config_snapshot to hydrate a wake envelope and does not ship the Zep SDK,
    # so importing the client module here fails the whole snapshot on
    # ModuleNotFoundError and the wake goes out with no config at all.
    from graph.identity import agent_graph_user_id

    config.sync_primary_graph_fields()
    out: list[dict[str, Any]] = []
    for binding in config.graphs or []:
        zep_uid = binding.zep_user_id or agent_graph_user_id(
            config.user_id, binding.graph_id
        )
        out.append(
            {
                "graph_id": binding.graph_id,
                "priority": int(binding.priority),
                "zep_user_id": zep_uid,
            }
        )
    return out


def config_snapshot(config: AgentConfig) -> dict[str, Any]:
    """Versioned mutable config delivered to the sandbox worker (no secrets).

    Carries no system prompt: the worker builds all three loop stages' system
    prompts from its own bundled ``orchestrator.loop.prompts`` module
    (planner_system / reasoner_system / decider_system), so persisting one
    here could only drift from the doctrine actually used.
    """
    from contracts.runtime.agent_snapshot import config_snapshot_from_mapping

    payload = config.to_registry_dict()
    payload["graphs"] = _resolved_graphs_for_snapshot(config)
    return config_snapshot_from_mapping(payload)


def open_positions_state_payload(config: AgentConfig) -> dict[str, Any]:
    """Load open positions and banked P&L once (provision / reseed).

    The realized totals ride along because net losses lower the capital limit
    the sandbox sizes against — without them an agent that has lost money would
    keep betting as though it had not.
    """
    payload: dict[str, Any] = {
        "agent_id": config.agent_id,
        "position_version": int(config.updated_at or 0),
    }

    # Each load is guarded separately, and a FAILED one omits its key rather
    # than defaulting. That distinction is the whole point: this payload is
    # also sent on ordinary edits (update_agent_config) and on Resume, and
    # ``worker._apply_state_payload`` rewrites the book whenever
    # ``open_positions`` is a list. An empty list is indistinguishable from
    # "genuinely flat", so a Supabase blip during a Kelly-fraction save used
    # to tell the sandbox it held nothing — after which it would neither
    # close those positions nor veto re-entering the markets it already held.
    # Omitting the key leaves the sandbox's existing book untouched.
    try:
        registry = AgentRegistry(config.user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent registry unavailable for sandbox state: %s", exc)
        return payload

    try:
        payload["open_positions"] = [
            p.to_dict()
            for p in registry.list_simulated_positions(
                agent_id=config.agent_id, status="open"
            )
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "load open positions for sandbox state failed agent=%s — leaving the "
            "sandbox book untouched: %s",
            config.agent_id,
            exc,
        )

    # Banked P&L gets its own guard for the same reason: it used to share the
    # try above, so a positions failure silently reset equity to starting
    # capital and a losing agent would size as if it had never lost.
    try:
        summary = registry.realized_summary(agent_id=config.agent_id) or {}
        payload["realized_pnl_usd"] = float(summary.get("realized_pnl_usd") or 0.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("load realized summary for sandbox state failed: %s", exc)

    return payload


def dispatcher_state_payload(config: AgentConfig) -> dict[str, Any]:
    """What the event dispatcher needs to hold in memory for one agent.

    The dispatcher reads no database on the wake path, so everything it will
    ever know about this agent has to arrive in a push like this one. That is
    the same bundle a sandbox gets at bootstrap -- config snapshot plus open
    positions -- because the dispatcher's job is now to put exactly that into
    the wake envelope.

    ``max_slots`` is the one field that is for the dispatcher alone: it is the
    admission gate, and it replaced the per-user VM quota. It is read from
    the agent row's ``max_slots`` column.

    The wallet is deliberately absent. The dispatcher is never told a CP
    balance; when an account runs dry, the control plane pauses the agent
    (``pause_agent_runtime`` from the billing path) and the ``status``
    mirrored in the config snapshot above is what stops dispatch.

    Positions are loaded best-effort and the key is **omitted** on failure
    rather than sent empty. An empty list is indistinguishable from "genuinely
    flat", and telling the dispatcher an agent holds nothing would put an empty
    book in its next envelope -- after which the sandbox would neither close
    those positions nor veto re-entering markets it already owns.
    """
    payload: dict[str, Any] = {
        "config_snapshot": config_snapshot(config),
        "config_version": int(config.updated_at or 0),
        "max_slots": int(getattr(config, "max_slots", 0) or 0),
        # The dispatcher's pause fence: derived from the agent status column.
        "agent_status": (
            "active"
            if normalize_status_value(getattr(config, "status", "Active")) == "Active"
            else normalize_status_value(getattr(config, "status", "Active")).lower()
        ),
        "agent_status_epoch": int(config.updated_at or 0),
    }
    state = open_positions_state_payload(config)
    if state.get("open_positions") is not None:
        payload["state"] = state
    return payload


def push_current_open_positions(registry: Any, *, user_id: str, agent_id: str) -> bool:
    """Snapshot the post-persist open book and push it to the event dispatcher.

    Called by the run-persist handler after it applies a wake's position
    patches, so the dispatcher's agent -> open-markets mapping moves exactly
    when the control plane's own book does — opens ride the wake-end persist,
    closes the commit-time persist the sandbox awaits before dropping its
    local row.

    The snapshot is read from the registry AFTER the patches landed; pushing
    what the sandbox believed at commit time would let this mapping say "open"
    for a market the ledger already closed. The durable outbox assigns the
    version and the dispatcher rejects a delayed older snapshot.
    """
    from fleet.position_outbox import enqueue_current_open_positions

    return enqueue_current_open_positions(registry, user_id=user_id, agent_id=agent_id)


def _dispatcher_push_required() -> bool:
    """Production has a dispatcher URL or a durable route store. Local tests have neither."""
    from fleet.ingestion_client import ingestion_base_url

    if ingestion_base_url():
        return True
    return get_route_store(require=False) is not None


def push_config_snapshot(config: AgentConfig) -> bool:
    """Config-only /state/refresh upsert: no provider route is bound."""
    return refresh_ingestion(
        {
            "action": "upsert",
            "agent_id": config.agent_id,
            "user_id": config.user_id,
            "enabled": True,
            "tool_catalog": list(config.tool_catalog or []),
            **dispatcher_state_payload(config),
        }
    )


def _wallet_exceeds_resume_min(user_id: str) -> bool:
    """Strictly more than RESUME_MIN_CP. The resume gate, read on this side."""
    try:
        from billing.service import wallet_meets_resume_min

        return bool(wallet_meets_resume_min(user_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning("resume-min wallet check failed user=%s: %s", user_id, exc)
        return False


def delete_agent_provider_strategies(user_id: str, agent_id: str) -> None:
    """DELETE this agent's NewsLiquid strategies. Best-effort, never raises.

    Pause tears every strategy down on the provider and clears the link's
    ``newsliquid_strategy_id`` so resume knows to re-create it. The row and
    its stored form stay — the database keeps the agent's triggers, config
    and open positions; only provider-side strategies and dispatcher memory
    are wiped.
    """
    from clients.newsliquid import delete_trigger
    from triggers.store import trigger_store

    try:
        store = trigger_store()
        for link in store.list_for_user(user_id):
            if str(link.agent_id or "").strip() != str(agent_id or "").strip():
                continue
            sid = link.newsliquid_strategy_id
            if sid:
                try:
                    delete_trigger(str(sid))
                except Exception as exc:  # noqa: BLE001 - best effort by contract
                    logger.warning(
                        "news liquid strategy delete failed id=%s agent=%s: %s",
                        sid,
                        agent_id,
                        exc,
                    )
            link.newsliquid_strategy_id = None
            link.enabled = False
            store.upsert(link)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "agent provider strategy teardown failed agent=%s: %s", agent_id, exc
        )


def _sync_provider_snapshot(link: Any, data: dict[str, Any] | None, enabled: bool) -> None:
    """Keep the stored NewsLiquid snapshot's ``enabled`` in step with the provider."""
    raw = dict(link.raw_config) if isinstance(link.raw_config, dict) else {}
    stored = dict(raw["newsliquid"]) if isinstance(raw.get("newsliquid"), dict) else {}
    if data:
        stored.update(data)
    stored["enabled"] = enabled
    raw["newsliquid"] = stored
    link.raw_config = raw


def _provider_auth_rejected(exc: BaseException) -> bool:
    """The provider refused our platform token (HTTP 401/403).

    That is a server credential problem, never something the agent owner did,
    and it affects every agent at once.
    """
    return getattr(exc, "status_code", None) in (401, 403)


PROVIDER_AUTH_USER_MESSAGE = (
    "The trigger provider rejected Conduence's service credentials, so your "
    "trigger restore did not finish. Your agent remains paused, but some triggers "
    "may already be enabled again. This needs a fix on the Conduence side, so please contact support."
)


def disable_agent_provider_strategies(user_id: str, agent_id: str) -> int:
    """Switch this agent's NewsLiquid strategies OFF. Best-effort, never raises.

    Pause flips NewsLiquid's own Enable Strategy switch instead of deleting, so
    the strategy keeps its id and stored form and resume is a plain re-enable.
    A strategy the provider no longer has (404) has its id cleared so resume
    re-creates it. Any other failure is logged and leaves the id in place:
    the dispatcher mapping is already gone, so a strategy that stays enabled
    fires into the void, never a live wake, and resume's enable is idempotent.

    Returns how many strategies the provider failed to disable (404 is not a
    failure), so the caller can report it. Pause still succeeds regardless.
    """
    from clients.newsliquid import NewsLiquidTriggerError, set_trigger_enabled
    from triggers.store import trigger_store

    failures = 0
    try:
        store = trigger_store()
        for link in store.list_for_user(user_id):
            if str(link.agent_id or "").strip() != str(agent_id or "").strip():
                continue
            sid = link.newsliquid_strategy_id
            if sid:
                try:
                    data = set_trigger_enabled(str(sid), False)
                    _sync_provider_snapshot(link, data, False)
                except NewsLiquidTriggerError as exc:
                    if exc.status_code == 404:
                        link.newsliquid_strategy_id = None
                    else:
                        failures += 1
                        log = logger.error if _provider_auth_rejected(exc) else logger.warning
                        log(
                            "news liquid strategy disable failed id=%s agent=%s: %s",
                            sid,
                            agent_id,
                            exc,
                        )
                except Exception as exc:  # noqa: BLE001 - best effort by contract
                    failures += 1
                    logger.warning(
                        "news liquid strategy disable failed id=%s agent=%s: %s",
                        sid,
                        agent_id,
                        exc,
                    )
            link.enabled = False
            store.upsert(link)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "agent provider strategy disable failed agent=%s: %s", agent_id, exc
        )
        failures += 1
    return failures


def restore_agent_provider_strategies(
    user_id: str, agent_id: str, trigger_ids: list[str]
) -> int:
    """Bring this agent's NewsLiquid strategies back at resume. Returns the
    number re-created (strategies that were only re-enabled are not counted).

    A link that still has a strategy id is re-enabled in place. If the provider
    no longer has it (404) or the link has no id, the strategy is re-created
    from the stored form. Raises when a wanted trigger has no stored form to
    rebuild, or when the provider rejects the enable for any other reason —
    resuming with half an agent's triggers would silently drop the rest.
    """
    from clients.newsliquid import (
        NewsLiquidTriggerError,
        create_trigger,
        set_trigger_enabled,
    )
    from triggers.store import trigger_store

    wanted = {str(t).strip() for t in trigger_ids if str(t).strip()}
    if not wanted:
        return 0
    store = trigger_store()
    recreated = 0
    for link in store.list_for_user(user_id):
        if str(link.agent_id or "").strip() != str(agent_id or "").strip():
            continue
        if str(link.trigger_id or "").strip() not in wanted:
            continue
        if link.newsliquid_strategy_id:
            try:
                data = set_trigger_enabled(str(link.newsliquid_strategy_id), True)
            except NewsLiquidTriggerError as exc:
                if exc.status_code != 404:
                    raise
                # The provider lost the strategy: fall through and re-create.
                link.newsliquid_strategy_id = None
            else:
                link.enabled = True
                _sync_provider_snapshot(link, data, True)
                store.upsert(link)
                continue
        raw = link.raw_config
        form = raw.get("form") if isinstance(raw, dict) else None
        if not isinstance(form, dict) or not form:
            raise RuntimeError(
                f"trigger {link.trigger_id} has no stored form to re-create"
            )
        data = create_trigger(form)
        try:
            sid = int(data.get("id"))
        except (TypeError, ValueError):
            raise RuntimeError(
                f"trigger {link.trigger_id} re-creation returned no id"
            ) from None
        link.newsliquid_strategy_id = sid
        link.enabled = True
        link.raw_config = {**(raw if isinstance(raw, dict) else {}), "newsliquid": data}
        store.upsert(link)
        recreated += 1
    return recreated


def reconcile_active_agent_routes(
    *,
    user_id: str,
    agent_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Re-upsert enabled trigger→sandbox routes for Active healthy agents.

    An ops recovery hook: rebuilds the ingestion mapping from
    ``enabled_triggers`` without recreating sandboxes.
    """
    registry = AgentRegistry(user_id)
    wanted = {str(a).strip() for a in (agent_ids or []) if str(a).strip()} or None
    summary: dict[str, Any] = {
        "user_id": user_id,
        "synced": [],
        "skipped": [],
        "errors": [],
        "total_routes": 0,
    }
    for config in registry.list_agents():
        if wanted is not None and config.agent_id not in wanted:
            continue
        if not config.is_active:
            summary["skipped"].append(
                {"agent_id": config.agent_id, "reason": f"status={config.status}"}
            )
            continue
        if not config.enabled_triggers:
            summary["skipped"].append(
                {"agent_id": config.agent_id, "reason": "no enabled_triggers"}
            )
            continue
        try:
            n = sync_agent_routes(
                config, enabled=True, require_ingestion_refresh=False
            )
            summary["synced"].append({"agent_id": config.agent_id, "routes": n})
            summary["total_routes"] += int(n)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "reconcile routes failed agent=%s: %s", config.agent_id, exc
            )
            summary["errors"].append(
                {"agent_id": config.agent_id, "error": str(exc)[:300]}
            )
    # Force ingestion to reload from Supabase so prune-emptied caches recover.
    refresh_ingestion({"action": "reload"})
    return summary


def sync_agent_routes(
    config: AgentConfig,
    *,
    enabled: bool | None = None,
    require_ingestion_refresh: bool = False,
) -> int:
    """Make this agent's durable trigger routes match its exact selection."""
    store = get_route_store(require=False)
    if store is None:
        return 0
    # Only an Active agent holds live routes. Pausing disables the rows and
    # drops the agent from the mapping table, so a paused agent costs no
    # fan-out and no rejected wake; Resume re-enables the same set. The
    # status gate before wake remains the authority within a generation, for
    # the window where both can disagree.
    route_enabled = (
        normalize_status_value(config.status) == "Active"
        if enabled is None
        else bool(enabled)
    )
    if not route_enabled:
        try:
            n = store.disable_agent_routes(config.user_id, config.agent_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("disable routes failed: %s", exc)
            n = 0
        refresh_ingestion({"action": "remove_agent", "agent_id": config.agent_id})
        return n

    # Source of truth for which triggers this agent wakes on is
    # ``config.enabled_triggers`` — not exclusive ``triggers.agent_id``
    # ownership. Multiple Active agents may share one provider strategy via
    # unique ``(trigger_id, agent_id)`` route rows.
    selected = {str(s).strip() for s in (config.enabled_triggers or []) if str(s).strip()}
    links = {
        str(link.trigger_id or "").strip(): link
        for link in list_user_triggers(config.user_id)
        if str(link.trigger_id or "").strip()
    }
    missing = sorted(selected - set(links))
    without_provider = sorted(
        trigger_id
        for trigger_id in selected
        if not getattr(links[trigger_id], "newsliquid_strategy_id", None)
    )
    if missing or without_provider:
        problems: list[str] = []
        if missing:
            problems.append("unknown trigger IDs: " + ", ".join(missing))
        if without_provider:
            problems.append(
                "triggers missing provider strategy IDs: " + ", ".join(without_provider)
            )
        raise RuntimeError("; ".join(problems))

    routes: list[dict[str, Any]] = []
    for trigger_id in sorted(selected):
        link = links[trigger_id]
        link_active = bool(getattr(link, "is_active", link.enabled))
        routes.append(
            {
                "trigger_id": trigger_id,
                "provider_strategy_id": int(link.newsliquid_strategy_id),
                "enabled": bool(link_active) and route_enabled,
            }
        )

    if hasattr(store, "reconcile_agent_trigger_routes"):
        count = store.reconcile_agent_trigger_routes(
            user_id=config.user_id,
            agent_id=config.agent_id,
            routes=routes,
        )
    else:
        # Compatibility only. The deployed Supabase store uses the transaction
        # above; an older local fake remains correct but briefly conservative.
        store.disable_agent_routes(config.user_id, config.agent_id)
        count = 0
        for route_data in routes:
            store.upsert_route(
                user_id=config.user_id,
                agent_id=config.agent_id,
                trigger_id=route_data["trigger_id"],
                provider_strategy_id=route_data["provider_strategy_id"],
                enabled=route_data["enabled"],
            )
            count += 1

    if count != len(routes):
        raise RuntimeError(
            "route reconciliation wrote an unexpected number of routes: "
            f"expected {len(routes)}, got {count}"
        )
    persisted: list[TriggerSandboxRoute] = []
    if hasattr(store, "list_agent_routes"):
        persisted = list(store.list_agent_routes(config.user_id, config.agent_id))
        expected_rows = {
            (
                row["trigger_id"],
                int(row["provider_strategy_id"]),
                bool(row["enabled"]),
            )
            for row in routes
        }
        actual_rows = {
            (row.trigger_id, int(row.provider_strategy_id), bool(row.enabled))
            for row in persisted
        }
        if actual_rows != expected_rows:
            raise RuntimeError(
                "route reconciliation verification failed: "
                f"expected {len(expected_rows)}, got {len(actual_rows)}"
            )

    # Push this agent's rows into the hot mapping table, one memory-only
    # "upsert" each. A full "reload" would rebuild every tenant's map inside a
    # 10s HTTP budget and cost one query per distinct provider id
    # platform-wide; ingestion's own reconcile loop already does that on every
    # replica. The *persisted* rows are what gets pushed, because the mapping
    # table rejects an entry whose ``route_version`` is older than the one it
    # holds — a hand-built payload without that version is silently dropped.
    failures: list[str] = []
    for row in persisted or [
        TriggerSandboxRoute(
            user_id=config.user_id,
            agent_id=config.agent_id,
            trigger_id=str(route_data["trigger_id"]),
            provider_strategy_id=int(route_data["provider_strategy_id"]),
            enabled=bool(route_data["enabled"]),
        )
        for route_data in routes
    ]:
        if not refresh_ingestion(
            {
                **row.to_cache_entry(),
                "action": "upsert",
                "tool_catalog": list(config.tool_catalog or []),
                **dispatcher_state_payload(config),
            }
        ):
            failures.append(str(row.provider_strategy_id))
    if require_ingestion_refresh and failures:
        raise RuntimeError(
            "trigger-ingestion route push failed for provider trigger IDs: "
            + ", ".join(failures)
        )
    return count


async def pause_agent_runtime(
    registry: AgentRegistry,
    config: AgentConfig,
    *,
    reason: str = "user_pause",
) -> tuple[AgentConfig, str | None, bool]:
    """Persist status=Paused, disable routes, then finalize.

    The pooled runtime performs no separate lifecycle gating: a completed
    pause means exactly "the dispatcher will not place another event". The
    durable status write closes both the claim RPC's gate and the
    dispatcher's memory gate; route teardown removes the agent from the
    mapping table. Envelopes a pool node already dequeued may still run to
    completion; the guarantee is no new starts.
    """
    # Close the dispatcher's fence before anything slower runs. The claim RPC
    # re-reads ``agent_registry.status`` on every wake too, so once the
    # durable write lands there is no path that admits a new event.
    refresh_ingestion(
        {
            "action": "agent_status",
            "agent_id": config.agent_id,
            "agent_status": "paused",
        }
    )

    config.status = "Paused"
    config.pause_reason = str(reason or "")
    config.paused_from_status = str(
        getattr(config, "paused_from_status", "") or ""
    )
    try:
        registry.update(config)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "pause status persist failed agent=%s: %s", config.agent_id, exc
        )
        return config, f"could not pause agent: {exc}", False

    # Take the agent out of the mapping table instead of leaving live routes
    # that every event would fan out to and every wake would then reject. The
    # rows stay in Supabase disabled, so Resume re-enables the same set.
    try:
        sync_agent_routes(config, enabled=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "pause route teardown failed agent=%s: %s", config.agent_id, exc
        )
        refresh_ingestion({"action": "remove_agent", "agent_id": config.agent_id})
    # Switch the provider-side strategies off too (NewsLiquid's own disable;
    # the strategy and its id are kept). The dispatcher mapping is already gone
    # from the teardown above, so a disable that fails merely leaves a strategy
    # that fires into the void — never a live wake. Best-effort: resume
    # re-enables the same strategies.
    disable_failures = disable_agent_provider_strategies(config.user_id, config.agent_id)
    if disable_failures:
        # Pause itself stands (the dispatcher mapping is gone, so nothing wakes),
        # but a strategy left enabled at the provider must be visible to ops.
        incr("agent_pause_provider_disable_failed")
    incr("agent_pause_transitions")
    return config, None, True


async def resume_agent_runtime(
    registry: AgentRegistry,
    config: AgentConfig,
) -> tuple[AgentConfig, str | None, bool]:
    """Gate on CP, re-enable the provider triggers, then resync like a fresh agent.

    Resume is the user's call and behaves like a new agent creation on the
    dispatch side: the wallet must hold strictly more than 100 CP, every
    NewsLiquid strategy switched off at pause is re-enabled (re-created from
    the stored form only if the provider lost it), and the trigger->agent
    mapping and config are pushed into the dispatcher's memory fresh.
    """
    if not _wallet_exceeds_resume_min(config.user_id):
        incr("agent_resume_insufficient_cp")
        return (
            config,
            "More than 100 CP is required in the wallet to resume an agent. "
            "Top up CP from Billing & Usage.",
            False,
        )

    try:
        restore_agent_provider_strategies(
            config.user_id, config.agent_id, list(config.enabled_triggers or [])
        )
    except Exception as exc:  # noqa: BLE001
        if _provider_auth_rejected(exc):
            logger.error(
                "resume trigger restore rejected by provider auth agent=%s: %s",
                config.agent_id,
                exc,
            )
            incr("agent_resume_provider_auth_rejected")
            return config, PROVIDER_AUTH_USER_MESSAGE, False
        logger.warning("resume trigger restore failed agent=%s: %s", config.agent_id, exc)
        return config, f"could not restore triggers: {exc}", False

    # Status-only Resume: a single durable write reopens the claim gate. The
    # config/state POST has no sandbox to synchronize with any more — the
    # next wake reads the current config fresh from the version it carries.
    config.status = "Active"
    config.pause_reason = ""
    try:
        registry.update(config)
    except Exception as exc:  # noqa: BLE001
        logger.warning("resume status persist failed agent=%s: %s", config.agent_id, exc)
        return config, f"could not resume agent: {exc}", False

    # Pause removed this agent from the mapping table, so the restore is not
    # optional bookkeeping: without it the agent is dispatchable in the
    # control plane and unreachable from ingestion. Report the failure — the
    # status write stands, but delivery does not resume until a retry.
    try:
        restored = sync_agent_routes(
            config,
            enabled=True,
            require_ingestion_refresh=_dispatcher_push_required(),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("resume route sync failed agent=%s: %s", config.agent_id, exc)
        incr("agent_resume_route_restore_failed")
        return (
            config,
            f"agent resumed but trigger delivery is not restored yet: {exc}",
            False,
        )
    if restored <= 0 and config.enabled_triggers:
        incr("agent_resume_route_restore_failed")
        return (
            config,
            "agent resumed but no trigger routes were restored; retry Resume",
            False,
        )
    incr("agent_resume_transitions")
    return config, None, True


def sync_trigger_route(
    *,
    user_id: str,
    trigger_id: str,
    agent_id: str,
    provider_strategy_id: int | None,
    enabled: bool,
    tool_catalog: list[str] | None = None,
) -> None:
    """Maintain one trigger route after trigger CRUD / assignment.

    Multi-agent safe: disabling/removing one agent never wipes sibling agents
    that share the same ``provider_strategy_id``. Empty ``agent_id`` means the
    trigger itself was deleted or globally deactivated — then drop the whole
    provider from the ingestion cache.
    """
    store = get_route_store(require=False)
    if store is None:
        return
    if not provider_strategy_id:
        return
    if not agent_id:
        # Trigger deleted / globally inactive — clear provider from hot cache.
        # Per-agent DB routes are disabled by the caller or reconcile.
        refresh_ingestion(
            {
                "action": "remove_provider",
                "provider_strategy_id": int(provider_strategy_id),
            }
        )
        return

    tools = list(tool_catalog) if tool_catalog is not None else None
    if tools is None:
        # Control-plane sync path: never wipe cache tools to [] when omitted.
        try:
            hydrated = store.list_tool_catalog_by_agent_ids([agent_id])
            tools = list(hydrated.get(agent_id) or [])
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "load tool allowlist for trigger route sync failed agent=%s: %s",
                agent_id,
                exc,
            )
            tools = []
    try:
        route = store.upsert_route(
            user_id=user_id,
            agent_id=agent_id,
            trigger_id=trigger_id,
            provider_strategy_id=int(provider_strategy_id),
            enabled=bool(enabled),
        )
        # put() drops the agent when enabled=False — siblings sharing the
        # provider stay in the mapping table.
        refresh_ingestion(
            {
                **route.to_cache_entry(),
                "action": "upsert",
                "provider_strategy_id": route.provider_strategy_id,
                "enabled": bool(enabled),
                "tool_catalog": tools,
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("trigger route upsert failed: %s", exc)


def mark_agent_provisioning(registry: AgentRegistry, config: AgentConfig) -> AgentConfig:
    """Persist Testing before synchronous provisioning starts.

    Every agent is pooled: it owns no VM, ever, so no name is stamped and no
    runtime binding row is written here.
    """
    config.status = "Testing"
    registry.update(config, mirror=False)
    return config


async def provision_agent_runtime(
    registry: AgentRegistry,
    config: AgentConfig,
) -> tuple[AgentConfig, str | None]:
    """Mirror the LLM binding, assign triggers, then publish routes.

    Every agent is pooled: there is no VM to create or health-check, so
    provisioning is the durable agent row plus its exact route set, pushed
    into the dispatcher's memory before the agent becomes Active.
    """
    manager = get_sandbox_manager()
    result = await manager.provision(
        config,
        llm_provider=config.llm_provider,
        model=config.model,
    )
    if result.error or result.model is None:
        # Model mirror failed: persist a safe partial deployment without
        # enabling its trigger routes.
        provision_error = result.error or "model binding was not created"
        latest = registry.get(config.agent_id)
        billing_paused = bool(
            latest is not None and getattr(latest, "billing_paused", False)
        )
        config.status = "Paused" if billing_paused else "Testing"
        config.billing_paused = billing_paused
        store = get_route_store(require=False)
        if store is not None:
            try:
                store.disable_agent_routes(config.user_id, config.agent_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("persist unhealthy deployment state failed: %s", exc)
        refresh_ingestion({"action": "remove_agent", "agent_id": config.agent_id})
        try:
            registry.update(config, mirror=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist unhealthy agent state failed: %s", exc)
        try:
            from billing.service import settle_first_wake

            settle_first_wake(
                user_id=config.user_id, agent_id=config.agent_id, success=False
            )
        except Exception:  # noqa: BLE001
            pass
        return config, provision_error

    async def stop_if_billing_paused() -> bool:
        """Keep a concurrently billing-paused provision from becoming Active."""
        latest = registry.get(config.agent_id)
        if latest is None or not bool(getattr(latest, "billing_paused", False)):
            return False
        config.status = "Paused"
        config.billing_paused = True
        if not str(getattr(config, "pause_reason", "") or ""):
            config.pause_reason = "low_cp"
        try:
            registry.update(config, mirror=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist billing-paused provision failed: %s", exc)
        try:
            sync_agent_routes(config)
        except Exception as exc:  # noqa: BLE001
            logger.warning("disable routes for billing-paused provision failed: %s", exc)
        return True

    if await stop_if_billing_paused():
        return config, None

    # Testing config-only push: a real snapshot, no provider route.
    if not push_config_snapshot(config) and _dispatcher_push_required():
        return await _mark_provision_unhealthy(
            registry, config, "testing config push was not accepted"
        )

    if config.enabled_triggers:
        try:
            assign_triggers_to_agent(
                user_id=registry.user_id,
                agent_id=config.agent_id,
                trigger_ids=config.enabled_triggers,
            )
        except Exception as exc:  # noqa: BLE001
            return await _mark_provision_unhealthy(
                registry,
                config,
                f"trigger assignment failed: {exc}",
            )

    if await stop_if_billing_paused():
        return config, None

    config.status = "Active"
    try:
        registry.update(config, mirror=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("persist provisioned agent failed: %s", exc)
        return await _mark_provision_unhealthy(
            registry, config, f"persist Active failed: {exc}"
        )

    try:
        if config.enabled_triggers:
            synced = sync_agent_routes(
                config, enabled=True, require_ingestion_refresh=True
            )
            if synced <= 0:
                return await _mark_provision_unhealthy(
                    registry,
                    config,
                    "route sync wrote 0 routes for enabled_triggers="
                    + ",".join(str(t) for t in config.enabled_triggers),
                )
        elif _dispatcher_push_required() and not push_config_snapshot(config):
            return await _mark_provision_unhealthy(
                registry, config, "active config push was not accepted"
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("route sync failed after provision: %s", exc)
        return await _mark_provision_unhealthy(
            registry, config, f"route sync failed after provision: {exc}"
        )

    try:
        refresh_ingestion(
            {
                "action": "agent_status",
                "agent_id": config.agent_id,
                "agent_status": "active",
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "post-Active agent_status push failed agent=%s: %s",
            config.agent_id,
            exc,
        )

    try:
        from billing.service import settle_first_wake

        settle_first_wake(
            user_id=config.user_id, agent_id=config.agent_id, success=True
        )
    except Exception:  # noqa: BLE001
        pass
    return config, None


async def _mark_provision_unhealthy(
    registry: AgentRegistry,
    config: AgentConfig,
    message: str,
) -> tuple[AgentConfig, str]:
    """Persist a safe partial deployment without enabling its trigger routes."""
    latest = registry.get(config.agent_id)
    billing_paused = bool(
        latest is not None and getattr(latest, "billing_paused", False)
    )
    config.status = "Paused" if billing_paused else "Testing"
    config.billing_paused = billing_paused
    store = get_route_store(require=False)
    if store is not None:
        try:
            store.disable_agent_routes(config.user_id, config.agent_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist unhealthy deployment state failed: %s", exc)
    refresh_ingestion({"action": "remove_agent", "agent_id": config.agent_id})
    try:
        registry.update(config, mirror=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("persist unhealthy agent state failed: %s", exc)
    try:
        from billing.service import settle_first_wake

        settle_first_wake(
            user_id=config.user_id, agent_id=config.agent_id, success=False
        )
    except Exception:  # noqa: BLE001
        pass
    return config, message


async def update_agent_config(
    registry: AgentRegistry,
    config: AgentConfig,
    patch: dict[str, Any],
) -> tuple[AgentConfig, str | None, bool]:
    """Apply non-secret PATCH fields and re-publish routes on selection changes."""
    trigger_selection_changed = False
    if "name" in patch and str(patch["name"] or "").strip():
        from agents.config import normalize_agent_name

        config.name = normalize_agent_name(str(patch["name"]))
    if "user_prompt" in patch:
        user_prompt = str(patch.get("user_prompt") or "").strip()
        if not user_prompt:
            return config, "User prompt is required.", False
        config.user_prompt = user_prompt
    if "role" in patch:
        config.role = str(patch.get("role") or config.role).strip() or config.role
    if "threshold" in patch:
        raw = patch.get("threshold")
        if raw in (None, ""):
            config.threshold = None
        else:
            try:
                config.threshold = float(raw)
            except (TypeError, ValueError):
                return config, "invalid threshold", False
    if "max_slots" in patch:
        # The dispatcher's admission gate reads this from memory. A clamp here
        # (1..64, garbage -> default) rather than an error: a save that fails
        # on a lousy number would leave the editor stuck, and the clamp is the
        # same one create applies, so the stored value is always sane.
        from agents.config import normalize_max_slots

        config.max_slots = normalize_max_slots(patch.get("max_slots"))
    if "status" in patch and str(patch["status"] or "").strip():
        config.status = normalize_status_value(str(patch["status"]))
        if config.status == "Paused":
            current_reason = str(getattr(config, "pause_reason", "") or "")
            if current_reason != "low_cp":
                config.pause_reason = "user"
        elif config.status == "Active":
            config.pause_reason = ""
            config.billing_paused = False
            if hasattr(config, "paused_from_status"):
                config.paused_from_status = ""
    if "trading_mode" in patch:
        mode = normalize_trading_mode(str(patch.get("trading_mode")))
        if mode == "live" and normalize_trading_mode(config.trading_mode) != "live":
            if not bool(patch.get("confirmed")):
                return (
                    config,
                    "Live mode places real CLOB orders. Confirm before switching.",
                    False,
                )
            # The wallet is created beforehand, never here: switching to live
            # only attaches the owner's existing wallet and checks its funds.
            wallet = registry.load_user_wallet() or {}
            wallet_address = str(wallet.get("wallet_address") or "").strip()
            if not wallet_address:
                return (
                    config,
                    "Create your trading wallet before switching to live mode.",
                    False,
                )
            # The shared wallet must be able to back every live agent at once,
            # and the balance must actually be readable first — the switch
            # fails closed rather than going live against an unknown balance.
            from trading.allocation import (
                AllocationError,
                assert_allocation_fits_balance,
            )
            from trading.wallet_balance import live_capital_usd

            try:
                balance = await live_capital_usd(wallet)
            except Exception:  # noqa: BLE001
                return (
                    config,
                    "Could not verify your wallet's balance. Retry the switch "
                    "in a moment.",
                    False,
                )
            try:
                assert_allocation_fits_balance(
                    registry, config, balance_usd=balance
                )
            except AllocationError as exc:
                return config, str(exc), False
        config.trading_mode = mode
    if "trading_paused" in patch:
        config.trading_paused = bool(patch.get("trading_paused"))
    if "scoring_policy" in patch:
        from agents.scoring import policy_from_user_input

        policy, policy_error = policy_from_user_input(patch.get("scoring_policy"))
        if policy_error:
            return config, policy_error, False
        assert policy is not None
        config.scoring_policy = policy
    if "tool_catalog" in patch:
        tools = patch.get("tool_catalog")
        if isinstance(tools, list):
            selected = [
                str(tool).strip()
                for tool in tools
                if str(tool).strip() and str(tool).strip() not in RETIRED_TOOLS
            ]
            if "find_markets" not in selected:
                selected = ["find_markets", *selected]
            unknown_tools = sorted(set(selected) - set(TOOL_NAMES))
            if unknown_tools:
                return config, f"unknown tools: {', '.join(unknown_tools)}", False
            if "find_markets" not in selected:
                return config, "tool_catalog must include find_markets", False
            config.tool_catalog = list(dict.fromkeys(selected))
    if "enabled_triggers" in patch:
        strats = patch.get("enabled_triggers")
        if isinstance(strats, list):
            config.enabled_triggers = [str(s).strip() for s in strats if str(s).strip()]
            trigger_selection_changed = True

    if "memory_scope_hops" in patch:
        from contracts.agent.config import normalize_memory_scope_hops

        config.memory_scope_hops = normalize_memory_scope_hops(patch.get("memory_scope_hops"))

    if "memory_temperature" in patch:
        from contracts.agent.config import normalize_memory_temperature

        config.memory_temperature = normalize_memory_temperature(patch.get("memory_temperature"))

    if "reasoning_guard" in patch:
        from contracts.agent.config import normalize_reasoning_guard

        config.reasoning_guard = normalize_reasoning_guard(patch.get("reasoning_guard"))

    if "graphs" in patch or "graph_id" in patch or "user_graph_priority" in patch:
        from graph.store import (
            ensure_graph_provisioned,
            get_user_graph,
        )

        if "user_graph_priority" in patch:
            raw_ugp = patch.get("user_graph_priority")
            if raw_ugp in (None, "", False):
                config.user_graph_priority = None
            else:
                try:
                    config.user_graph_priority = int(raw_ugp)
                except (TypeError, ValueError):
                    return config, "invalid user_graph_priority", False

        if "graphs" in patch or "graph_id" in patch:
            if "graphs" in patch:
                bindings = normalize_graph_bindings(patch.get("graphs"))
            else:
                new_gid = str(patch.get("graph_id") or "").strip()
                if not new_gid:
                    return config, "graph_id cannot be empty; create or select a graph.", False
                bindings = [GraphBinding(graph_id=new_gid, priority=1)]
            if not bindings:
                return config, "at least one graph is required", False
            resolved: list[GraphBinding] = []
            for binding in bindings:
                graph = get_user_graph(registry.user_id, binding.graph_id)
                if graph is None:
                    return config, f"Graph '{binding.graph_id}' was not found.", False
                if registry._zep is not None:
                    graph = ensure_graph_provisioned(
                        memory_zep=registry._zep, graph=graph
                    )
                resolved.append(
                    GraphBinding(
                        graph_id=graph.graph_id,
                        priority=binding.priority,
                        zep_user_id=graph.zep_user_id,
                    )
                )
            config.graphs = resolved
            config.sync_primary_graph_fields()

    model_changed = False
    if "model" in patch:
        model = normalize_agent_model(patch.get("model"))
        if not model:
            return config, SELECT_AGENT_MODEL_ERROR, False
        binding = model_binding_for_model(model)
        assert binding is not None
        model_changed = model != config.model
        config.llm_provider = binding.provider
        config.model = binding.model
    # After the model: a level the (new) model does not offer runs as default.
    if "reasoning_effort" in patch or "model" in patch:
        from contracts.agent.model_profiles import effective_reasoning_effort

        requested = (
            patch.get("reasoning_effort")
            if "reasoning_effort" in patch
            else config.reasoning_effort
        )
        config.reasoning_effort = effective_reasoning_effort(config.model, requested)
    if "llm_complexity" in patch or "llm_provider" in patch:
        return (
            config,
            "Select one approved model; provider and loop-state routing are managed by Conduence.",
            False,
        )

    from agents.schema import validate_agent_config_complete

    issues = validate_agent_config_complete(config)
    if issues:
        return config, f"Incomplete agent config: {', '.join(issues)}", False

    config.refresh_derived_fields()
    registry.update(config, mirror=True)

    if str(getattr(config, "status", "") or "") == "Active" and "status" in patch:
        # Every agent is pooled and owns no VM, so there is no "is it live"
        # to gate on -- re-running the provision sequence on every transition
        # into Active is cheap and idempotent.
        config, err = await provision_agent_runtime(registry, config)
        return config, err, err is None

    try:
        if trigger_selection_changed:
            assign_triggers_to_agent(
                user_id=registry.user_id,
                agent_id=config.agent_id,
                trigger_ids=config.enabled_triggers,
            )
        sync_agent_routes(
            config,
            require_ingestion_refresh=True,
        )
    except Exception as exc:  # noqa: BLE001
        return (
            config,
            "Configuration was saved, but trigger delivery could not be "
            f"reconciled. Retry the save: {exc}",
            False,
        )

    # The selected model is used for every loop state; publish its durable
    # binding so every downstream reader sees the model the user selected.
    if model_changed:
        store = get_route_store(require=False)
        if store is not None:
            try:
                from fleet.route_store import AgentModelBinding

                # Build the binding; do not read one first. upsert_model_binding
                # patches only llm_provider/model, and get_model_binding returns
                # None when both columns are empty — which is exactly the state
                # a failed provision-time PATCH leaves behind. Reading first and
                # skipping on None made that state permanent: the one path that
                # could repair the row declined to, on every later save.
                store.upsert_model_binding(
                    AgentModelBinding(
                        user_id=config.user_id,
                        agent_id=config.agent_id,
                        llm_provider=config.llm_provider,
                        model=config.model,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                # Not swallowed. This PATCH is how the model the user just
                # chose reaches every reader of the promoted columns, and the
                # CHECK constraint rejecting a valid provider is exactly how
                # rows ended up naming a model their agent had not used since
                # creation.
                logger.warning("model binding update failed: %s", exc)
                return (
                    config,
                    "Model saved, but the agent record could not be "
                    f"updated: {exc}",
                    True,
                )

    return config, None, True


async def delete_agent(registry: AgentRegistry, config: AgentConfig) -> None:
    store = get_route_store(require=False)
    if store is not None:
        # Delete, not disable. A disabled row still names this agent, so the
        # next reconcile of any *other* agent has to reason about it, and the
        # agent_registry row it points at is about to stop existing. Nothing
        # resumes a deleted agent, so there is no set to preserve.
        try:
            store.delete_routes_for_agent(config.user_id, config.agent_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("delete routes on delete: %s", exc)
            try:
                store.disable_agent_routes(config.user_id, config.agent_id)
            except Exception as exc2:  # noqa: BLE001
                logger.warning("disable routes on delete fallback: %s", exc2)
    refresh_ingestion({"action": "remove_agent", "agent_id": config.agent_id})

    # Unlink triggers
    try:
        sstore = trigger_store()
        for link in list_user_triggers(config.user_id):
            if link.agent_id == config.agent_id:
                link.agent_id = ""
                sstore.upsert(link)
    except Exception as exc:  # noqa: BLE001
        logger.warning("unlink triggers failed: %s", exc)

    try:
        registry._store.delete_open_markets_for_agent(config.user_id, config.agent_id)  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        logger.warning("delete open markets failed: %s", exc)

    registry.delete(config.agent_id)

    if store is not None:
        try:
            store.delete_model_binding(config.user_id, config.agent_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("delete model binding failed: %s", exc)


async def redeploy_agent(
    registry: AgentRegistry,
    config: AgentConfig,
) -> tuple[AgentConfig, str | None]:
    """Re-activate an agent (e.g. out of a low-CP pause). Every agent is
    pooled -- there is no VM to replace, only routes and status to restore."""
    config.status = "Active"
    registry.update(config, mirror=True)
    sync_agent_routes(
        config, enabled=True, require_ingestion_refresh=_dispatcher_push_required()
    )
    return config, None
