"""Supabase JWT verification and the `get_current_user` FastAPI dependency.

Identity model
-------------
Supabase Auth (email/password + Google OAuth) is the source of truth for who
a user is. The browser sends the Supabase access token as a Bearer header on
every /api call; we verify it server-side. ``user_id`` is the canonical
Supabase auth UUID (the ``sub`` claim) — it is what every v2 schema table,
FK, and index keys on. The legacy ``sb-<uuid>`` form survives ONLY as the
Zep-side identity projection (``zep_user_id_for_sub``), which must stay
byte-stable so pre-migration Zep graphs keep their owners.

Two signing schemes are supported, matching what Supabase issues:
  - HS256 with the project's legacy JWT secret (``SUPABASE_JWT_SECRET``)
  - RS256/ES256 with the project's JWKS (new asymmetric signing keys),
    fetched from ``<SUPABASE_URL>/auth/v1/.well-known/jwks.json`` and cached.

When Supabase is not configured — or ``AUTH_DISABLED=1`` — requests are
rejected instead of falling back to a shared graph user.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request
from fastapi.exceptions import HTTPException

logger = logging.getLogger(__name__)

_JWT_LEEWAY_S = 30
_jwks_client = None  # lazily built jwt.PyJWKClient (caches keys internally)


class AuthError(Exception):
    """Raised when a token is missing, malformed, expired, or unverifiable."""


@dataclass(frozen=True)
class AuthedUser:
    """Resolved identity for one request.

    ``user_id`` is the canonical Supabase auth UUID (the token ``sub``) —
    the form every v2 schema table and FK keys on. Zep identities are
    projected from it via ``zep_user_id_for_sub`` at the Zep boundary only.
    """

    user_id: str
    email: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    claims: dict[str, Any] = field(default_factory=dict, repr=False)


def zep_user_id_for_sub(sub: str) -> str:
    """Legacy-stable Zep identity projection for a Supabase auth UUID.

    Zep users minted before the v2 DB rebuild carry ``sb-<uuid>`` handles;
    this projection must stay byte-stable so those graphs keep their owner.
    """
    return f"sb-{sub}"


def _supabase_url() -> str:
    return (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")


def _jwt_secret() -> str:
    return (os.getenv("SUPABASE_JWT_SECRET") or "").strip()


def auth_enabled() -> bool:
    """True when Supabase auth is fully configured and not explicitly disabled."""
    if (os.getenv("AUTH_DISABLED") or "").strip().lower() in {"1", "true", "yes"}:
        return False
    return bool(_jwt_secret() and _supabase_url() and (os.getenv("SUPABASE_ANON_KEY") or "").strip())


def public_auth_config() -> dict[str, Any]:
    """Auth block for GET /api/config — safe to expose to the browser."""
    return {
        "enabled": auth_enabled(),
        "supabase_url": _supabase_url() or None,
        "supabase_anon_key": (os.getenv("SUPABASE_ANON_KEY") or "").strip() or None,
    }


def _get_jwks_client():
    global _jwks_client
    if _jwks_client is None:
        import jwt

        url = _supabase_url()
        if not url:
            raise AuthError("SUPABASE_URL is not configured for JWKS verification.")
        _jwks_client = jwt.PyJWKClient(
            f"{url}/auth/v1/.well-known/jwks.json",
            cache_keys=True,
            lifespan=3600,
        )
    return _jwks_client


def _decode(token: str) -> dict[str, Any]:
    import jwt

    header = jwt.get_unverified_header(token)
    alg = str(header.get("alg") or "")

    if alg == "HS256":
        secret = _jwt_secret()
        if not secret:
            raise AuthError("Token is HS256 but SUPABASE_JWT_SECRET is not set.")
        return jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            audience="authenticated",
            leeway=_JWT_LEEWAY_S,
        )

    signing_key = _get_jwks_client().get_signing_key_from_jwt(token)
    return jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256", "ES256"],
        audience="authenticated",
        leeway=_JWT_LEEWAY_S,
    )


def verify_supabase_token(token: str) -> AuthedUser:
    """Verify a Supabase access token and return the resolved user."""
    token = (token or "").strip()
    if not token:
        raise AuthError("Missing access token.")
    try:
        claims = _decode(token)
    except AuthError:
        raise
    except Exception as exc:  # noqa: BLE001 — PyJWT raises many subclasses
        raise AuthError(f"Invalid access token: {exc}") from exc

    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise AuthError("Token has no subject claim.")

    meta = claims.get("user_metadata") or {}
    first_name = str(meta.get("first_name") or "").strip() or None
    last_name = str(meta.get("last_name") or "").strip() or None
    if not first_name and not last_name:
        full_name = str(meta.get("full_name") or meta.get("name") or "").strip()
        if full_name:
            parts = full_name.split()
            first_name = parts[0]
            if len(parts) > 1:
                last_name = " ".join(parts[1:])

    return AuthedUser(
        user_id=sub,
        email=str(claims.get("email") or "").strip() or None,
        first_name=first_name,
        last_name=last_name,
        claims=claims,
    )


def resolve_user_from_token(token: str | None) -> AuthedUser:
    """Resolve a raw token (header value or WS query param) to a user.

    Auth must be configured and the request must include a valid token.
    """
    if not auth_enabled():
        raise AuthError("Authentication is not configured.")
    if not token:
        raise AuthError("Authentication required.")
    return verify_supabase_token(token)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("Authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip() or None
    return None


async def get_current_user(request: Request) -> AuthedUser:
    """FastAPI dependency: resolve the authenticated user for this request."""
    try:
        return resolve_user_from_token(_bearer_token(request))
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
