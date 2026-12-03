"""Agent lifecycle, chat, rules, graph, state, runs, decisions, events.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

from fastapi import APIRouter
from agents.access import require_agent_access

from api.deps import (
    AgentRegistry,
    Any,
    AuthedUser,
    Depends,
    JSONResponse,
    Request,
    StreamingResponse,
    _check_live_funding,
    apply_trading_mode_change,
    asyncio,
    build_open_markets_view,
    config_status,
    deploy_agent,
    deploy_form_schema,
    distill_memory_text,
    get_current_user,
    get_session,
    json,
    list_user_triggers,
    logger,
    save_shape_message_to_zep,
    settings,
    zep,
)

# The tool library is browsable before sign-in. Every other agent route stays
# behind approval; those handlers live on ``_gated`` and are mounted at the
# bottom of this module so ``/api/agents/schema`` is matched first.
router = APIRouter()
_gated = APIRouter(dependencies=[Depends(require_agent_access)])

@_gated.get("/api/agents")
def agents_list(user: AuthedUser = Depends(get_current_user)):
    """The caller's orchestrator agents and what they monitor."""
    if not config_status.ready or zep is None:
        return JSONResponse({"agents": [], "error": "not configured"}, status_code=503)
    try:
        registry = AgentRegistry(user.user_id, zep=zep)
        return JSONResponse(
            {"agents": [a.to_api_dict() for a in registry.list_agents()]}
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"agents": [], "error": str(exc)}, status_code=502)


