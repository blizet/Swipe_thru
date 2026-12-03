"""Onboarding welcome: one email from Sarthak when a new user first signs in.

``ensure_user_profile`` triggers it from the insert that creates the user's
``user_profiles`` row. That insert happens once per account (a concurrent
second request loses on the unique index and takes the update path), so the
send needs no flag of its own. A re-signup that re-keys an existing row by
email is not a new user and gets nothing.

The send runs on a daemon thread: ``ensure_user_profile`` is called inline from
async request handlers, and a slow Resend must not hold up the first page. A
failed send is logged, not retried.
"""
from __future__ import annotations

import logging
import threading
import uuid

import httpx

from notify.waitlist import (
    CONTACT_EMAIL,
    RESEND_EMAILS_URL,
    SARTHAK_FROM,
    EmailBody,
    _paragraph,
    _personal_email_shell,
    resend_api_key,
)

logger = logging.getLogger(__name__)

DOCS_URL = "https://conduence.xyz/docs"


def build_welcome_email() -> EmailBody:
    text = f"""Hey,

I'm Sarthak, building Conduence.

We believe your edge isn't just what you trade, but how you think.

Conduence gives traders personal AI agents that learn their perspective, understand their reasoning, and turn it into a decision framework that works alongside them.

Get started with the docs: {DOCS_URL}

P.S.: Why did you sign up? What brought you here?

Hit "Reply" and let me know. I read and reply to every email.

Cheers,
Sarthak"""

    body = f"""
      {_paragraph("Hey,")}
      {_paragraph("I'm Sarthak, building Conduence.")}
      {_paragraph("We believe your edge isn't just what you trade, but how you think.")}
      {_paragraph(
        "Conduence gives traders personal AI agents that learn their perspective, "
        "understand their reasoning, and turn it into a decision framework that works alongside them."
      )}
      {_paragraph(f'Get started with the docs: <a href="{DOCS_URL}" style="color: #111111;">{DOCS_URL}</a>')}
      {_paragraph("<strong>P.S.: Why did you sign up? What brought you here?</strong>")}
      {_paragraph('Hit "Reply" and let me know. I read and reply to every email.')}
      {_paragraph("Cheers,<br />Sarthak", margin="0")}
    """
    return EmailBody(
        html=_personal_email_shell(body, "Welcome to Conduence."),
        text=text,
    )


def send_welcome_email(
    email: str,
    api_key: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Raises ``httpx.HTTPError`` if the request fails or Resend refuses it."""
    welcome = build_welcome_email()
    message = {
        "from": SARTHAK_FROM,
        "to": email,
        "reply_to": CONTACT_EMAIL,
        "subject": "Welcome to Conduence!",
        "html": welcome.html,
        "text": welcome.text,
        "headers": {"X-Entity-Ref-ID": f"onboarding-welcome-{uuid.uuid4().hex}"},
        "tags": [{"name": "category", "value": "onboarding-welcome"}],
    }
    with httpx.Client(
        timeout=15.0,
        trust_env=False,
        transport=transport,
        headers={"Authorization": f"Bearer {api_key}"},
    ) as client:
        response = client.post(RESEND_EMAILS_URL, json=message)
    response.raise_for_status()


def _send_logged(user_id: str, email: str, api_key: str) -> None:
    try:
        send_welcome_email(email, api_key)
    except httpx.HTTPError as exc:
        logger.warning("welcome email failed for %s: %s", user_id, exc)
        return
    logger.info("sent welcome email to %s", user_id)


def welcome_new_user(user_id: str, email: str | None) -> None:
    """Start the welcome send in the background. No-op without a real address
    (phone sign-ins have none) or without ``RESEND_API_KEY``."""
    if not email:
        return
    api_key = resend_api_key()
    if not api_key:
        logger.warning("welcome email skipped for %s: RESEND_API_KEY is not set", user_id)
        return
    threading.Thread(
        target=_send_logged,
        args=(user_id, email, api_key),
        name="welcome-email",
        daemon=True,
    ).start()
