"""Who an unsigned Brainstorm visitor is, and the per-hour brake on them.

Brainstorm needs no account. Three keys say who is asking: a signed cookie, a
keyed hash of the visitor's address and browser that outlives a cleared cookie,
and a keyed hash of the address alone that a changed browser string does not
escape. ``chat.guest_budget`` charges CP to each.

The address is believed only when it can be: either nothing stands in front of
the app, or the request carries the frontend's secret. Otherwise the visitor is
known by cookie alone, and the daily total is what bounds the rest.

The hourly cap here is only a brake on scripts. It is per address and lives in
this process: every replica keeps its own. The budget is the limit that counts.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from core import utc_clock

logger = logging.getLogger(__name__)

_GUEST_WINDOW = timedelta(hours=1)
_GUEST_DEFAULT_TURNS_PER_HOUR = 20
_GUEST_TRACKED_CLIENTS = 10_000
_guest_turns: dict[str, deque[datetime]] = {}

GUEST_USER_PREFIX = "guest-"

GUEST_COOKIE = "conduence_guest"
#: The longest a browser keeps a cookie. Its CP budget lasts exactly as long.
GUEST_COOKIE_MAX_AGE = timedelta(days=400)
#: Set by the frontend (``frontend/proxy.ts``) on requests it forwards.
EDGE_SECRET_HEADER = "x-conduence-edge"

_COOKIE_ID_RE = re.compile(r"[0-9a-f]{32}")
#: Signs when neither key is configured. Never leaves the process.
_PROCESS_KEY = secrets.token_bytes(32)
_warned_unverifiable = False


def env_count(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def env_flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def guest_voice_enabled() -> bool:
    """Guest voice is off unless switched on: voice is not metered in CP."""
    return env_flag("GUEST_VOICE_ENABLED")


def is_guest_user_id(user_id: str | None) -> bool:
    return str(user_id or "").startswith(GUEST_USER_PREFIX)


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuestIdentity:
    """``cookie_id`` is this browser's signed id. ``device_key`` and
    ``network_key`` are keyed hashes of the address, with and without the
    browser; neither is reversible. Both are ``None`` when the address could not
    be told, and the visitor is then known by cookie alone."""

    cookie_id: str
    device_key: str | None
    network_key: str | None
    #: The cookie to set, when the request carried no valid one.
    new_cookie: str | None


def _secret() -> bytes:
    """``GUEST_SESSION_SECRET``, or a key derived from the service-role key so
    that replicas and deploys agree without another secret to configure."""
    configured = (os.getenv("GUEST_SESSION_SECRET") or "").strip()
    if configured:
        return configured.encode("utf-8")
    service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if service_key:
        return hmac.new(service_key.encode("utf-8"), b"guest-session-v1", hashlib.sha256).digest()
    return _PROCESS_KEY


def _mac(label: str, value: str) -> str:
    return hmac.new(_secret(), f"{label}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()


def sign_cookie(cookie_id: str) -> str:
    return f"{cookie_id}.{_mac('cookie', cookie_id)}"


def read_cookie(value: str | None) -> str | None:
    """The id inside a cookie this server signed, else ``None``."""
    cookie_id, _, signature = str(value or "").partition(".")
    if not _COOKIE_ID_RE.fullmatch(cookie_id):
        return None
    if not hmac.compare_digest(_mac("cookie", cookie_id).encode(), signature.encode("utf-8")):
        return None
    return cookie_id


def _network(address: str) -> str:
    """One visitor's network: an IPv4 address, or an IPv6 /64, which one
    subscriber holds whole and can pick any address from."""
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False).network_address)
    return str(ip)


def guest_network_key(address: str) -> str:
    return _mac("network", _network(address))[:32]


#: Stands in for every visitor whose address cannot be told. Their cookie cannot
#: bound them: a caller that discards it, or collects fresh ones from the
#: cookie-issuing route, gets a new id each time and so a new allowance each
#: time. One shared key keeps them inside one network allowance and one hourly
#: brake instead, at the price that honest guests share it until the edge
#: secret is configured.
UNVERIFIED_NETWORK_KEY = _mac("network", "unverified")[:32]


def guest_device_key(*, headers: Any, client_address: str) -> str:
    """A keyed hash of the visitor's network, browser and first language.

    Only the first language: a private window sends a shortened list.
    """
    agent = str(headers.get("user-agent") or "").strip()
    language = str(headers.get("accept-language") or "").split(",")[0].split(";")[0]
    material = "\n".join([_network(client_address), agent, language.strip().lower()])
    return _mac("device", material)[:32]


def guest_identity(*, headers: Any, cookies: Any, peer_host: str | None) -> GuestIdentity:
    cookie_id = read_cookie(cookies.get(GUEST_COOKIE))
    new_cookie = None
    if cookie_id is None:
        cookie_id = uuid.uuid4().hex
        new_cookie = sign_cookie(cookie_id)
    address = trusted_address(headers=headers, peer_host=peer_host)
    return GuestIdentity(
        cookie_id=cookie_id,
        device_key=None
        if address is None
        else guest_device_key(headers=headers, client_address=address),
        network_key=UNVERIFIED_NETWORK_KEY if address is None else guest_network_key(address),
        new_cookie=new_cookie,
    )


def trusted_address(*, headers: Any, peer_host: str | None) -> str | None:
    """The visitor's address, or ``None`` when it cannot be told.

    ``GUEST_PROXY_HOPS`` counts the proxies that each append one entry to
    X-Forwarded-For. Entries left of theirs are client-supplied and forgeable,
    so the address is the one the outermost proxy appended. With no hops
    configured nothing stands in front of the app and the socket peer is it.

    With hops, the API host also answers the public, and a caller reaching it
    directly can write the whole header. So it is believed only on requests the
    frontend marked with ``GUEST_EDGE_SECRET``; without the secret, or without
    the mark, the address is not known.
    """
    hops = env_count("GUEST_PROXY_HOPS", 0)
    if not hops:
        return peer_host or "unknown"
    if not _came_through_edge(headers):
        return None
    forwarded = [
        part.strip()
        for part in (str(headers.get("x-forwarded-for") or "")).split(",")
        if part.strip()
    ]
    return forwarded[-hops] if len(forwarded) >= hops else None


def brake_key(identity: GuestIdentity) -> str:
    """What the hourly brake counts a visitor by: their network, or the shared
    unverified key when the address is not known. Never the socket peer (behind
    the proxies it is the same for everyone, so the whole site would count as one
    visitor) and never the cookie (a caller can mint as many as it likes)."""
    return identity.network_key or UNVERIFIED_NETWORK_KEY


def _came_through_edge(headers: Any) -> bool:
    global _warned_unverifiable
    expected = (os.getenv("GUEST_EDGE_SECRET") or "").strip()
    if not expected:
        if not _warned_unverifiable:
            _warned_unverifiable = True
            logger.warning(
                "GUEST_PROXY_HOPS is set but GUEST_EDGE_SECRET is not: guests cannot be "
                "told apart by address, so they all share one network allowance and "
                "one hourly brake until the secret is set"
            )
        return False
    given = str(headers.get(EDGE_SECRET_HEADER) or "").strip()
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


# ---------------------------------------------------------------------------
# Hourly brake
# ---------------------------------------------------------------------------


def guest_turn_available(client_key: str) -> bool:
    """Whether ``client_key`` has an hourly turn left. Counts nothing: a turn the
    budget refuses afterwards must not use one."""
    return _turns_this_hour(client_key) < env_count(
        "GUEST_BRAINSTORM_TURNS_PER_HOUR", _GUEST_DEFAULT_TURNS_PER_HOUR
    )


def claim_guest_turn(client_key: str) -> bool:
    """Record one guest turn for ``client_key``; False once the hour's cap is spent."""
    cap = env_count("GUEST_BRAINSTORM_TURNS_PER_HOUR", _GUEST_DEFAULT_TURNS_PER_HOUR)
    if _turns_this_hour(client_key) >= cap:
        return False
    _guest_turns[client_key].append(utc_clock.utc_now())
    return True


def _turns_this_hour(client_key: str) -> int:
    now = utc_clock.utc_now()
    if len(_guest_turns) > _GUEST_TRACKED_CLIENTS:
        idle = [
            key
            for key, turns in _guest_turns.items()
            if not turns or now - turns[-1] >= _GUEST_WINDOW
        ]
        for key in idle:
            del _guest_turns[key]
    turns = _guest_turns.setdefault(client_key, deque())
    while turns and now - turns[0] >= _GUEST_WINDOW:
        turns.popleft()
    return len(turns)