@_gated.get("/api/agents/open-markets")
async def agents_open_markets(
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Open / settled / rejected markets grouped by orchestrator agent.

    Response markets are enriched with live Predexon quotes for UI display
    only — marks are never persisted from this path.
    """
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    live_param = str(request.query_params.get("live") or "1").strip().lower()
    want_live = live_param not in {"0", "false", "no", "off"}
    try:
        def _build():
            registry = AgentRegistry(user.user_id, zep=zep)
            return build_open_markets_view(registry, zep)

        # Reconcile first, then build once: building before and after the
        # reconcile doubled every per-agent read for a view that is only ever
        # returned from the second build.
        live_error = False
        try:
            from agents.wallet_reconcile import reconcile_registry

            await reconcile_registry(AgentRegistry(user.user_id, zep=zep))
        except Exception as exc:  # noqa: BLE001
            logger.warning("wallet reconcile on open-markets failed: %s", exc)
        by_agent = await asyncio.to_thread(_build)
        if want_live:
            from agents.live_marks import enrich_open_markets_live

            by_agent, live_error = await enrich_open_markets_live(by_agent)
        return JSONResponse(
            {
                "action": "agents_open_markets",
                "open_markets_by_agent": by_agent,
                "total_open_markets": sum(
                    len(row.get("markets") or []) for row in by_agent
                ),
                "total_rejected_markets": sum(
                    len(row.get("rejected_markets") or []) for row in by_agent
                ),
                "live_error": live_error,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": str(exc)}, status_code=502)








@router.get("/api/agents/schema")
def agents_schema():
    """Tool catalog and deploy fields. Public so the library can be browsed signed out."""
    return JSONResponse(deploy_form_schema())


def _require_user_wallet(registry: Any) -> str | None:
    """Refuse a live switch until the owner has a Deposit Wallet address.

    Returns an operator-readable reason, or ``None`` when the wallet is ready.
    Nothing is copied onto the agent: one wallet is provisioned per user and
    the control plane is the only thing that ever signs with it, so every
    reader resolves ``user_profiles`` directly rather than trusting a mirror
    that can go stale against the wallet an order is actually signed with.
    """
    wallet = registry.load_user_wallet() or {}
    if not str(wallet.get("wallet_address") or "").strip():
        return "The trading wallet has no Deposit Wallet address yet."
    return None


async def _require_wallet_or_demote(registry: Any, config: Any) -> JSONResponse | None:
    """Confirm the owner's trading wallet exists before a fresh agent goes live.

    Live creation requires the wallet to pre-exist and cover the requested
    capital (``_check_live_funding`` ran before the row existed), so there is
    nothing to provision here. If it is somehow absent the agent is demoted to
    paper rather than left in a state where every wake tries to trade and the
    control plane refuses to sign.
    """
    error = _require_user_wallet(registry)
    if error is not None:
        logger.error(
            "live wallet check failed agent_id=%s: %s", config.agent_id, error
        )
        try:
            config.trading_mode = "paper"
            registry.update(config)
        except Exception as demote_exc:  # noqa: BLE001
            logger.error("could not demote agent to paper: %s", demote_exc)
        return JSONResponse(
            {
                "error": (
                    f"Could not confirm your trading wallet; the agent was created "
                    f"in paper mode. Switch it to live to retry. ({error})"
                )
            },
            status_code=502,
        )
    return None


@_gated.post("/api/agents")
async def agents_deploy(request: Request, user: AuthedUser = Depends(get_current_user)):
    """Persist one orchestrator agent, then provision Blaxel asynchronously."""
    if not config_status.ready or zep is None:
        return JSONResponse(
            {"error": "Memory graphs must be configured (ZEP_API_KEY)."},
            status_code=503,
        )
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    # There is no user-supplied wallet path: the owner's single trading wallet
    # is created explicitly (POST /api/user/wallet) and must already cover the
    # starting capital before an agent can be created live or switched to live.
    if any(k in body for k in ("private_key", "wallet_address")):
        return JSONResponse(
            {
                "error": (
                    "Wallets are generated by Conduence, not supplied. "
                    "private_key/wallet_address cannot be set on create."
                )
            },
            status_code=400,
        )

    from storage.user_profile_store import ensure_user_profile
    from agents.lifecycle import (
        mark_agent_provisioning,
        provision_agent_runtime,
    )

    ensure_user_profile(user)
    from billing.service import can_run_agent

    # Billing applies to the creation boundary. Chat, library, Brainstorm, and
    # Shape stay reachable; paid calls are rejected separately when CP is gone.
    # The floor itself is not flag-gated — see can_run_agent.
    if not await asyncio.to_thread(can_run_agent, user.user_id):
        return JSONResponse(
            {
                "error": "At least 10 CP is required to create an agent. Top up CP from Billing & Usage (minimum $5).",
                "action": "cp_topup_required",
            },
            status_code=402,
        )
    registry = AgentRegistry(user.user_id, zep=zep)

    # Live creation: validate everything before a row exists, so a rejected
    # attempt leaves nothing behind. There is no wallet address or private key
    # to accept here — the wallet is user-scoped and must already exist and
    # cover the requested starting capital (see _check_live_funding).
    from agents.config import normalize_trading_mode

    live_confirmed = bool(body.pop("confirmed", False))
    wants_live = normalize_trading_mode(body.get("trading_mode")) == "live"
    if wants_live and not live_confirmed:
        return JSONResponse(
            {
                "error": (
                    "Live mode places real CLOB orders. Confirm before creating "
                    "a live agent."
                ),
                "code": "live_confirmation_required",
            },
            status_code=409,
        )

    if wants_live:
        from agents.scoring import policy_from_user_input

        # Strict parse before the funding check: a missing starting capital
        # must be a 400, not a funding check against a default nobody chose.
        policy, policy_error = policy_from_user_input(body.get("scoring_policy"))
        if policy_error:
            return JSONResponse({"error": policy_error}, status_code=400)
        assert policy is not None
        funding = await _check_live_funding(
            registry,
            requested_usd=policy.starting_capital_usd,
        )
        if funding is not None:
            return funding

    config, error = deploy_agent(registry, body)
    if error:
        return JSONResponse({"error": error}, status_code=400)
    assert config is not None

    if wants_live:
        attached = await _require_wallet_or_demote(registry, config)
        if attached is not None:
            return attached

    from billing.cp_wallet import InsufficientCpError
    from billing.service import persist_agent_paused_low_cp, reserve_first_wake

    try:
        await asyncio.to_thread(
            reserve_first_wake, user_id=user.user_id, agent_id=config.agent_id
        )
    except InsufficientCpError:
        persist_agent_paused_low_cp(config, registry)
        return JSONResponse(
            {
                "error": "At least 10 CP is required to create an agent. Top up CP from Billing & Usage (minimum $5).",
                "action": "cp_topup_required",
                "agent": config.to_api_dict(),
            },
            status_code=402,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("first-wake reserve failed agent=%s: %s", config.agent_id, exc)

    try:
        config = mark_agent_provisioning(registry, config)
        config, provision_error = await provision_agent_runtime(registry, config)
    except Exception as exc:  # noqa: BLE001
        logger.exception("agent provision crashed agent=%s", config.agent_id)
        try:
            from billing.service import settle_first_wake

            settle_first_wake(
                user_id=user.user_id, agent_id=config.agent_id, success=False
            )
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse(
            {"error": f"Agent provisioning failed: {exc}"}, status_code=502
        )

    if provision_error:
        return JSONResponse(
            {
                "error": f"Agent was not deployed: {provision_error}",
                "agent": config.to_api_dict(),
            },
            status_code=502,
        )
    mode_label = (
        "paper (simulated)"
        if normalize_trading_mode(config.trading_mode) == "paper"
        else "live (real CLOB orders)"
    )
    reply = (
        f"{config.name} is deployed in {mode_label} mode"
        + (f" with prompt: {config.user_prompt}." if config.user_prompt else ".")
        + f" Link an Active trigger to {config.name} so trigger events can wake it."
    )
    agent_payload = config.to_api_dict()
    try:
        agent_payload["has_trading_wallet"] = registry.has_user_wallet()
    except Exception:  # noqa: BLE001
        agent_payload["has_trading_wallet"] = False
    return JSONResponse(
        {
            "action": "agent_deployed",
            "reply": reply,
            "agent": agent_payload,
        }
    )


@_gated.get("/api/agents/{agent_id}")
async def agents_get(agent_id: str, user: AuthedUser = Depends(get_current_user)):
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    registry = AgentRegistry(user.user_id, zep=zep)
    config = registry.get(agent_id)
    if config is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)
    payload = config.to_api_dict()
    try:
        payload["has_trading_wallet"] = registry.has_user_wallet()
    except Exception:  # noqa: BLE001
        payload["has_trading_wallet"] = False
    from fleet.route_store import get_route_store

    store = get_route_store(require=False)
    if store is not None:
        try:
            model_b = store.get_model_binding(user.user_id, agent_id)
            if model_b is not None:
                payload["model_binding"] = model_b.to_api_dict()
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent get enrichment failed: %s", exc)
    return JSONResponse({"agent": payload})


@_gated.post("/api/agents/{agent_id}/pause")
async def agents_pause(
    agent_id: str,
    user: AuthedUser = Depends(get_current_user),
):
    """Durably stop background dispatch for one agent, without deleting its VM."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    registry = AgentRegistry(user.user_id, zep=zep)
    config = registry.get(agent_id)
    if config is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)
    from agents.lifecycle import pause_agent_runtime

    config, error, changed = await pause_agent_runtime(registry, config)
    if error:
        return JSONResponse(
            {"error": error, "agent": config.to_api_dict()}, status_code=502
        )
    return JSONResponse(
        {
            "action": "agent_paused",
            "idempotent": not changed,
            "agent": config.to_api_dict(),
        }
    )


