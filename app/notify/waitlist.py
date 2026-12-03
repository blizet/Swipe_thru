"""Legacy waitlist signup: check the address, then send two emails through Resend.

Ported from the landing site (``src/lib/email/{validate,waitlist,send-waitlist}.ts``)
so ``POST /api/waitlist`` behaves the same in both apps. Nothing is stored: a
signup is exactly two emails sent in parallel — a welcome to the address and
a notification to the team.

``RESEND_API_KEY`` is the only setting, and it is server-only. The
from-addresses are hardcoded and must stay on ``conduence.xyz``, the domain
verified in the Resend dashboard, or Resend rejects the send. ``transport`` is
the test seam, as in ``notify.client``.
"""
from __future__ import annotations

import asyncio
import html
import os
import re
import uuid
from typing import Any, NamedTuple

import httpx

RESEND_API_KEY_ENV = "RESEND_API_KEY"
RESEND_EMAILS_URL = "https://api.resend.com/emails"

NOREPLY_FROM = "Conduence <noreply@conduence.xyz>"
SARTHAK_FROM = "Sarthak <sarthakden@conduence.xyz>"
CONTACT_EMAIL = "Conduence <contact@conduence.xyz>"
TEAM_NOTIFICATION_RECIPIENTS = ["anjalijha2k3@gmail.com", "dengresarthak2002@gmail.com"]

_EMAIL_PATTERN = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")

DISPOSABLE_DOMAINS = frozenset({
    "mailinator.com",
    "guerrillamail.com",
    "guerrillamail.net",
    "tempmail.com",
    "throwaway.email",
    "yopmail.com",
    "sharklasers.com",
    "trashmail.com",
    "getnada.com",
    "maildrop.cc",
    "10minutemail.com",
    "temp-mail.org",
})

_BODY_FONT_SIZE = "14px"
_BODY_LINE_HEIGHT = "1.5"
_SECONDARY_FONT_SIZE = "12px"


class EmailBody(NamedTuple):
    html: str
    text: str


def resend_api_key() -> str:
    return (os.getenv(RESEND_API_KEY_ENV) or "").strip()


def validate_email(email: str) -> str:
    """The trimmed, lowercased address. Raises ``ValueError`` with the message
    the form shows for a malformed or disposable one."""
    normalized = email.strip().lower()
    if not _EMAIL_PATTERN.fullmatch(normalized):
        raise ValueError("Please enter a valid email address.")
    if normalized.split("@", 1)[1] in DISPOSABLE_DOMAINS:
        raise ValueError("Please use a permanent email address.")
    return normalized


def _paragraph(content: str, margin: str = "0 0 16px") -> str:
    return (
        f'<p style="margin: {margin}; font-size: {_BODY_FONT_SIZE}; '
        f'line-height: {_BODY_LINE_HEIGHT};">{content}</p>'
    )


def _personal_email_shell(content: str, preheader: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Conduence</title>
  </head>
  <body style="margin: 0; padding: 0; background-color: #ffffff;">
    <div style="display: none; max-height: 0; overflow: hidden; opacity: 0;">
      {preheader}
    </div>
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
      <tr>
        <td style="padding: 20px; font-family: Arial, Helvetica, sans-serif; color: #111111; font-size: {_BODY_FONT_SIZE}; line-height: {_BODY_LINE_HEIGHT};">
          {content}
        </td>
      </tr>
    </table>
  </body>
</html>"""


def build_welcome_email() -> EmailBody:
    text = """Hey,

My name is Sarthak. I'm building Conduence.

We started Conduence because we wanted a better way to trade prediction markets with AI agents.
A platform where traders can orchestrate AI agents that learn their perspective and mirror their reasoning.

P.S.: Why did you sign up? What brought you here?

Hit "Reply" and let me know. I read and reply to every email.

Cheers,
Sarthak"""

    body = f"""
      {_paragraph("Hey,")}
      {_paragraph("My name is Sarthak. I'm building Conduence.")}
      {_paragraph(
        '''We started Conduence because we wanted a better way to trade prediction markets with AI agents.<br />
        A platform where traders can orchestrate AI agents that learn their perspective and mirror their reasoning.'''
      )}
      {_paragraph("<strong>P.S.: Why did you sign up? What brought you here?</strong>")}
      {_paragraph('Hit "Reply" and let me know. I read and reply to every email.')}
      <p style="margin: 0; font-size: {_BODY_FONT_SIZE}; line-height: {_BODY_LINE_HEIGHT};">
        Cheers,<br />
        Sarthak
      </p>
    """
    return EmailBody(
        html=_personal_email_shell(body, "Welcome to Conduence. You're on the waitlist."),
        text=text,
    )


def build_notification_email(email: str) -> EmailBody:
    safe_email = html.escape(email, quote=True)
    text = f"""New waitlist signup

Email: {email}

Conduence waitlist notification"""

    body = f"""<!DOCTYPE html>
<html lang="en">
  <body style="margin: 0; padding: 20px; font-family: Arial, Helvetica, sans-serif; color: #111111; font-size: {_BODY_FONT_SIZE}; line-height: {_BODY_LINE_HEIGHT};">
    <h1 style="font-size: 18px; margin: 0 0 12px; font-weight: 600;">New waitlist signup</h1>
    <p style="margin: 0;"><strong>Email:</strong> <a href="mailto:{safe_email}">{safe_email}</a></p>
    <p style="margin: 16px 0 0; font-size: {_SECONDARY_FONT_SIZE}; color: #666666;">Conduence waitlist notification</p>
  </body>
</html>"""
    return EmailBody(html=body, text=text)


async def send_waitlist_emails(
    email: str,
    api_key: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Send the welcome and the team notification in parallel. Raises
    ``httpx.HTTPError`` if either request fails or Resend refuses it."""
    welcome = build_welcome_email()
    notification = build_notification_email(email)
    messages: list[dict[str, Any]] = [
        {
            "from": SARTHAK_FROM,
            "to": email,
            "reply_to": CONTACT_EMAIL,
            "subject": "Welcome to Conduence!",
            "html": welcome.html,
            "text": welcome.text,
            "headers": {"X-Entity-Ref-ID": f"waitlist-welcome-{uuid.uuid4().hex}"},
            "tags": [{"name": "category", "value": "waitlist-welcome"}],
        },
        {
            "from": NOREPLY_FROM,
            "to": TEAM_NOTIFICATION_RECIPIENTS,
            "reply_to": email,
            "subject": "New Conduence waitlist signup",
            "html": notification.html,
            "text": notification.text,
            "tags": [{"name": "category", "value": "waitlist-notification"}],
        },
    ]
    async with httpx.AsyncClient(
        timeout=15.0,
        trust_env=False,
        transport=transport,
        headers={"Authorization": f"Bearer {api_key}"},
    ) as client:
        responses = await asyncio.gather(
            *(client.post(RESEND_EMAILS_URL, json=message) for message in messages)
        )
    for response in responses:
        response.raise_for_status()
