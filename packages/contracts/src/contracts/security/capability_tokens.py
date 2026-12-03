"""HMAC capability tokens for MCP allowlist enforcement.

Moved from app/orchestrator/security/capability_tokens.py per cleanup.md
Phase 1: this is the versioned shared-security package, importable by the
control plane, the event dispatcher, and Unified MCP with no app imports.

Minted by the control plane (and by trigger ingestion on the wake path),
verified by the Blaxel-hosted Unified MCP server. Both sides must agree on the
exact wire format and on ``CONDUENCE_MCP_SIGNING_SECRET``, so this module is
deliberately dependency-free — stdlib only, no agent config, no persistence.

Wire format::

    <agent_id>|<exp_unix>|<comma-sorted-tools>|<hex-sha256-hmac>
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time

logger = logging.getLogger(__name__)

DEFAULT_TTL_S = 900
# Accept tokens that expired up to this many seconds ago (clock skew between
# control plane / sandbox / MCP hosts).
_EXPIRY_LEEWAY_S = 30


def _is_production() -> bool:
    for key in ("CONDUENCE_ENV", "ENVIRONMENT", "ENV"):
        val = (os.getenv(key) or "").strip().lower()
        if val in {"production", "prod"}:
            return True
    return False


def signing_secret() -> bytes:
    """Shared HMAC secret. ``BL_API_KEY`` is the legacy fallback."""
    raw = (
        os.getenv("CONDUENCE_MCP_SIGNING_SECRET")
        or os.getenv("BL_API_KEY")
        or ""
    ).strip()
    if not raw:
        if _is_production():
            raise RuntimeError(
                "CONDUENCE_MCP_SIGNING_SECRET is required in production "
                "(refusing hardcoded 'dev' fallback)"
            )
        logger.warning(
            "CONDUENCE_MCP_SIGNING_SECRET unset; using insecure 'dev' fallback"
        )
        raw = "dev"
    elif raw == "dev":
        if _is_production():
            raise RuntimeError(
                "CONDUENCE_MCP_SIGNING_SECRET must not be 'dev' in production"
            )
        logger.warning(
            "CONDUENCE_MCP_SIGNING_SECRET is the insecure 'dev' placeholder"
        )
    return raw.encode()


def mint_capability_token(
    *,
    agent_id: str,
    tool_catalog: list[str],
    ttl_s: int = DEFAULT_TTL_S,
) -> str:
    """Mint a short-lived HMAC capability token for MCP allowlist enforcement."""
    secret = signing_secret()
    exp = int(time.time()) + ttl_s
    tool_set = {t for t in (tool_catalog or []) if t}
    tools = ",".join(sorted(tool_set))
    body = f"{agent_id}|{exp}|{tools}"
    sig = hmac.new(secret, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}|{sig}"


def remint_capability_token(*, agent_id: str, tool_catalog: list[str]) -> str:
    """Mint a fresh wake-local capability token.

    Shared by the wake worker's initial mint (``_ensure_capability_token``,
    which also merges in envelope-carried tools) and the loop's per-pass
    refresh (``run.run_wake_loop``), so a wake running past the 900s TTL never
    has its MCP calls rejected mid-wake with ``invalid capability token``.

    Does not write ``AGENT_MCP_CAPABILITY_TOKEN`` into process env — concurrent
    wakes must keep tokens wake-local. Older call sites may still read the env
    as a fallback if something else set it.
    """
    return mint_capability_token(agent_id=agent_id, tool_catalog=sorted(set(tool_catalog)))


def verify_capability_token(token: str) -> tuple[str, set[str]] | None:
    """Return ``(agent_id, allowed_tools)`` for a valid token, else ``None``."""
    secret = signing_secret()
    parts = (token or "").split("|")
    if len(parts) != 4:
        return None
    agent_id, exp_s, tools_s, sig = parts
    body = f"{agent_id}|{exp_s}|{tools_s}"
    expected = hmac.new(secret, body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        # ±30s leeway: accept slightly-expired tokens (and not-yet-valid is N/A
        # since we only store an expiry, not an nbf).
        if int(exp_s) < int(time.time()) - _EXPIRY_LEEWAY_S:
            return None
    except ValueError:
        return None
    tools = {t for t in tools_s.split(",") if t}
    return agent_id, tools