@_gated.post("/api/agents/{agent_id}/resume")
async def agents_resume(
    agent_id: str,
    user: AuthedUser = Depends(get_current_user),
):
    """Synchronize a paused agent before making it dispatch-eligible again."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    registry = AgentRegistry(user.user_id, zep=zep)
    config = registry.get(agent_id)
    if config is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)
    from billing.service import wallet_meets_resume_min

    if not await asyncio.to_thread(wallet_meets_resume_min, user.user_id):
        return JSONResponse(
            {
                "error": "More than 100 CP is required in the wallet to resume this agent. Top up CP from Billing & Usage.",
                "action": "cp_topup_required",
            },
            status_code=402,
        )
    from agents.lifecycle import resume_agent_runtime

    config, error, changed = await resume_agent_runtime(registry, config)
    if error:
        return JSONResponse(
            {"error": error, "agent": config.to_api_dict()}, status_code=502
        )
    return JSONResponse(
        {
            "action": "agent_resumed",
            "idempotent": not changed,
            "agent": config.to_api_dict(),
        }
    )


@_gated.post("/api/agents/{agent_id}/positions/{position_id}/close")
async def agent_close_position(
    agent_id: str,
    position_id: str,
    user: AuthedUser = Depends(get_current_user),
):
    """Close one open live position at market, on the owner's command.

    The whole operation — cancel the resting take-profit sell, then FAK-sell
    the holding at whatever the venue offers (or redeem a resolved market) —
    runs in this control-plane process, which is the only place wallet
    credentials exist. The sandbox is never woken for the operation itself:
    when the agent's durable lifecycle is ``active`` its in-memory book is
    refreshed as a best-effort follow-up, and a paused agent is left alone to
    reseed on its next resume. Trigger ingestion and routes are untouched.
    """
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    registry = AgentRegistry(user.user_id, zep=zep)
    config = registry.get(agent_id)
    if config is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)

    from agents.settle_agent import close_position_on_demand

    try:
        result = await close_position_on_demand(
            registry=registry,
            config=config,
            position_id=position_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("manual close failed agent_id=%s", agent_id)
        return JSONResponse({"error": str(exc)}, status_code=502)

    status = str(result.get("status") or "deferred")
    if status == "not_found":
        return JSONResponse(
            {**result, "error": result.get("reason") or "position not found"},
            status_code=404,
        )
    if status in {"refused", "deferred"}:
        return JSONResponse(result, status_code=409)

    if status in {"closed", "closing"}:
        from agents.agent_stream import publish as publish_agent_event

        try:
            await publish_agent_event(
                agent_id,
                {
                    "type": "position_closed",
                    "position_id": result.get("position_id"),
                    "status": status,
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "publish manual close event failed agent_id=%s: %s", agent_id, exc
            )

    return JSONResponse(result, status_code=202 if status == "closing" else 200)


@_gated.patch("/api/agents/{agent_id}")
async def agents_update(
    agent_id: str,
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Full non-secret agent update (trading_mode remains supported)."""
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)

    # There is no user-supplied wallet path: the owner's trading wallet is
    # created explicitly and must already exist before switching to live.
    if any(k in body for k in ("private_key", "wallet_address")):
        return JSONResponse(
            {
                "error": (
                    "Wallets are generated by Conduence, not supplied. "
                    "private_key/wallet_address cannot be set via PATCH."
                )
            },
            status_code=400,
        )

    registry = AgentRegistry(user.user_id, zep=zep)
    config = registry.get(agent_id)
    if config is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)

    if "billing_paused" in body:
        return JSONResponse(
            {"error": "billing_paused is managed by the CP wallet."},
            status_code=400,
        )
    if bool(getattr(config, "billing_paused", False)) and "status" in body:
        from billing.service import can_run_agent
        from agents.config import normalize_status_value

        if normalize_status_value(str(body.get("status") or "")) == "Active":
            # The funded balance is the whole question, so ask only that — the
            # same rule the dedicated resume route applies. Blocking on
            # ``pause_reason == "low_cp"`` as well would keep an agent stuck
            # after a top-up had already cleared the floor.
            if not await asyncio.to_thread(can_run_agent, user.user_id):
                return JSONResponse(
                    {
                        "error": "At least 10 CP is required to resume this agent. Top up CP from Billing & Usage (minimum $5).",
                        "action": "cp_topup_required",
                    },
                    status_code=402,
                )

    from agents.config import normalize_trading_mode

    # Compatibility for the existing edit form: status=Paused/Active now
    # drives the durable runtime lifecycle instead of merely changing a JSON
    # display field.  Strip it before the ordinary config update so that a
    # paused agent retains its routes for auditable dropped events.
    from agents.config import normalize_status_value

    lifecycle_action = ""
    requested_status = normalize_status_value(str(body.get("status") or ""))
    if "status" in body and requested_status == "Paused":
        from agents.lifecycle import pause_agent_runtime

        body = dict(body)
        body.pop("status", None)
        config, lifecycle_error, _changed = await pause_agent_runtime(registry, config)
        if lifecycle_error:
            return JSONResponse(
                {"error": lifecycle_error, "agent": config.to_api_dict()},
                status_code=502,
            )
        lifecycle_action = "paused"
        if not body:
            return JSONResponse(
                {"action": "agent_paused", "agent": config.to_api_dict()}
            )
    elif (
        "status" in body
        and requested_status == "Active"
        and normalize_status_value(getattr(config, "status", "Active")) != "Active"
    ):
        body = dict(body)
        body.pop("status", None)
        lifecycle_action = "resume"
        if not body:
            from agents.lifecycle import resume_agent_runtime

            config, lifecycle_error, _changed = await resume_agent_runtime(registry, config)
            if lifecycle_error:
                return JSONResponse(
                    {"error": lifecycle_error, "agent": config.to_api_dict()},
                    status_code=502,
                )
            return JSONResponse(
                {"action": "agent_resumed", "agent": config.to_api_dict()}
            )

    # Trading-mode-only shortcut (plus optional trading_paused). No wallet
    # address or private key is ever accepted here — the wallet is created
    # beforehand and must already cover the incoming allocation, and the
    # switch is only confirmed once the funding gate passes.
    trading_mode_keys = {"trading_mode", "confirmed", "trading_paused"}
    if set(body.keys()) <= trading_mode_keys and "trading_mode" in body:
        target_mode = str(body.get("trading_mode") or "")
        confirmed = bool(body.get("confirmed"))
        if normalize_trading_mode(target_mode) == "live" and confirmed:
            from trading.allocation import allocation_of

            funding = await _check_live_funding(
                registry,
                requested_usd=allocation_of(config),
            )
            if funding is not None:
                return funding
            wallet_error = _require_user_wallet(registry)
            if wallet_error is not None:
                logger.error(
                    "live wallet check failed agent_id=%s: %s",
                    config.agent_id,
                    wallet_error,
                )
                return JSONResponse({"error": wallet_error}, status_code=502)
        outcome = apply_trading_mode_change(
            registry, config, target_mode, confirmed=confirmed
        )
        if "trading_paused" in body:
            config.trading_paused = bool(body.get("trading_paused"))
            registry.update(config)
        payload = outcome.to_api_dict()
        if outcome.action == "agent_trading_mode_confirm":
            return JSONResponse(payload, status_code=409)
        return JSONResponse(payload)

    from agents.lifecycle import update_agent_config

    config, error, _synced = await update_agent_config(registry, config, body)
    if error:
        return JSONResponse({"error": error}, status_code=400)
    # The dispatcher reads config — including max_slots and the lifecycle fence
    # — from its own memory, and this is the moment that memory must change.
    # Best-effort: the 5s reconcile tick is the backstop, not the mechanism.
    try:
        from agents.lifecycle import dispatcher_state_payload
        from fleet.ingestion_client import refresh_ingestion

        refresh_ingestion(
            {
                "action": "upsert",
                "agent_id": config.agent_id,
                **dispatcher_state_payload(config),
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("dispatcher state push after agent edit failed: %s", exc)
    if lifecycle_action == "resume":
        from agents.lifecycle import resume_agent_runtime

        config, lifecycle_error, _changed = await resume_agent_runtime(registry, config)
        if lifecycle_error:
            return JSONResponse(
                {"error": lifecycle_error, "agent": config.to_api_dict()},
                status_code=502,
            )
    agent_payload = config.to_api_dict()
    try:
        agent_payload["has_trading_wallet"] = registry.has_user_wallet()
    except Exception:  # noqa: BLE001
        agent_payload["has_trading_wallet"] = False
    payload = {
        "action": (
            "agent_paused"
            if lifecycle_action == "paused"
            else "agent_resumed"
            if lifecycle_action == "resume"
            else "agent_updated"
        ),
        "agent": agent_payload,
    }
    return JSONResponse(payload)


@_gated.delete("/api/agents/{agent_id}")
async def agents_delete(agent_id: str, user: AuthedUser = Depends(get_current_user)):
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    registry = AgentRegistry(user.user_id, zep=zep)
    config = registry.get(agent_id)
    if config is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)
    from agents.lifecycle import delete_agent

    await delete_agent(registry, config)
    return JSONResponse({"action": "agent_deleted", "agent_id": agent_id})


@_gated.post("/api/agents/{agent_id}/redeploy")
async def agents_redeploy(agent_id: str, user: AuthedUser = Depends(get_current_user)):
    if not config_status.ready:
        return JSONResponse({"error": "not configured"}, status_code=503)
    registry = AgentRegistry(user.user_id, zep=zep)
    config = registry.get(agent_id)
    if config is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)
    from billing.service import can_run_agent, is_billing_enforced

    if bool(getattr(config, "billing_paused", False)):
        if not await asyncio.to_thread(can_run_agent, user.user_id):
            return JSONResponse(
                {
                    "error": "At least 10 CP is required before this agent can be redeployed. Top up CP from Billing & Usage (minimum $5).",
                    "action": "cp_topup_required",
                },
                status_code=402,
            )
    from billing.cp_wallet import InsufficientCpError
    from billing.service import persist_agent_paused_low_cp, reserve_first_wake

    if is_billing_enforced():
        try:
            await asyncio.to_thread(
                reserve_first_wake, user_id=user.user_id, agent_id=config.agent_id
            )
        except InsufficientCpError:
            persist_agent_paused_low_cp(config, registry)
            return JSONResponse(
                {
                    "error": "At least 10 CP is required before this agent can be redeployed. Top up CP from Billing & Usage (minimum $5).",
                    "action": "cp_topup_required",
                    "agent": config.to_api_dict(),
                },
                status_code=402,
            )
    from agents.lifecycle import redeploy_agent

    config, error = await redeploy_agent(registry, config)
    if error:
        return JSONResponse({"error": error, "agent": config.to_api_dict()}, status_code=502)
    return JSONResponse({"action": "agent_redeployed", "agent": config.to_api_dict()})


