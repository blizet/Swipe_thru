"""Request and decision emails for the agents access gate."""
from __future__ import annotations

import hashlib
import hmac
import html
import os
import re
import time
from urllib.parse import quote

import httpx

from notify.waitlist import (
    CONTACT_EMAIL,
    NOREPLY_FROM,
    RESEND_EMAILS_URL,
    SARTHAK_FROM,
    TEAM_NOTIFICATION_RECIPIENTS,
    resend_api_key,
)


def review_secret() -> str:
    configured = (os.getenv("AGENT_ACCESS_REVIEW_SECRET") or "").strip()
    if configured:
        return configured
    service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not service_key:
        return ""
    return hmac.new(service_key.encode(), b"conduence-agent-access-review-v1", hashlib.sha256).hexdigest()


def review_token(request_id: str, decision: str, secret: str, *, expires_at: int | None = None) -> str:
    expiry = expires_at if expires_at is not None else int(time.time()) + 365 * 24 * 3600
    message = f"{request_id}.{decision}.{expiry}"
    signature = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return f"{message}.{signature}"


def verify_review_token(token: str, secret: str, *, now: int | None = None) -> tuple[str, str] | None:
    if len(token) > 512:
        return None
    parts = token.split(".")
    if len(parts) != 4 or parts[1] not in {"approved", "rejected"}:
        return None
    request_id, decision, expiry, signature = parts
    if re.fullmatch(r"[0-9a-f]{64}", signature) is None:
        return None
    try:
        import uuid

        uuid.UUID(request_id)
        expiry_int = int(expiry)
    except ValueError:
        return None
    if expiry_int < (now if now is not None else int(time.time())) or not secret:
        return None
    expected = review_token(request_id, decision, secret, expires_at=expiry_int).rsplit(".", 1)[1]
    if not hmac.compare_digest(signature, expected):
        return None
    return request_id, decision


async def _send(message: dict, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
    async with httpx.AsyncClient(
        timeout=15.0, trust_env=False, transport=transport,
        headers={"Authorization": f"Bearer {api_key}"},
    ) as client:
        response = await client.post(RESEND_EMAILS_URL, json=message)
    response.raise_for_status()


async def send_access_request_emails(
    row: dict, base_url: str, secret: str, api_key: str,
    *, transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    name = str(row["name"])
    email = str(row["email"])
    request_id = str(row["request_id"])
    links = {
        decision: f"{base_url.rstrip('/')}/api/agent-access/review?token={quote(review_token(request_id, decision, secret))}"
        for decision in ("approved", "rejected")
    }
    safe_name = html.escape(name)
    safe_email = html.escape(email)
    team_text = (
        f"Agent access requested by {name} <{email}>.\n\n"
        f"Approve: {links['approved']}\n\nReject: {links['rejected']}"
    )
    team_html = (
        f"<p>Agent access requested by <strong>{safe_name}</strong> "
        f"&lt;{safe_email}&gt;.</p>"
        f"<p><a href=\"{html.escape(links['approved'], quote=True)}\">Approve access</a></p>"
        f"<p><a href=\"{html.escape(links['rejected'], quote=True)}\">Reject request</a></p>"
    )
    messages = [
        {
            "from": NOREPLY_FROM,
            "to": TEAM_NOTIFICATION_RECIPIENTS,
            "reply_to": email,
            "subject": "Conduence agent access request",
            "html": team_html,
            "text": team_text,
            "tags": [{"name": "category", "value": "agent-access-request"}],
        },
        {
            "from": SARTHAK_FROM,
            "to": email,
            "reply_to": CONTACT_EMAIL,
            "subject": "Your Conduence agent access request",
            "html": f"<p>Hi {safe_name},</p><p>We received your request for access to agents. We'll email you after review.</p>",
            "text": f"Hi {name},\n\nWe received your request for access to agents. We'll email you after review.",
            "tags": [{"name": "category", "value": "agent-access-received"}],
        },
    ]
    # Sending the team notice first ensures a failure never leaves an applicant
    # with an acknowledgement but no request visible to the reviewers.
    for message in messages:
        await _send(message, api_key, transport=transport)


async def send_access_decision_email(
    row: dict, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    approved = row["status"] == "approved"
    subject = "Your Conduence agent access is approved" if approved else "Your Conduence agent access request"
    message = (
        "Your request was approved. Sign in to Conduence to use agents."
        if approved else "We can't approve your request for agent access at this time."
    )
    await _send({
        "from": NOREPLY_FROM,
        "to": row["email"],
        "reply_to": CONTACT_EMAIL,
        "subject": subject,
        "html": f"<p>Hi {html.escape(str(row['name']))},</p><p>{message}</p>",
        "text": f"Hi {row['name']},\n\n{message}",
        "tags": [{"name": "category", "value": "agent-access-decision"}],
    }, api_key, transport=transport)
