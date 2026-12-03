"""Account-level prepaid CP wallet, Stripe top-ups, and agent lifecycle gates."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any

from api.auth import AuthedUser
from agents.lifecycle import sync_agent_routes
from agents.store import AgentRegistry

from billing.cp_wallet import (
    PAUSE_LOW_CP,
    PAUSE_NONE,
    PAUSE_UNHEALTHY,
    CpWallet,
    InsufficientCpError,
    apply_credit,
    apply_debit,
    credit_topup,
    empty_wallet,
    ensure_access_grant,
    ensure_onboarding_grant,
    new_entry_id,
    release_reservation,
    reserve,
    reverse_topup,
)
from billing.rates import (
    AGENT_FLOOR_CP,
    AGENT_FLOOR_MILLICP,
    CP_PER_USD,
    MAX_TOPUP_AMOUNT_CENTS,
    MILLICP_PER_CP,
    MIN_TOPUP_AMOUNT_CENTS,
    ONBOARDING_CP,
    PAUSE_BALANCE_MILLICP_MAX,
    RATE_CARD_VERSION,
    RESUME_MIN_MILLICP,
    TOPUP_CP,
    TOPUP_CURRENCY,
    USAGE_SERVICES,
    WAKE_MILLICP,
    estimated_active_seconds_remaining,
    is_valid_topup_cents,
    millicp_for_topup_cents,
    millicp_to_cp,
    warning_level,
)
from billing.store import get_billing_store, get_cp_store
from clients.stripe import get_stripe_client

logger = logging.getLogger(__name__)

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
STRIPE_SUBSCRIPTION_STATUSES = frozenset(
    {
        "none",
        "incomplete",
        "incomplete_expired",
        "trialing",
        "active",
        "past_due",
        "canceled",
        "unpaid",
        "paused",
    }
)
LEGACY_SUBSCRIPTION_LABEL = "Legacy subscription — no CP granted"

_floor_sweep_task: "asyncio.Task[None] | None" = None
# user_id -> wallet version at its last sweep, so an idle below-floor wallet is
# not re-examined on every pass. Process-local; a restart re-sweeps once.
_swept_wallet_versions: dict[str, int] = {}


class BillingConfigurationError(RuntimeError):
    """Raised when a request needs Stripe or Supabase billing configuration."""


class BillingConflictError(RuntimeError):
    """Raised when a checkout request cannot proceed as asked."""


class BillingDisabledError(RuntimeError):
    """Raised while Stripe collection is disabled for testing."""


def is_billing_enforced() -> bool:
    """Whether CP floor and paid-call rejection currently gate agents."""
    cp_flag = (os.getenv("CP_BILLING_ENFORCED") or "").strip().lower()
    if cp_flag:
        return cp_flag in _TRUE_VALUES
    return (os.getenv("BILLING_ENFORCED") or "").strip().lower() in _TRUE_VALUES


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    try:
        return value.get(key, default)
    except (AttributeError, TypeError):
        return getattr(value, key, default)


def _object_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    for method_name in ("to_dict_recursive", "to_dict"):
        method = getattr(value, method_name, None)
        if callable(method):
            result = method()
            if isinstance(result, dict):
                return result
    try:
        return dict(value)
    except (TypeError, ValueError):
        return {}


def _stripe_id(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    return str(_get(value, "id") or "").strip()


def _billing_store_or_raise() -> Any:
    store = get_billing_store()
    if store is None:
        raise BillingConfigurationError(
            "Billing is not configured. Set Supabase service credentials first."
        )
    return store


def _cp_store_or_raise() -> Any:
    store = get_cp_store()
    if store is None:
        raise BillingConfigurationError(
            "CP wallet persistence is not configured. Set Supabase service credentials first."
        )
    return store


def _stripe_or_raise() -> Any:
    stripe = get_stripe_client()
    if stripe is None:
        raise BillingConfigurationError(
            "Billing is not configured. Set STRIPE_SECRET_KEY and install stripe."
        )
    return stripe


def _required_env(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise BillingConfigurationError(f"Billing is not configured: {name} is not set.")
    return value


def _period_end_iso(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return str(value)


def _subscription_price_id(subscription: Any) -> str | None:
    items = _get(subscription, "items")
    data = _get(items, "data", [])
    if not isinstance(data, list) or not data:
        return None
    return _stripe_id(_get(data[0], "price")) or None


def _subscription_fields(subscription: Any) -> dict[str, Any]:
    status = str(_get(subscription, "status") or "none").strip().lower() or "none"
    if status not in STRIPE_SUBSCRIPTION_STATUSES:
        logger.warning("unknown Stripe subscription status %r; treating it as none", status)
        status = "none"
    return {
        "stripe_customer_id": _stripe_id(_get(subscription, "customer")) or None,
        "stripe_subscription_id": _stripe_id(subscription) or None,
        "subscription_status": status,
        "subscription_price_id": _subscription_price_id(subscription),
        "subscription_current_period_end": _period_end_iso(
            _get(subscription, "current_period_end")
        ),
        "subscription_cancel_at_period_end": bool(
            _get(subscription, "cancel_at_period_end", False)
        ),
        "subscription_updated_at": _utc_now_iso(),
    }


def _subscription_user_id(subscription: Any) -> str:
    metadata = _get(subscription, "metadata", {})
    user_id = _get(metadata, "conduence_user_id") or _get(metadata, "user_id")
    return str(user_id or "").strip()


def grant_onboarding_cp(user_id: str) -> Any:
    """Idempotent 20,000 CP sign-in grant. Safe to call on every profile ensure.

    A durable RPC failure is not a grant: the caller sees None and the
    memory wallet is left untouched.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return None
    try:
        store = get_cp_store()
        if store is None:
            return None
        return ensure_onboarding_grant(store, uid)
    except Exception as exc:  # noqa: BLE001 - profile creation must not fail closed on CP
        logger.warning("onboarding CP grant failed for %s: %s", uid, exc)
        return None