def _agent_effective_rules(ledger, user_id: str, agent_id: str, time_cap) -> list[dict]:
    from persistence.rules import active_rules_for_display

    return active_rules_for_display(
        ledger.list_rules(user_id, agent_id=agent_id, status=""),
        time_cap,
    )


@_gated.get("/api/agents/{agent_id}/state")
async def agent_orchestrator_state(
    agent_id: str,
    user: AuthedUser = Depends(get_current_user),
):
    """Server-owned live orchestrator state for the frontend."""
    registry = AgentRegistry(user.user_id, zep=zep)
    config = registry.get(agent_id)
    if config is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)

    try:
        from agents.live_marks import fetch_market_rows_by_condition_id
        from agents.wallet_reconcile import (
            book_worker_runs,
            condition_ids_of,
            mark_checked,
            reconcile_agent,
            reconcile_due,
        )

        # An Active agent's book worker owns its book; only a paused agent is
        # settled on page load, so only it needs the snapshot fetch. An agent
        # looked at in the last few seconds is skipped: the poll that fetched
        # this page found nothing to change, and nothing has had time to.
        if not book_worker_runs(config) and reconcile_due(config):
            open_now = registry.list_simulated_positions(
                agent_id=agent_id, status="open"
            )
            ids = condition_ids_of(open_now)
            snaps = await fetch_market_rows_by_condition_id(ids) if ids else {}
            result = await reconcile_agent(
                registry, config, market_snapshots=snaps, positions=open_now
            )
            mark_checked(config, result, ids=ids, snapshots=snaps)
    except Exception as exc:  # noqa: BLE001
        logger.warning("wallet reconcile on state failed agent_id=%s: %s", agent_id, exc)

    from persistence import get_ledger
    from contracts.agent.scoring_policy import capital_limit_usd, starting_capital_for
    from triggers.store import list_user_triggers
    from contracts.runtime.time import TimeCapability

    ledger = get_ledger()
    time_cap = TimeCapability.capture()
    degraded = False
    degrade_reasons: list[str] = []

    try:
        triggers = [
            s for s in list_user_triggers(user.user_id) if s.agent_id == agent_id
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent state triggers failed for %s: %s", agent_id, exc)
        triggers = []
        degraded = True
        degrade_reasons.append("triggers")

    try:
        trigger_states = ledger.list_trigger_states(user.user_id, agent_id=agent_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent state trigger_states failed for %s: %s", agent_id, exc)
        trigger_states = []
        degraded = True
        degrade_reasons.append("trigger_states")

    try:
        decisions = ledger.list_decisions(
            user.user_id, agent_id=agent_id, limit=50
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent state decisions failed for %s: %s", agent_id, exc)
        decisions = []
        degraded = True
        degrade_reasons.append("decisions")

    try:
        runs = ledger.list_runs(
            user.user_id, agent_id=agent_id, limit=50, slim=True
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent state runs failed for %s: %s", agent_id, exc)
        runs = []
        degraded = True
        degrade_reasons.append("runs")

    positions = registry.list_simulated_positions(agent_id=agent_id)
    open_pos = [p for p in positions if p.status == "open"]
    closed_pos = [p for p in positions if p.status == "closed"]
    realized = sum(float(p.realized_pnl_usd or 0) for p in closed_pos)
    wins = sum(1 for p in closed_pos if (p.realized_pnl_usd or 0) > 0)
    losses = sum(1 for p in closed_pos if (p.realized_pnl_usd or 0) < 0)
    # A close that booked exactly zero is neither a win nor a loss, so it fell
    # out of both counts AND out of win_rate's denominator — and a round trip
    # at an unchanged price books exactly zero. One production agent closed
    # three positions, all flat, and reported wins=0 losses=0 win_rate=0.0:
    # the headline metric was structurally blind to the only thing that had
    # happened. Report flats, and say nothing rather than "0%" when there is
    # nothing to average.
    flat = len(closed_pos) - wins - losses
    win_rate = round(wins / (wins + losses), 4) if (wins + losses) else None
    from agents.analytics.churn import churn_report

    churn = churn_report(positions)
    deployed = sum(float(p.stake_usd or 0) for p in open_pos)
    starting_capital = starting_capital_for(config)
    capital_limit = capital_limit_usd(starting_capital, realized)

    # The stored mark is no longer maintained wake-to-wake (see
    # orchestrator/runtime/settlement.py), so unrealized P&L here must come
    # from a live quote, not from the row. Same wrap agents_open_markets uses.
    open_market_rows = [p.to_market_panel_dict() for p in open_pos]
    live_error = False
    try:
        from agents.live_marks import enrich_open_markets_live

        wrapped, live_error = await enrich_open_markets_live(
            [{"markets": open_market_rows}]
        )
        open_market_rows = wrapped[0]["markets"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent state live enrichment failed for %s: %s", agent_id, exc)
        live_error = True

    unrealized = 0.0
    for market in open_market_rows:
        sim = market.get("simulation") if isinstance(market, dict) else None
        if not isinstance(sim, dict):
            continue
        upnl = sim.get("unrealized_pnl_usd")
        if upnl is not None:
            unrealized += float(upnl)

    # Slim runs omit nested evidence; sample a few recent runs in one query.
    evidence = []
    sample_run_ids = [run.run_id for run in runs[:3] if run.run_id]
    if sample_run_ids:
        try:
            # Cap per-run samples: 5 each × up to 3 runs, still under the 80-item
            # response trim below.
            evidence = [
                e.to_dict()
                for e in ledger.list_evidence(
                    run_ids=sample_run_ids,
                    limit=min(80, 5 * len(sample_run_ids)),
                )
            ]
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent state evidence failed for %s: %s", agent_id, exc)
            degraded = True
            degrade_reasons.append("evidence")

    thesis = ""
    conviction = None
    for s in triggers:
        if getattr(s, "is_active", s.enabled):
            thesis = s.thesis_text or s.name or thesis
            break
    if trigger_states:
        conviction = trigger_states[0].conviction
        if trigger_states[0].thesis_text:
            thesis = trigger_states[0].thesis_text

    rules: list[dict] = []
    try:
        rules = _agent_effective_rules(ledger, user.user_id, agent_id, time_cap)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent state rules failed for %s: %s", agent_id, exc)
        degraded = True
        degrade_reasons.append("rules")

    return JSONResponse(
        {
            "agent": config.to_api_dict(),
            "utc_now": time_cap.iso,
            "thesis": thesis,
            "conviction": conviction,
            "triggers": [s.to_api_dict() for s in triggers],
            "trigger_states": [s.to_dict() for s in trigger_states],
            "rules": rules,
            "positions": {
                "open": open_market_rows,
                "closed": [p.to_market_panel_dict() for p in closed_pos],
            },
            "live_error": live_error,
            "statistics": {
                "open_positions": len(open_pos),
                "closed_positions": len(closed_pos),
                "realized_pnl_usd": round(realized, 4),
                "unrealized_pnl_usd": round(unrealized, 4),
                "wins": wins,
                "losses": losses,
                "flat": flat,
                "win_rate": win_rate,
                # How long positions actually survive, and how many closes
                # returned the capital to where it started. Without these a
                # book that churns itself flat reads as a book that did nothing
                # at all — see orchestrator/analytics/churn.py.
                "median_hold_seconds": churn["median_hold_seconds"],
                "flat_round_trips": churn["flat_round_trips"],
                "capital_round_tripped_usd": churn["capital_round_tripped_usd"],
            },
            # Derived from the same rows, never a stored counter — see
            # agents/orchestrator/agent/bankroll.py for why.
            "bankroll": {
                "starting_capital_usd": round(starting_capital, 2),
                "realized_pnl_usd": round(realized, 4),
                "unrealized_pnl_usd": round(unrealized, 4),
                "deployed_capital_usd": round(deployed, 2),
                "free_cash_usd": round(max(0.0, capital_limit - deployed), 2),
                # The capital limit. Profit is reported in the P&L fields only.
                "total_equity_usd": capital_limit,
            },
            "decisions": [d.to_dict() for d in decisions],
            "runs": [r.to_dict() for r in runs],
            "evidence": evidence[:80],
            "degraded": degraded,
            "degrade_reasons": degrade_reasons,
        }
    )


@_gated.get("/api/agents/{agent_id}/runs/{run_id}")
async def agent_run_detail(
    agent_id: str,
    run_id: str,
    user: AuthedUser = Depends(get_current_user),
):
    """Return one full persisted run for the selected Markets detail panel.

    List views intentionally use slim run records to avoid loading large JSON
    blobs. This targeted read restores the evidence, tools, and stage trace
    only when a user selects the corresponding market/event.
    """
    registry = AgentRegistry(user.user_id, zep=zep)
    if registry.get(agent_id) is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)

    from persistence import get_ledger

    run = get_ledger().get_run_by_id(user.user_id, agent_id, run_id)
    if run is None:
        return JSONResponse({"error": "run not found"}, status_code=404)
    return JSONResponse({"run": run.to_dict()})


@_gated.get("/api/agents/{agent_id}/events")
async def agent_events_stream(
    agent_id: str,
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Push a signal the instant this agent's DB state changes.

    The payload only says *something* changed (run id / kind) — the client
    reacts by re-fetching /state and /open-markets, which is also what keeps
    IndexedDB current. That way the DB stays the single source of truth and
    we don't have to duplicate its serialization logic here.
    """
    import json

    registry = AgentRegistry(user.user_id, zep=zep)
    if registry.get(agent_id) is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)

    from agents.agent_stream import subscribe, unsubscribe

    queue = await subscribe(agent_id)

    async def event_source():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            await unsubscribe(agent_id, queue)

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@_gated.get("/api/agents/{agent_id}/decisions")
async def agent_decisions(
    agent_id: str,
    user: AuthedUser = Depends(get_current_user),
    trigger_id: str = "",
    limit: int = 50,
):
    from persistence import get_ledger

    registry = AgentRegistry(user.user_id, zep=zep)
    if registry.get(agent_id) is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)
    rows = get_ledger().list_decisions(
        user.user_id, agent_id=agent_id, trigger_id=trigger_id, limit=min(limit, 200)
    )
    return JSONResponse({"decisions": [d.to_dict() for d in rows]})


@_gated.post("/api/agents/{agent_id}/rules")
async def agent_create_rule(
    agent_id: str,
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Create a structured orchestrator rule (authoring surface)."""
    registry = AgentRegistry(user.user_id, zep=zep)
    if registry.get(agent_id) is None:
        return JSONResponse({"error": "agent not found"}, status_code=404)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    from persistence import get_ledger
    from contracts.runtime.run import new_id
    from persistence.domain import OrchestratorRule
    from contracts.runtime.time import TimeCapability

    action_json = (
        body.get("action_json") if isinstance(body.get("action_json"), dict) else {}
    )
    governed = str(
        body.get("governed_action")
        or action_json.get("action")
        or body.get("rule_type")
        or ""
    ).strip()
    time_cap = TimeCapability.capture()
    rule = OrchestratorRule(
        rule_id=str(body.get("rule_id") or new_id("rule")),
        user_id=user.user_id,
        agent_id=agent_id,
        trigger_id=str(body.get("trigger_id") or ""),
        scope=str(body.get("scope") or "trigger"),
        rule_type=str(body.get("rule_type") or "preference"),
        title=str(body.get("title") or ""),
        description=str(body.get("description") or body.get("text") or ""),
        condition_json=body.get("condition_json")
        if isinstance(body.get("condition_json"), dict)
        else {},
        action_json=action_json,
        target_ref=str(body.get("target_ref") or ""),
        status=str(body.get("status") or "active"),
        created_at=str(body.get("created_at") or time_cap.iso),
        valid_from=body.get("valid_from") or time_cap.iso,
        invalid_from=body.get("invalid_from"),
        expires_at=body.get("expires_at"),
        version=int(body.get("version") or 1),
        logical_key=str(body.get("logical_key") or ""),
        supersedes_rule_id=str(body.get("supersedes_rule_id") or ""),
        governed_action=governed,
    )
    saved = get_ledger().upsert_rule(rule)
    return JSONResponse({"rule": saved.to_dict()})


router.include_router(_gated)
