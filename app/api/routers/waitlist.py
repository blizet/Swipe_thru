"""Legacy public waitlist endpoint; agent access uses ``agent_access``."""
from __future__ import annotations

import httpx
from fastapi import APIRouter

from api.deps import JSONResponse, Request, logger
from notify.waitlist import resend_api_key, send_waitlist_emails, validate_email

router = APIRouter()


@router.post("/api/waitlist")
async def join_waitlist(request: Request):
    """Public: guests join too. There is no database write — a signup is the
    welcome and the team notification Resend accepted."""
    api_key = resend_api_key()
    if not api_key:
        return JSONResponse({"error": "Email service is not configured."}, status_code=500)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "Invalid request body."}, status_code=400)
    raw = body.get("email") if isinstance(body, dict) else None
    try:
        email = validate_email(raw if isinstance(raw, str) else "")
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    try:
        await send_waitlist_emails(email, api_key)
    except httpx.HTTPError:
        logger.exception("Waitlist request failed")
        return JSONResponse({"error": "Unable to join the waitlist right now."}, status_code=502)
    return JSONResponse({"ok": True})
