"""Authenticated requests and owner review for agent access."""
from __future__ import annotations

import html
import os
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse

from agents.access import (
    access_status,
    get_agent_access_store,
    is_default_access_email,
)
from notify.agent_access import (
    review_secret,
    send_access_decision_email,
    send_access_request_emails,
    verify_review_token,
)
from notify.waitlist import resend_api_key, validate_email
from providers.supabase_auth import AuthedUser, get_current_user

router = APIRouter()


@router.get("/api/agent-access")
def agent_access_status(user: AuthedUser = Depends(get_current_user)):
    try:
        return JSONResponse({"status": access_status(user)})
    except (RuntimeError, httpx.HTTPError):
        return JSONResponse({"error": "Agent access is unavailable."}, status_code=503)


@router.post("/api/agent-access")
async def request_agent_access(request: Request, user: AuthedUser = Depends(get_current_user)):
    if is_default_access_email(user.email):
        return JSONResponse({"status": "approved"})
    if not user.email:
        return JSONResponse({"error": "An email address is required."}, status_code=400)
    try:
        email = validate_email(user.email)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    key, secret = resend_api_key(), review_secret()
    base_url = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
    if not key or not secret or not base_url:
        return JSONResponse({"error": "Agent access requests are not configured."}, status_code=503)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "Invalid request body."}, status_code=400)
    name = str(body.get("name") or "").strip() if isinstance(body, dict) else ""
    if not name or len(name) > 120:
        return JSONResponse({"error": "Enter your name (up to 120 characters)."}, status_code=400)
    try:
        store = get_agent_access_store()
        row = store.request(user, name)
        if row["status"] == "pending" and not row.get("notified_at"):
            # The address always comes from the verified auth token.
            row["email"] = email
            await send_access_request_emails(row, base_url, secret, key)
            store.mark_notified(str(row["request_id"]))
        return JSONResponse({"status": row["status"]})
    except (RuntimeError, httpx.HTTPError, KeyError, IndexError):
        return JSONResponse({"error": "Unable to send your request right now. Please try again."}, status_code=502)


def _review_page(token: str, decision: str, row: dict) -> HTMLResponse:
    label = "Approve access" if decision == "approved" else "Reject request"
    safe_token = html.escape(token, quote=True)
    safe_name = html.escape(str(row["name"]))
    safe_email = html.escape(str(row["email"]))
    page = (
        "<!doctype html><html lang='en'><meta charset='utf-8'>"
        "<meta name='referrer' content='no-referrer'>"
        f"<title>{label} | Conduence</title>"
        "<body style='font:16px Arial,sans-serif;max-width:36rem;margin:4rem auto'>"
        f"<h1>{label}</h1><p>Confirm this decision for <strong>{safe_name}</strong> "
        f"&lt;{safe_email}&gt;.</p>"
        "<form method='post' action='/api/agent-access/decision'>"
        f"<input type='hidden' name='token' value='{safe_token}'>"
        f"<button type='submit'>{label}</button></form></body></html>"
    )
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/api/agent-access/review")
def review_agent_access(token: str = ""):
    result = verify_review_token(token, review_secret())
    if result is None:
        return HTMLResponse("Invalid or expired review link.", status_code=403)
    try:
        row = get_agent_access_store().get_by_request_id(result[0])
    except (RuntimeError, httpx.HTTPError):
        return HTMLResponse("Unable to load this request. Please retry.", status_code=503)
    if row is None or row["status"] != "pending":
        return HTMLResponse("This request was already reviewed or no longer exists.", status_code=409)
    return _review_page(token, result[1], row)


@router.post("/api/agent-access/decision")
async def decide_agent_access(request: Request):
    body = (await request.body()).decode("utf-8", errors="replace")
    token = parse_qs(body).get("token", [""])[0]
    result = verify_review_token(token, review_secret())
    if result is None:
        return HTMLResponse("Invalid or expired review link.", status_code=403)
    request_id, decision = result
    try:
        row = get_agent_access_store().decide(request_id, decision)
    except (RuntimeError, httpx.HTTPError):
        return HTMLResponse("Unable to save this decision. Please retry.", status_code=503)
    if row is None:
        return HTMLResponse("This request was already reviewed or no longer exists.", status_code=409)
    key = resend_api_key()
    if key:
        try:
            await send_access_decision_email(row, key)
        except httpx.HTTPError:
            # The durable approval is already committed; a mail failure must
            # not make a reviewer repeat the action or reverse access.
            return HTMLResponse(
                "Decision saved, but the applicant email could not be sent.",
                status_code=200,
            )
    else:
        return HTMLResponse("Decision saved, but applicant email is not configured.")
    return HTMLResponse("Decision saved. The applicant has been notified.")
