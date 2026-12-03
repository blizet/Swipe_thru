"""Billing status, checkout, usage, adjustments, portal, Stripe webhook.

Extracted from the former monolith app/api/server.py (cleanup.md Phase 2).
"""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import (
    AuthedUser,
    Depends,
    JSONResponse,
    Request,
    asyncio,
    get_current_user,
    logger,
    os,
)

router = APIRouter()

@router.get("/api/billing/status")
async def billing_status(user: AuthedUser = Depends(get_current_user)):
    """Return the authenticated account's CP wallet summary."""
    from billing.service import grant_onboarding_cp, wallet_status
    from storage.user_profile_store import ensure_user_profile

    ensure_user_profile(user, touch_only=True)
    await asyncio.to_thread(grant_onboarding_cp, user.user_id)
    return JSONResponse(await asyncio.to_thread(wallet_status, user.user_id))


@router.post("/api/billing/checkout-session")
async def billing_checkout_session(
    request: Request,
    user: AuthedUser = Depends(get_current_user),
):
    """Create a Stripe-hosted PAYG Checkout session for a whole-dollar amount."""
    from billing.rates import MIN_TOPUP_AMOUNT_CENTS, topup_cents_from_usd
    from billing.service import (
        BillingConfigurationError,
        BillingConflictError,
        BillingDisabledError,
        create_checkout_session,
    )
    from storage.user_profile_store import ensure_user_profile

    ensure_user_profile(user)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    raw_usd = body.get("amount_usd", MIN_TOPUP_AMOUNT_CENTS // 100)
    try:
        amount_cents = topup_cents_from_usd(raw_usd)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    try:
        checkout_url = await asyncio.to_thread(
            create_checkout_session, user, amount_cents
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except BillingDisabledError as exc:
        return JSONResponse({"error": str(exc)}, status_code=403)
    except BillingConflictError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except BillingConfigurationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    except Exception:  # noqa: BLE001
        logger.exception("Stripe Checkout session creation failed for %s", user.user_id)
        return JSONResponse(
            {"error": "Could not start Stripe Checkout. Please try again."},
            status_code=502,
        )
    return JSONResponse({"checkout_url": checkout_url})


@router.get("/api/billing/usage")
async def billing_usage(
    request: Request, user: AuthedUser = Depends(get_current_user)
):
    """Paginated CP ledger for the authenticated account."""
    from billing.service import BillingConfigurationError, list_usage
    from storage.user_profile_store import ensure_user_profile

    ensure_user_profile(user, touch_only=True)
    try:
        limit = int(request.query_params.get("limit") or 50)
        offset = int(request.query_params.get("offset") or 0)
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid pagination"}, status_code=400)
    try:
        payload = await asyncio.to_thread(
            list_usage, user.user_id, limit=limit, offset=offset
        )
    except BillingConfigurationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(payload)


@router.get("/api/billing/usage/summary")
async def billing_usage_summary(user: AuthedUser = Depends(get_current_user)):
    """All-time CP per service. Unpaginated on purpose — the donut needs totals."""
    from billing.service import BillingConfigurationError, usage_by_service
    from storage.user_profile_store import ensure_user_profile

    ensure_user_profile(user, touch_only=True)
    try:
        payload = await asyncio.to_thread(usage_by_service, user.user_id)
    except BillingConfigurationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(payload)


@router.get("/api/billing/payments")
async def billing_payments(
    request: Request, user: AuthedUser = Depends(get_current_user)
):
    """Paginated verified Stripe payment history for the authenticated account."""
    from billing.service import BillingConfigurationError, list_payment_history
    from storage.user_profile_store import ensure_user_profile

    ensure_user_profile(user, touch_only=True)
    try:
        limit = int(request.query_params.get("limit") or 50)
        offset = int(request.query_params.get("offset") or 0)
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid pagination"}, status_code=400)
    try:
        payload = await asyncio.to_thread(
            list_payment_history, user.user_id, limit=limit, offset=offset
        )
    except BillingConfigurationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(payload)


@router.post("/api/billing/admin/adjust")
async def billing_admin_adjust(
    request: Request, user: AuthedUser = Depends(get_current_user)
):
    """Allowlisted support adjustment of millicp. Re-evaluates the 10 CP floor."""
    from billing.service import (
        BillingConfigurationError,
        admin_adjust_cp,
        is_billing_admin,
    )

    if not is_billing_admin(user.user_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)
    try:
        millicp = int(body.get("millicp"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "millicp is required"}, status_code=400)
    target = str(body.get("user_id") or "").strip()
    reason = str(body.get("reason") or "").strip()
    case_ref = str(body.get("case_ref") or body.get("ref") or "").strip()
    if not target or not reason:
        return JSONResponse(
            {"error": "user_id and reason are required"}, status_code=400
        )
    try:
        payload = await asyncio.to_thread(
            admin_adjust_cp,
            actor_user_id=user.user_id,
            target_user_id=target,
            millicp=millicp,
            reason=reason,
            case_ref=case_ref,
        )
    except PermissionError:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except BillingConfigurationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    return JSONResponse(payload)


@router.post("/api/billing/portal-session")
async def billing_portal_session(user: AuthedUser = Depends(get_current_user)):
    """Subscription portal removed; prepaid CP top-up is the only purchase."""
    return JSONResponse(
        {"error": "Subscription management has been replaced by prepaid CP."},
        status_code=410,
    )


@router.post("/api/billing/webhook")
async def billing_webhook(request: Request):
    """Verify and process a Stripe webhook without browser authentication.

    No separate event ledger: duplicates are absorbed by the idempotency that
    already guards the writes (cp_payments stripe_session_id /
    stripe_payment_intent_id uniqueness and the cp_* idempotency keys), so a
    redelivered event simply finds its rows already present and is a no-op.
    """
    from billing.service import (
        BillingConfigurationError,
        _get as billing_get,
        handle_webhook_event,
        schedule_lifecycle_jobs,
    )
    from billing.store import get_billing_store
    from clients.stripe import get_stripe_client

    webhook_secret = (os.getenv("STRIPE_WEBHOOK_SECRET") or "").strip()
    stripe = get_stripe_client()
    if stripe is None or not webhook_secret:
        logger.error("Stripe webhook received while billing is not configured")
        return JSONResponse({"error": "billing webhook is not configured"}, status_code=503)

    raw_body = await request.body()
    signature = request.headers.get("Stripe-Signature") or ""
    try:
        event = stripe.Webhook.construct_event(raw_body, signature, webhook_secret)
    except Exception as exc:  # Stripe's ValueError and SignatureVerificationError
        logger.warning("Stripe webhook signature verification failed: %s", exc)
        return JSONResponse({"error": "invalid Stripe webhook signature"}, status_code=400)

    event_id = str(billing_get(event, "id") or "").strip()
    event_type = str(billing_get(event, "type") or "").strip()
    if not event_id or not event_type:
        return JSONResponse({"error": "invalid Stripe webhook event"}, status_code=400)

    secret_key = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
    expect_live = secret_key.startswith("sk_live_")
    livemode = bool(billing_get(event, "livemode"))
    if livemode != expect_live:
        logger.warning(
            "Stripe webhook livemode mismatch event=%s live=%s expected=%s",
            event_id,
            livemode,
            expect_live,
        )
        return JSONResponse({"error": "stripe livemode mismatch"}, status_code=400)

    event_data = billing_get(event, "data", {})
    event_object = billing_get(event_data, "object", {})
    metadata = billing_get(event_object, "metadata", {})
    user_id = str(
        billing_get(event_object, "client_reference_id")
        or billing_get(metadata, "conduence_user_id")
        or billing_get(metadata, "user_id")
        or ""
    ).strip() or None

    try:
        if get_billing_store() is None:
            raise BillingConfigurationError("Billing persistence is not configured.")
        await asyncio.to_thread(handle_webhook_event, event)
        if user_id:
            schedule_lifecycle_jobs(user_id)
    except Exception:  # noqa: BLE001 - return 500 so Stripe retries unprocessed events
        logger.exception("Stripe webhook processing failed event=%s type=%s", event_id, event_type)
        return JSONResponse({"error": "webhook processing failed"}, status_code=500)
    return JSONResponse({"received": True})


