"""Shared bearer check for service-to-service routes.

The control plane, the event dispatcher and the worker each guard their
internal routes with one shared token. A service with no token configured used
to let every caller in; it now refuses (``UNCONFIGURED``) unless the operator
set ``ALLOW_UNAUTHENTICATED_INTERNAL=1`` on purpose, for a local run.
"""
from __future__ import annotations

import hmac
import os
from enum import Enum

OPT_OUT_ENV = "ALLOW_UNAUTHENTICATED_INTERNAL"


class AuthResult(str, Enum):
    OK = "ok"
    UNCONFIGURED = "unconfigured"
    DENIED = "denied"


def unauthenticated_allowed() -> bool:
    """Whether the operator explicitly opted out of service auth (local runs)."""
    return (os.getenv(OPT_OUT_ENV) or "").strip().lower() in {"1", "true", "yes"}


def startup_problem(service: str, token: str | None) -> str | None:
    """What to log at startup when ``service`` could not authenticate anyone.

    Every internal route of a service with no token answers 503, so a rollout
    that lacks the variable looks, from outside, like the service being down.
    """
    if (token or "").strip() or unauthenticated_allowed():
        return None
    return (
        f"{service} has no service token set, so every internal route will answer "
        f"503 until one is configured (or {OPT_OUT_ENV}=1 for a local run)"
    )


def check_bearer(expected_token: str | None, *presented: str | None) -> AuthResult:
    """Compare ``Bearer <token>`` against every presented header value.

    ``presented`` carries each header the caller may have used (a gateway can
    strip ``Authorization``, so callers repeat it in ``X-Conduence-Auth``).
    The comparison is constant time.
    """
    token = (expected_token or "").strip()
    if not token:
        return AuthResult.OK if unauthenticated_allowed() else AuthResult.UNCONFIGURED
    expected = f"Bearer {token}".encode("utf-8")
    matched = False
    for value in presented:
        candidate = (value or "").strip().encode("utf-8")
        # Evaluate every value so timing does not reveal which header matched.
        matched |= hmac.compare_digest(candidate, expected)
    return AuthResult.OK if matched else AuthResult.DENIED
