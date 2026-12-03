"""Telegram webhook, link, status, and unlink.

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
)

router = APIRouter()

@router.post("/api/telegram/webhook")
async def telegram_webhook(request: Request):
    """Telegram → control-plane update delivery.

    Answers 200 as soon as the body parses: Telegram retries non-2xx
    deliveries and eventually drops them, so planning and sending run in a
    detached job and a slow store read can never cause a redelivery storm.
    """
    import hmac

    from notify import config as telegram_config

    if not telegram_config.enabled():
        return JSONResponse({"error": "telegram not configured"}, status_code=503)
    secret = telegram_config.webhook_secret()
    presented = request.headers.get(telegram_config.WEBHOOK_SECRET_HEADER) or ""
    if not secret or not hmac.compare_digest(presented, secret):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)

    from notify.updates import schedule_update

    schedule_update(body)
    return JSONResponse({"ok": True})


@router.post("/api/telegram/link")
async def telegram_link_create(user: AuthedUser = Depends(get_current_user)):
    """Mint a single-use link code and the t.me deep link that carries it.

    The owner taps the link, the bot receives ``/start <code>``, and the
    webhook handler trades the code for this user_id — the chat_id never has
    to be typed anywhere by anyone.
    """
    from notify import config as telegram_config
    from notify import formatting as telegram_formatting
    from notify import links as telegram_links

    username = telegram_config.bot_username()
    if not username:
        return JSONResponse({"error": "telegram bot not configured"}, status_code=503)
    code = telegram_links.new_link_code()
    store = telegram_links.get_link_store()
    try:
        await asyncio.to_thread(
            store.create_code,
            user.user_id,
            code,
            expires_at=telegram_links.code_expiry_iso(),
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("telegram link code create failed")
        return JSONResponse({"error": str(exc)}, status_code=502)
    return JSONResponse(
        {
            "ok": True,
            "code": code,
            "deeplink": telegram_formatting.start_deeplink(username, code),
            "bot_username": username,
            "expires_in": telegram_links.CODE_TTL_SECONDS,
        }
    )


@router.get("/api/telegram/status")
async def telegram_link_status(user: AuthedUser = Depends(get_current_user)):
    """Link state for the settings UI. Degrades to connected=false on a store
    failure rather than failing the page — the panel polls this."""
    from notify import config as telegram_config
    from notify import formatting as telegram_formatting
    from notify import links as telegram_links

    store = telegram_links.get_link_store()
    info = None
    try:
        info = await asyncio.to_thread(store.link_info, user.user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("telegram link status lookup failed: %s", exc)
    return JSONResponse(
        {
            "connected": bool(info),
            "chat_id_masked": telegram_formatting.mask_chat_id(info.get("chat_id"))
            if info
            else "",
            "linked_at": str(info.get("created_at") or "") if info else "",
            "bot_username": telegram_config.bot_username(),
            "enabled": bool(telegram_config.bot_username()),
        }
    )


@router.delete("/api/telegram/link")
async def telegram_link_delete(user: AuthedUser = Depends(get_current_user)):
    from notify import links as telegram_links

    store = telegram_links.get_link_store()
    try:
        removed = await asyncio.to_thread(store.unlink_user, user.user_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("telegram unlink failed")
        return JSONResponse({"error": str(exc)}, status_code=502)
    return JSONResponse({"ok": True, "unlinked": bool(removed)})