def grant_access_cp(user_id: str) -> Any:
    """Idempotent 1,000 CP grant for an approved agent access request.

    Same contract as ``grant_onboarding_cp``: None means nothing was credited.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return None
    try:
        store = get_cp_store()
        if store is None:
            return None
        return ensure_access_grant(store, uid)
    except Exception as exc:  # noqa: BLE001 - an approval must not fail closed on CP
        logger.warning("access CP grant failed for %s: %s", uid, exc)
        return None


def _durable_balance(user_id: str, store: Any) -> dict[str, Any] | None:
    """Option A (db_updation.md): the running balance on user_profiles.

    Prefers the durable columns; returns None when the store predates them so
    every caller falls back to the classic wallet path unchanged.
    """
    reader = getattr(store, "get_profile_balance", None)
    if not callable(reader):
        return None
    try:
        return reader(user_id)
    except Exception as exc:  # noqa: BLE001 - durable read must fail open
        logger.warning("profile CP balance read failed for %s: %s", user_id, exc)
        return None


def can_run_agent(user_id: str) -> bool:
    """Account may create, start, or keep agents scheduled. Always fails closed.

    Not gated on ``is_billing_enforced``: the 10 CP floor is a safety invariant,
    not a billing-strictness setting. Gating it on the flag is what let a
    production wallet run to −89.98 CP with two agents still Active.
    """
    try:
        store = get_cp_store()
        if store is None:
            return False
        balance = _durable_balance(user_id, store)
        if balance is not None:
            return int(balance["available_millicp"]) >= AGENT_FLOOR_MILLICP
        wallet = store.get_wallet(user_id) or empty_wallet(user_id)
        return int(wallet.available_millicp) >= AGENT_FLOOR_MILLICP
    except Exception as exc:  # noqa: BLE001 - the creation gate must fail closed
        logger.warning("CP floor lookup failed for %s: %s", user_id, exc)
        return False


def _topup_status_fields() -> dict[str, Any]:
    min_usd = MIN_TOPUP_AMOUNT_CENTS // 100
    return {
        "topup_usd": min_usd,
        "topup_cp": TOPUP_CP,
        "min_topup_usd": min_usd,
        "max_topup_usd": MAX_TOPUP_AMOUNT_CENTS // 100,
        "cp_per_usd": CP_PER_USD,
    }


def wallet_status(user_id: str) -> dict[str, Any]:
    """Safe wallet + agent summary for Billing & Usage."""
    empty = {
        "available_cp": 0.0,
        "available_millicp": 0,
        "reserved_millicp": 0,
        "lifetime_granted_cp": 0.0,
        "lifetime_granted_millicp": 0,
        "lifetime_spent_cp": 0.0,
        "lifetime_spent_millicp": 0,
        "floor_cp": AGENT_FLOOR_CP,
        "warning": "floor",
        "estimated_active_seconds_remaining": 0,
        "enforced": is_billing_enforced(),
        **_topup_status_fields(),
        "onboarding_cp": ONBOARDING_CP,
        "paused_low_cp_agents": 0,
        "active_agents": 0,
        "rate_card_version": RATE_CARD_VERSION,
        "cp_needed_for_floor": AGENT_FLOOR_CP,
    }
    try:
        store = get_cp_store()
        if store is None:
            return empty
        balance = _durable_balance(user_id, store)
        wallet = None
        if balance is not None:
            wallet = CpWallet(
                user_id=user_id,
                available_millicp=int(balance["available_millicp"]),
                lifetime_granted_millicp=int(balance["lifetime_credited_millicp"]),
                lifetime_spent_millicp=int(balance["lifetime_consumed_millicp"]),
            )
        if wallet is None:
            wallet = store.get_wallet(user_id) or empty_wallet(user_id)
    except Exception as exc:  # noqa: BLE001 - status UI stays usable during outages
        logger.warning("CP wallet status lookup failed for %s: %s", user_id, exc)
        return empty

    paused = 0
    active = 0
    try:
        for config in AgentRegistry(user_id).list_agents():
            if str(getattr(config, "pause_reason", "") or "") == PAUSE_LOW_CP:
                paused += 1
            if str(getattr(config, "status", "") or "").strip().lower() == "active":
                active += 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("CP agent summary failed for %s: %s", user_id, exc)

    available = int(wallet.available_millicp)
    # The resume gate is the number a paused account actually needs: strictly
    # more than 100 CP.
    needed = max(0, RESUME_MIN_MILLICP + 1 - available)
    return {
        "available_cp": millicp_to_cp(available),
        "available_millicp": available,
        "reserved_millicp": int(wallet.reserved_millicp),
        "lifetime_granted_cp": millicp_to_cp(int(wallet.lifetime_granted_millicp)),
        "lifetime_granted_millicp": int(wallet.lifetime_granted_millicp),
        "lifetime_spent_cp": millicp_to_cp(int(wallet.lifetime_spent_millicp)),
        "lifetime_spent_millicp": int(wallet.lifetime_spent_millicp),
        "floor_cp": AGENT_FLOOR_CP,
        "warning": warning_level(available),
        # Every account is pooled: it pays per slot-second, never per whole
        # node. There is no longer another rate to pick by mistake.
        "estimated_active_seconds_remaining": estimated_active_seconds_remaining(
            available
        ),
        "enforced": is_billing_enforced(),
        **_topup_status_fields(),
        "onboarding_cp": ONBOARDING_CP,
        "paused_low_cp_agents": paused,
        "active_agents": active,
        "rate_card_version": RATE_CARD_VERSION,
        "cp_needed_for_floor": millicp_to_cp(needed),
    }


def list_usage(user_id: str, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    store = _cp_store_or_raise()
    try:
        rows = _list_usage_rows(store, user_id, limit=limit, offset=offset)
    except Exception as exc:  # noqa: BLE001 - usage UI stays up if CP tables are missing
        logger.warning("CP usage list failed for %s: %s", user_id, exc)
        rows = []
    entries = []
    for row in rows:
        millicp = int(row.get("millicp") or 0)
        direction = str(row.get("direction") or "")
        signed = millicp if direction == "credit" else -millicp
        units = row.get("units") or row.get("units_json") or {}
        if not isinstance(units, dict):
            units = {}
        metadata = row.get("metadata") or row.get("metadata_json") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        breakdown = row.get("breakdown")
        if not isinstance(breakdown, dict):
            breakdown = {
                key: metadata.get(key)
                for key in (
                    "category",
                    "provider",
                    "run_id",
                    "pass_no",
                    "stage",
                    "tool_call_id",
                    "tool_name",
                    "pricing_status",
                    "price_source",
                    "raw_usd",
                    "raw_cp",
                    "microcp",
                    "measurement_scope",
                    "allocation_method",
                    "token_source",
                )
                if metadata.get(key) is not None
            }
        entries.append(
            {
                "entry_id": row.get("entry_id"),
                "created_at": row.get("created_at"),
                "agent_id": row.get("agent_id") or "",
                "surface": metadata.get("surface") or "",
                "meter_key": row.get("meter_key"),
                "direction": direction,
                "units": units,
                "cp": millicp_to_cp(signed),
                "millicp": signed,
                "balance_after_cp": millicp_to_cp(
                    int(row.get("balance_after_millicp") or 0)
                ),
                "rate_card_version": row.get("rate_card_version") or RATE_CARD_VERSION,
                "breakdown": breakdown,
            }
        )
    return {"entries": entries, "limit": limit, "offset": offset}


def _list_usage_rows(
    store: Any, user_id: str, *, limit: int, offset: int
) -> list[dict[str, Any]]:
    lister = getattr(store, "list_cp_usage", None)
    if callable(lister):
        return [
            _usage_entry_from_cp_usage(row)
            for row in lister(user_id, limit=limit, offset=offset)
            if isinstance(row, dict)
        ]
    return list(store.list_ledger(user_id, limit=limit, offset=offset))


def _usage_entry_from_cp_usage(row: dict[str, Any]) -> dict[str, Any]:
    consumed = int(row.get("consumed_millicp") or row.get("millicp") or 0)
    breakdown = row.get("billing_breakdown")
    if not isinstance(breakdown, dict):
        breakdown = {}
    kind = row.get("usage_kind") or row.get("meter_key") or "wake"
    return {
        "entry_id": row.get("usage_id") or row.get("entry_id"),
        "created_at": row.get("created_at"),
        "agent_id": row.get("agent_id") or "",
        "meter_key": kind,
        "direction": "debit",
        "units": {},
        "millicp": consumed,
        "balance_after_millicp": 0,
        "rate_card_version": row.get("rate_card_version") or RATE_CARD_VERSION,
        "metadata": {
            # A trigger receipt bills the trigger's owner; no agent is involved.
            "surface": "trigger" if kind == "trigger_event" else "agent",
            "run_id": row.get("orchestrator_run_id") or "",
            "token_source": breakdown.get("token_source"),
        },
        "breakdown": breakdown,
    }


def usage_by_service(user_id: str) -> dict[str, Any]:
    """All-time CP per service, plus the total the segments must add up to.

    The billing donut used to sum only the loaded page of ledger rows and skip
    model tokens entirely, so it read 49.56 CP directly above a 589.98 CP
    total. Every debit row lands in exactly one bucket here — ``other``
    included — so ``services`` sums to ``total_cp`` by construction.
    ``entry_count`` is that same full set, not the page the activity list
    has loaded.
    """
    store = _cp_store_or_raise()
    totals = {service: 0 for service in USAGE_SERVICES}
    entry_count = 0
    try:
        lister = getattr(store, "list_cp_usage", None)
        if callable(lister):
            for row in lister(user_id, limit=10_000, offset=0):
                if isinstance(row, dict):
                    entry_count += 1
                    _accumulate_donut_row(totals, row)
        else:
            for row in store.usage_by_service(user_id):
                if isinstance(row, dict):
                    entry_count += int(row.get("rows_count") or 0)
                    _accumulate_donut_row(totals, row)
    except Exception as exc:  # noqa: BLE001 - usage UI stays up if CP tables are missing
        logger.warning("CP usage-by-service failed for %s: %s", user_id, exc)
        return {
            "services": [],
            "total_cp": 0.0,
            "total_millicp": 0,
            "entry_count": 0,
            "rate_card_version": RATE_CARD_VERSION,
        }
    total_millicp = sum(totals.values())
    return {
        "services": [
            {
                "service": service,
                "cp": millicp_to_cp(millicp),
                "millicp": millicp,
            }
            for service, millicp in totals.items()
        ],
        "total_cp": millicp_to_cp(total_millicp),
        "total_millicp": total_millicp,
        "entry_count": entry_count,
        "rate_card_version": RATE_CARD_VERSION,
    }


def _accumulate_donut_row(totals: dict[str, int], row: dict[str, Any]) -> None:
    millicp = int(row.get("consumed_millicp") or row.get("millicp") or 0)
    kind = str(row.get("usage_kind") or row.get("meter_key") or "")
    breakdown = row.get("billing_breakdown") or row.get("breakdown") or {}
    if not isinstance(breakdown, dict):
        breakdown = {}
    if kind in {"trigger_event", "incoming_event"}:
        totals["events"] += millicp
        return
    if kind == "wake":
        tokens = int(breakdown.get("token_millicp") or breakdown.get("tokens_millicp") or 0)
        tools = int(breakdown.get("tool_provider_millicp") or 0) + int(
            breakdown.get("mcp_compute_millicp") or 0
        )
        occupancy = int(breakdown.get("occupancy_millicp") or 0)
        if tokens or tools or occupancy:
            totals["tokens"] += tokens
            totals["tools"] += tools
            totals["sandbox"] += occupancy
            remainder = millicp - tokens - tools - occupancy
            if remainder > 0:
                totals["sandbox"] += remainder
        else:
            totals["sandbox"] += millicp
        return
    service = str(row.get("service") or "")
    if service not in totals:
        from billing.rates import service_for_meter

        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        service = service_for_meter(kind or service, str(metadata.get("category") or ""))
    if service not in totals:
        service = "other"
    totals[service] += millicp


def list_payment_history(
    user_id: str, *, limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    store = _cp_store_or_raise()
    try:
        rows = _list_payment_rows(store, user_id, limit=limit, offset=offset)
    except Exception as exc:  # noqa: BLE001 - billing page stays usable if CP tables are missing
        logger.warning("CP payment list failed for %s: %s", user_id, exc)
        rows = []
    payments = []
    for row in rows:
        millicp = int(
            row.get("credited_millicp") or row.get("millicp") or 0
        )
        payments.append(
            {
                "payment_id": row.get("top_up_id") or row.get("payment_id"),
                "status": row.get("payment_status") or row.get("status"),
                "created_at": row.get("created_at"),
                "amount_cents": int(
                    row.get("amount_paid_minor") or row.get("amount_cents") or 0
                ),
                "currency": row.get("currency") or TOPUP_CURRENCY,
                "cp": millicp_to_cp(millicp),
                "millicp": millicp,
                "reference": row.get("stripe_checkout_session_id")
                or row.get("stripe_session_id")
                or row.get("stripe_payment_intent_id")
                or row.get("top_up_id")
                or row.get("payment_id"),
                "receipt_url": row.get("stripe_receipt_url")
                or row.get("receipt_url")
                or "",
                "label": row.get("label")
                or _grant_label(row.get("stripe_checkout_session_id")),
            }
        )
    return {"payments": payments, "limit": limit, "offset": offset}


# Free-CP rows in cp_topups carry a synthetic session id from their record RPC.
_GRANT_LABELS = (
    ("onboarding:", "Sign-in grant"),
    ("agent-access:", "Agent access grant"),
    ("monthly-allowance:", "Monthly credit grant"),
)


def _grant_label(session_id: Any) -> str:
    ref = str(session_id or "")
    return next((label for prefix, label in _GRANT_LABELS if ref.startswith(prefix)), "")


def _list_payment_rows(
    store: Any, user_id: str, *, limit: int, offset: int
) -> list[dict[str, Any]]:
    lister = getattr(store, "list_cp_topups", None)
    if callable(lister):
        return [row for row in lister(user_id, limit=limit, offset=offset) if isinstance(row, dict)]
    return list(store.list_payments(user_id, limit=limit, offset=offset))


def create_checkout_session(user: AuthedUser, amount_cents: int | None = None) -> str:
    """Start a Stripe-hosted PAYG checkout. Default is the $5 / 1,000 CP floor."""
    cents = MIN_TOPUP_AMOUNT_CENTS if amount_cents is None else int(amount_cents)
    millicp = millicp_for_topup_cents(cents)
    cp = millicp // MILLICP_PER_CP
    store = _billing_store_or_raise()
    profile = store.get_by_user_id(user.user_id) or {}
    frontend_url = _required_env("FRONTEND_URL").rstrip("/")
    stripe = _stripe_or_raise()
    customer_id = str(profile.get("stripe_customer_id") or "").strip()
    if not customer_id:
        create_params: dict[str, Any] = {
            "metadata": {"conduence_user_id": user.user_id},
        }
        if user.email:
            create_params["email"] = user.email
        customer = stripe.Customer.create(**create_params)
        customer_id = _stripe_id(customer)
        if not customer_id:
            raise RuntimeError("Stripe did not return a customer id.")
        store.upsert_subscription_fields(user.user_id, stripe_customer_id=customer_id)
    params: dict[str, Any] = {
        "mode": "payment",
        "line_items": [
            {
                "price_data": {
                    "currency": TOPUP_CURRENCY,
                    "unit_amount": cents,
                    "product_data": {
                        "name": "Conduence CP",
                        "description": f"{cp:,} CP",
                    },
                },
                "quantity": 1,
            }
        ],
        "client_reference_id": user.user_id,
        "customer": customer_id,
        "metadata": {
            "conduence_user_id": user.user_id,
            "product": "cp_topup",
            "amount_cents": str(cents),
        },
        "success_url": f"{frontend_url}/settings/billing?billing=success",
        "cancel_url": f"{frontend_url}/settings/billing?billing=cancelled",
    }

    session = stripe.checkout.Session.create(**params)
    checkout_url = str(_get(session, "url") or "").strip()
    if not checkout_url:
        raise RuntimeError("Stripe did not return a Checkout URL.")
    return checkout_url


def sync_from_subscription_object(
    subscription: Any, *, user_id_hint: str | None = None
) -> dict[str, Any] | None:
    """Persist legacy Stripe subscription fields read-only. Never pause/resume."""
    store = _billing_store_or_raise()
    fields = _subscription_fields(subscription)
    customer_id = str(fields.get("stripe_customer_id") or "")
    profile = store.get_by_stripe_customer_id(customer_id) if customer_id else None
    if profile is None:
        user_id = (user_id_hint or _subscription_user_id(subscription)).strip()
        profile = store.get_by_user_id(user_id) if user_id else None
    if profile is None:
        logger.warning(
            "billing webhook could not map Stripe subscription %s to a user profile",
            fields.get("stripe_subscription_id") or "<unknown>",
        )
        return None

    user_id = str(profile.get("user_id") or "").strip()
    if not user_id:
        logger.warning("billing webhook found a profile without user_id")
        return None
    updated = store.upsert_subscription_fields(user_id, **fields)
    return updated or {**profile, **fields}


def _set_pause_reason(config: Any, reason: str) -> None:
    if hasattr(config, "pause_reason"):
        config.pause_reason = reason


def _pause_reason_of(config: Any) -> str:
    return str(getattr(config, "pause_reason", "") or "").strip()


def _standby_paused_sandbox(config: Any) -> None:
    """Legacy compatibility hook; every agent is pooled and owns no sandbox
    of its own, so there is no per-VM sync retry left to cancel here --
    ``pause_agent_runtime``'s lifecycle fence is what actually stops
    dispatch."""
    del config
    return


def _clear_low_cp_standby(config: Any) -> None:
    """Legacy compatibility hook; lifecycle state, not VM-local state, gates CP."""
    del config
    return


def pause_low_cp_agents(user_id: str) -> int:
    """Pause currently Active agents for insufficient CP. Testing stays Testing."""
    registry = AgentRegistry(user_id)
    changed = 0
    store = get_cp_store()
    wallet = store.get_wallet(user_id) if store is not None else None
    version = int(getattr(wallet, "version", 0) or 0) if wallet is not None else 0
    for config in registry.list_agents():
        status = str(getattr(config, "status", "") or "").strip().lower()
        if status != "active":
            continue
        try:
            if hasattr(config, "paused_from_status"):
                config.paused_from_status = str(getattr(config, "status", "") or "")
            config.status = "Paused"
            config.billing_paused = True
            _set_pause_reason(config, PAUSE_LOW_CP)
            registry.update(config, mirror=False)
            # The legacy display/status fields above remain for compatibility,
            # but dispatch authority is the durable lifecycle CAS.  In normal
            # billing execution this runs in a worker thread; if a caller is
            # already async, schedule the same idempotent transition instead
            # of blocking its event loop.
            try:
                from agents.lifecycle import pause_agent_runtime

                coroutine = pause_agent_runtime(registry, config, reason=PAUSE_LOW_CP)
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(coroutine)
                else:
                    loop.create_task(coroutine)
            except Exception as exc:  # noqa: BLE001
                logger.warning("durable low-CP pause failed agent=%s: %s", config.agent_id, exc)
            sync_agent_routes(config)
            _standby_paused_sandbox(config)
            if store is not None:
                apply_debit(
                    store,
                    user_id=user_id,
                    millicp=0,
                    meter_key="lifecycle_pause",
                    idempotency_key=f"pause-low-cp:{user_id}:{config.agent_id}:{version}",
                    agent_id=str(config.agent_id),
                    metadata={"reason": PAUSE_LOW_CP},
                    enforce=False,
                )
            changed += 1
        except Exception as exc:  # noqa: BLE001 - process every eligible agent
            logger.warning(
                "low-CP pause failed user=%s agent=%s: %s",
                user_id,
                config.agent_id,
                exc,
            )
    return changed


def maybe_pause_for_balance(user_id: str, available_millicp: int) -> int:
    """Pause the moment the balance hits zero or goes negative. Never flag-gated.

    The 10 CP floor no longer pauses anything: an account is allowed to run
    dry — pausing at zero is the hard stop, and resume is the user's call
    once they are back above the 100 CP resume minimum.
    """
    if int(available_millicp) > PAUSE_BALANCE_MILLICP_MAX:
        return 0
    return pause_low_cp_agents(user_id)


def wallet_meets_resume_min(user_id: str) -> bool:
    """Whether the wallet holds strictly more than RESUME_MIN_CP.

    The gate for user-initiated resume. Fails closed: a wallet read that
    errors must not let a dry account back on the pumps.
    """
    try:
        store = get_cp_store()
        if store is None:
            return False
        wallet = store.get_wallet(user_id)
        if wallet is None:
            return False
        return int(getattr(wallet, "available_millicp", 0) or 0) > RESUME_MIN_MILLICP
    except Exception as exc:  # noqa: BLE001
        logger.warning("resume-min wallet check failed for %s: %s", user_id, exc)
        return False




def process_pending_lifecycle_jobs(user_id: str | None = None) -> int:
    """Re-drive pause/resume jobs keyed by wallet_version. Idempotent."""
    store = get_cp_store()
    if store is None:
        return 0
    list_jobs = getattr(store, "list_pending_lifecycle_jobs", None)
    mark = getattr(store, "mark_lifecycle_job", None)
    if not callable(list_jobs) or not callable(mark):
        return 0
    processed = 0
    for job in list_jobs(user_id):
        action = str(job.get("action") or "")
        uid = str(job.get("user_id") or "")
        job_id = str(job.get("job_id") or "")
        if not uid or not job_id:
            continue
        try:
            wallet = store.get_wallet(uid)
            available = int(getattr(wallet, "available_millicp", 0) or 0)
            if action == "pause":
                maybe_pause_for_balance(uid, available)
            else:
                # An unknown action can never be satisfied by re-driving it.
                mark(job_id, status="error")
                continue
            # Marked done only after the transition ran. This used to be
            # unconditional, which meant a job whose action no-op'd was still
            # consumed — so the queued pause was silently thrown away.
            mark(job_id, status="done")
            processed += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("lifecycle job failed id=%s: %s", job_id, exc)
            try:
                mark(job_id, status="error")
            except Exception:  # noqa: BLE001
                pass
    return processed


def sweep_wallets_below_floor() -> int:
    """Pause agents for every wallet at zero or negative. Returns wallets swept.

    The backstop behind the in-process pause. Every path that pauses on a debit
    is wrapped in ``except Exception: logger.warning`` — deliberately, so one
    bad agent cannot block the rest — which means a transient failure can leave
    an Active agent with nothing retrying it. This re-derives the truth from
    the wallet table instead of from an event, so it self-heals.

    Skips a wallet whose ``version`` has not moved since the last sweep. That
    matters more than it looks: a user who spends their grant and never tops up
    stays at zero forever, so the swept set only grows. Without the skip every
    pass would re-read the agent registry for all of them — ``list_agents``
    caches for 45s, well under any sane sweep interval, so the cache would
    never absorb it.
    """
    global _swept_wallet_versions
    store = get_cp_store()
    if store is None:
        return 0
    list_below = getattr(store, "list_wallets_below_floor", None)
    if not callable(list_below):
        return 0
    try:
        # Below 1 millicp: zero or negative. The sweep is the backstop for
        # the in-process pause, so both must agree on the same hard stop.
        rows = list_below(PAUSE_BALANCE_MILLICP_MAX + 1)
    except Exception as exc:  # noqa: BLE001
        logger.warning("CP zero-balance sweep lookup failed: %s", exc)
        return 0
    swept = 0
    seen: dict[str, int] = {}
    for row in rows:
        user_id = str((row or {}).get("user_id") or "").strip()
        if not user_id:
            continue
        try:
            available = int((row or {}).get("available_millicp") or 0)
            version = int((row or {}).get("version") or 0)
            seen[user_id] = version
            if _swept_wallet_versions.get(user_id) == version:
                continue
            if maybe_pause_for_balance(user_id, available):
                swept += 1
        except Exception as exc:  # noqa: BLE001 - sweep every remaining wallet
            logger.warning("CP floor sweep failed user=%s: %s", user_id, exc)
    # Replace rather than update, so a wallet that climbed back over the floor
    # drops out and is swept again the next time it falls below.
    _swept_wallet_versions = seen
    return swept


def _floor_sweep_interval_s() -> float:
    """15 minutes by default: this is a backstop, not the primary path.

    The pause that matters fires in-process on the debit that crosses the
    floor. This only catches the case where that failed, so granularity buys
    nothing and frequency costs wallet queries.
    """
    try:
        return max(30.0, float(os.getenv("CP_FLOOR_SWEEP_INTERVAL_S") or 900.0))
    except ValueError:
        return 900.0


async def _floor_sweep_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(credit_due_monthly_allowances)
            swept = await asyncio.to_thread(sweep_wallets_below_floor)
            if swept:
                logger.info("CP floor sweep paused agents for %d wallet(s)", swept)
        except Exception:  # noqa: BLE001
            logger.exception("CP floor sweep loop error")
        await asyncio.sleep(_floor_sweep_interval_s())


def credit_due_monthly_allowances() -> int:
    """Credit due monthly allowances atomically in the durable billing store."""
    store = get_billing_store()
    if store is None:
        return 0
    try:
        return int(store.rpc_credit_due_monthly_cp_allowances() or 0)
    except Exception:  # noqa: BLE001 - retry on the next sweep
        logger.exception("Monthly CP allowance sweep failed")
        return 0


def start_floor_sweep() -> None:
    """Schedule the periodic below-floor sweep. Idempotent across replicas.

    Pausing is idempotent, so two API replicas sweeping concurrently costs a
    duplicate query and nothing else — no leader election needed here, unlike
    the provider sockets in the ingestion service.
    """
    global _floor_sweep_task
    if _floor_sweep_task is not None and not _floor_sweep_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _floor_sweep_task = loop.create_task(_floor_sweep_loop())


def schedule_lifecycle_jobs(user_id: str | None = None) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        process_pending_lifecycle_jobs(user_id)
        return
    loop.create_task(asyncio.to_thread(process_pending_lifecycle_jobs, user_id))


def first_wake_idempotency(agent_id: str) -> str:
    return f"first-wake:{agent_id}"


def reserve_first_wake(*, user_id: str, agent_id: str) -> Any:
    store = _cp_store_or_raise()
    return reserve(
        store,
        user_id=user_id,
        millicp=WAKE_MILLICP,
        meter_key="wake",
        idempotency_key=first_wake_idempotency(agent_id),
        agent_id=agent_id,
        enforce=is_billing_enforced(),
        metadata={"surface": "first-wake"},
    )


def settle_first_wake(*, user_id: str, agent_id: str, success: bool) -> None:
    store = get_cp_store()
    if store is None:
        return
    held = store.get_reservation_by_idempotency(user_id, first_wake_idempotency(agent_id))
    if held is None:
        return
    try:
        if success:
            from billing.cp_wallet import finalize_reservation

            finalize_reservation(
                store,
                held,
                actual_millicp=WAKE_MILLICP,
                metadata={"surface": "first-wake"},
                enforce=is_billing_enforced(),
            )
        else:
            release_reservation(store, held)
    except InsufficientCpError:
        release_reservation(store, held)
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("first-wake settle failed agent=%s: %s", agent_id, exc)


def persist_agent_paused_low_cp(config: Any, registry: Any) -> None:
    config.status = "Paused"
    config.billing_paused = True
    if hasattr(config, "pause_reason"):
        config.pause_reason = PAUSE_LOW_CP
    registry.update(config, mirror=False)
    try:
        sync_agent_routes(config)
    except Exception as exc:  # noqa: BLE001
        logger.warning("disable routes for create-time low CP failed: %s", exc)


def billing_admin_user_ids() -> set[str]:
    raw = (os.getenv("BILLING_ADMIN_USER_IDS") or "").strip()
    return {part.strip() for part in raw.split(",") if part.strip()}


def is_billing_admin(user_id: str) -> bool:
    return str(user_id or "").strip() in billing_admin_user_ids()


def admin_adjust_cp(
    *,
    actor_user_id: str,
    target_user_id: str,
    millicp: int,
    reason: str,
    case_ref: str = "",
) -> dict[str, Any]:
    """Allowlisted support adjustment. Re-evaluates the 10 CP floor afterwards."""
    if not is_billing_admin(actor_user_id):
        raise PermissionError("not a billing admin")
    amount = int(millicp)
    if amount == 0:
        raise ValueError("millicp must be non-zero")
    reason_text = str(reason or "").strip()
    if not reason_text:
        raise ValueError("reason is required")
    store = _cp_store_or_raise()
    key = f"admin-adjust:{target_user_id}:{case_ref or new_entry_id('adj')}"
    if amount > 0:
        wallet, row, inserted = apply_credit(
            store,
            user_id=target_user_id,
            millicp=amount,
            meter_key="admin_adjust",
            idempotency_key=key,
            units={"cp": millicp_to_cp(amount)},
            metadata={
                "actor": actor_user_id,
                "reason": reason_text,
                "case_ref": case_ref,
            },
            lifetime_granted=True,
        )
        # Resuming is the user's call from the frontend; a credit no longer
        # auto-resumes anything.
    else:
        wallet, row, inserted = apply_debit(
            store,
            user_id=target_user_id,
            millicp=abs(amount),
            meter_key="admin_adjust",
            idempotency_key=key,
            units={"cp": millicp_to_cp(abs(amount))},
            metadata={
                "actor": actor_user_id,
                "reason": reason_text,
                "case_ref": case_ref,
            },
            allow_negative=True,
            enforce=False,
        )
        if inserted:
            maybe_pause_for_balance(target_user_id, wallet.available_millicp)
    schedule_lifecycle_jobs(target_user_id)
    return {
        "wallet": wallet.to_dict(),
        "entry_id": (row or {}).get("entry_id"),
        "inserted": inserted,
    }


def _retrieve_subscription(stripe: Any, subscription_id: str) -> Any | None:
    if not subscription_id:
        return None
    try:
        return stripe.Subscription.retrieve(subscription_id)
    except Exception as exc:  # noqa: BLE001 - webhook handler logs and returns 200
        logger.warning("Stripe subscription retrieval failed id=%s: %s", subscription_id, exc)
        return None


def _invoice_subscription_id(invoice: Any) -> str:
    subscription = _get(invoice, "subscription")
    if not subscription:
        parent = _get(invoice, "parent")
        subscription = _get(_get(parent, "subscription_details"), "subscription")
    return _stripe_id(subscription)


def _receipt_url_from_object(obj: Any) -> str:
    """Charge receipt or hosted invoice URL — never the Checkout session URL."""
    for key in ("receipt_url", "hosted_invoice_url"):
        url = str(_get(obj, key) or "").strip()
        if url and "checkout.stripe.com" not in url:
            return url
    latest = _get(obj, "latest_charge")
    if isinstance(latest, dict):
        url = str(_get(latest, "receipt_url") or "").strip()
        if url:
            return url
    charges = _get(_get(obj, "charges"), "data", [])
    if isinstance(charges, list) and charges:
        url = str(_get(charges[0], "receipt_url") or "").strip()
        if url:
            return url
    invoice = _get(obj, "invoice")
    if isinstance(invoice, dict):
        url = str(_get(invoice, "hosted_invoice_url") or "").strip()
        if url:
            return url
    return ""


def _credit_topup(
    *,
    user_id: str,
    session_id: str,
    payment_intent_id: str,
    event_id: str,
    amount_cents: int,
    currency: str,
    receipt_url: str = "",
    customer_id: str = "",
) -> None:
    millicp = millicp_for_topup_cents(amount_cents)
    cp = millicp // MILLICP_PER_CP
    cp_store = _cp_store_or_raise()
    wallet, _, inserted = credit_topup(
        cp_store,
        user_id=user_id,
        millicp=millicp,
        session_id=session_id,
        payment_intent_id=payment_intent_id,
        event_id=event_id,
        amount_cents=amount_cents,
        currency=currency,
        receipt_url=receipt_url,
        label=f"{cp:,} CP top-up",
        idempotency_key=f"topup:{session_id or payment_intent_id}",
    )
    if customer_id:
        try:
            _billing_store_or_raise().upsert_subscription_fields(
                user_id, stripe_customer_id=customer_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist stripe customer after top-up failed: %s", exc)
    if inserted:
        schedule_lifecycle_jobs(user_id)


def _reverse_topup(
    *,
    user_id: str,
    payment: dict[str, Any],
    event_id: str,
    status: str,
) -> None:
    cp_store = _cp_store_or_raise()
    wallet, inserted = reverse_topup(
        cp_store,
        user_id=user_id,
        payment=payment,
        event_id=event_id,
        status=status,
    )
    if inserted:
        maybe_pause_for_balance(user_id, wallet.available_millicp)
        schedule_lifecycle_jobs(user_id)


def _record_legacy_subscription_payment(
    *,
    user_id: str,
    invoice: Any,
    event_id: str,
) -> None:
    cp_store = get_cp_store()
    if cp_store is None:
        return
    invoice_id = _stripe_id(invoice)
    if not invoice_id:
        return
    existing = cp_store.get_payment_by_intent(invoice_id)
    if existing is not None:
        return
    amount = int(_get(invoice, "amount_paid") or _get(invoice, "amount_due") or 0)
    currency = str(_get(invoice, "currency") or "usd").lower()
    cp_store.insert_payment(
        {
            "payment_id": new_entry_id("pay"),
            "user_id": user_id,
            "stripe_session_id": "",
            "stripe_payment_intent_id": invoice_id,
            "stripe_event_id": event_id,
            "status": "legacy_subscription",
            "amount_cents": amount,
            "currency": currency,
            "millicp": 0,
            "receipt_url": str(_get(invoice, "hosted_invoice_url") or ""),
            "label": LEGACY_SUBSCRIPTION_LABEL,
            "created_at": _utc_now_iso(),
        }
    )


def _user_id_from_customer(customer_id: str) -> str:
    if not customer_id:
        return ""
    try:
        profile = _billing_store_or_raise().get_by_stripe_customer_id(customer_id)
    except Exception:
        return ""
    return str((profile or {}).get("user_id") or "").strip()


def handle_webhook_event(event: Any) -> None:
    """Synchronize one verified, idempotency-checked Stripe event."""
    event_type = str(_get(event, "type") or "").strip()
    event_id = str(_get(event, "id") or "").strip()
    data = _get(event, "data", {})
    obj = _get(data, "object", {})

    if event_type == "checkout.session.completed":
        mode = str(_get(obj, "mode") or "").strip().lower()
        if mode == "subscription":
            user_id = str(_get(obj, "client_reference_id") or "").strip()
            subscription = _retrieve_subscription(
                _stripe_or_raise(), _stripe_id(_get(obj, "subscription"))
            )
            if subscription is not None:
                sync_from_subscription_object(subscription, user_id_hint=user_id)
            return
        if mode and mode != "payment":
            return
        payment_status = str(_get(obj, "payment_status") or "").strip().lower()
        if payment_status and payment_status != "paid":
            return
        amount_total = int(_get(obj, "amount_total") or 0)
        currency = str(_get(obj, "currency") or "").strip().lower()
        if not is_valid_topup_cents(amount_total, currency=currency):
            logger.warning(
                "refusing CP credit for session amount=%s currency=%s",
                amount_total,
                currency,
            )
            return
        metadata = _get(obj, "metadata", {})
        user_id = str(
            _get(obj, "client_reference_id")
            or _get(metadata, "conduence_user_id")
            or ""
        ).strip()
        if not user_id:
            user_id = _user_id_from_customer(_stripe_id(_get(obj, "customer")))
        if not user_id:
            logger.warning("checkout.session.completed could not map a user")
            return
        _credit_topup(
            user_id=user_id,
            session_id=_stripe_id(obj),
            payment_intent_id=_stripe_id(_get(obj, "payment_intent")),
            event_id=event_id,
            amount_cents=amount_total,
            currency=currency,
            receipt_url=_receipt_url_from_object(obj),
            customer_id=_stripe_id(_get(obj, "customer")),
        )
        return

    if event_type in {"customer.subscription.updated", "customer.subscription.deleted"}:
        sync_from_subscription_object(obj)
        return

    if event_type == "invoice.payment_failed":
        store = _billing_store_or_raise()
        customer_id = _stripe_id(_get(obj, "customer"))
        profile = store.get_by_stripe_customer_id(customer_id)
        if profile is None:
            logger.warning(
                "invoice.payment_failed could not map customer %s to a user profile",
                customer_id or "<unknown>",
            )
            return
        user_id = str(profile.get("user_id") or "").strip()
        if not user_id:
            return
        store.upsert_subscription_fields(
            user_id,
            stripe_customer_id=customer_id
            or str(profile.get("stripe_customer_id") or "")
            or None,
            stripe_subscription_id=_invoice_subscription_id(obj)
            or str(profile.get("stripe_subscription_id") or "")
            or None,
            subscription_status="past_due",
            subscription_updated_at=_utc_now_iso(),
        )
        return

    if event_type == "invoice.paid":
        customer_id = _stripe_id(_get(obj, "customer"))
        user_id = _user_id_from_customer(customer_id)
        if user_id and _invoice_subscription_id(obj):
            _record_legacy_subscription_payment(
                user_id=user_id, invoice=obj, event_id=event_id
            )
        return

    if event_type in {"charge.refunded", "charge.dispute.created"}:
        payment_intent = _stripe_id(_get(obj, "payment_intent"))
        customer_id = _stripe_id(_get(obj, "customer"))
        cp_store = get_cp_store()
        if cp_store is None:
            return
        payment = cp_store.get_payment_by_intent(payment_intent) if payment_intent else None
        user_id = str((payment or {}).get("user_id") or "") or _user_id_from_customer(
            customer_id
        )
        if not user_id or payment is None:
            return
        status = "refunded" if event_type == "charge.refunded" else "disputed"
        _reverse_topup(
            user_id=user_id, payment=payment, event_id=event_id, status=status
        )
        return
