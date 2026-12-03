"""Standby mitigation policy: keep this replica resident enough to be read.

``minScale=0`` is forced by tier quota (``minScale=1`` is rejected outright with
"Quota exceeded: 1/0 min_scale"), and the platform measures idleness by INBOUND
requests only. On 2026-09-20 that suspended the dispatcher between control-plane
pushes: its NewsLiquid socket stayed "connected" for 45 minutes and delivered
zero frames, while sockets opened elsewhere on the same token received every
``strategy.triggered`` in that window. The tell in the logs was the websocket's
30s keepalive firing only ever a few seconds after an inbound request, never on
its own schedule.

The loop that acts on this lives in ``main.py`` because it does I/O. Everything
here is pure so it can be asserted without importing that module — three Blaxel
services ship a ``main.py`` and the pythonpath resolves the name to whichever
comes first, so ``import main`` in a test is not this service.
"""
from __future__ import annotations

import hashlib
import os
from typing import Any, Mapping

#: Blaxel's idle window is ~5s. Ping well inside it, and keep the timeout
#: strictly under the interval so a slow ping cannot stack into the next tick.
DEFAULT_INTERVAL_S = 2.0
DEFAULT_TIMEOUT_S = 1.5
MIN_INTERVAL_S = 1.0
MAX_INTERVAL_S = 4.0
#: A timeout may never consume more than this share of one interval.
TIMEOUT_INTERVAL_RATIO = 0.8


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float((env.get(name) or "").strip() or default)
    except ValueError:
        return default


def heartbeat_enabled(env: Mapping[str, str] | None = None) -> bool:
    raw = (_env(env).get("SELF_HEARTBEAT_ENABLED") or "true").strip().lower()
    return raw not in ("0", "false", "no")


def heartbeat_interval_s(env: Mapping[str, str] | None = None) -> float:
    """Seconds between self-pings, clamped into the window that works.

    Unlike the orchestrator worker's copy of this mitigation, the caller never
    gates on "am I busy": the worker is woken by the inbound ``/wake`` that ends
    its idleness, and nothing wakes this service. Everything it reacts to
    arrives on an OUTBOUND socket the platform does not count as activity, so
    the idle dispatcher is exactly the one that must not be suspended.
    """
    n = _float(_env(env), "SELF_HEARTBEAT_INTERVAL_S", DEFAULT_INTERVAL_S)
    return max(MIN_INTERVAL_S, min(n, MAX_INTERVAL_S))


def heartbeat_timeout_s(env: Mapping[str, str] | None = None) -> float:
    """Always strictly below ``heartbeat_interval_s`` — see TIMEOUT_INTERVAL_RATIO."""
    n = _float(_env(env), "SELF_HEARTBEAT_TIMEOUT_S", DEFAULT_TIMEOUT_S)
    ceiling = heartbeat_interval_s(env) * TIMEOUT_INTERVAL_RATIO
    return max(0.5, min(n, ceiling))


def self_url(env: Mapping[str, str] | None = None) -> str:
    """This service's own public endpoint — the deploy writes it back here."""
    return (_env(env).get("EVENT_DISPATCHER_URL") or "").strip().rstrip("/")


#: Tried in order. More than one name because the platform reserves the ``BL_``
#: prefix for its own SDK injection, so a ``BL_API_KEY`` that the deploy
#: allowlists is not guaranteed to survive into the runtime environment — and a
#: heartbeat with no credential is a 401 at the gateway, which earns no activity
#: credit and leaves the replica exactly as suspended as it was.
TOKEN_ENV_NAMES = ("SELF_HEARTBEAT_TOKEN", "MCP_GATEWAY_TOKEN", "BL_API_KEY")


def gateway_token(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """The first credential this runtime actually has, and which name it came
    from. The name is what ``auth_fingerprint`` reports, so a 401 is diagnosable
    without shelling into the replica."""
    source = _env(env)
    for name in TOKEN_ENV_NAMES:
        token = (source.get(name) or "").strip()
        if token:
            return token, name
    return "", "none"


def gateway_headers(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Authenticate the ping through the Blaxel public gateway.

    The gateway rejects an otherwise healthy ``/health`` before it reaches this
    replica unless it can resolve the workspace and authenticate the caller, and
    a rejected request is not the inbound traffic this mitigation needs. Both
    header spellings are sent because both are accepted and which one the edge
    honours is not ours to depend on.
    """
    token, _ = gateway_token(env)
    if not token:
        return {}
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Blaxel-Authorization": f"Bearer {token}",
    }
    workspace = (_env(env).get("BL_WORKSPACE") or "").strip()
    if workspace:
        headers["X-Blaxel-Workspace"] = workspace
    return headers


def auth_fingerprint(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Enough to tell a stripped credential from a rejected one, and nothing
    more. ``sha8`` is 8 hex of SHA-256: it compares against a known token
    without putting the token in a health response or a log line."""
    token, source = gateway_token(env)
    return {
        "source": source,
        "len": len(token),
        "sha8": hashlib.sha256(token.encode()).hexdigest()[:8] if token else "",
    }


def is_own_health_poll(args: Any) -> bool:
    """Whether one uvicorn access record is the heartbeat's own successful poll.

    At a ~2s interval those are ~40k lines a day, which buries the lines an
    incident needs — the ones that made the suspension visible in the first
    place. Every other route, and any non-200 on ``/health``, must stay.
    ``args`` is uvicorn's access tuple: (client, method, path, http_version,
    status).
    """
    if not isinstance(args, tuple) or len(args) < 5:
        return False
    return str(args[1]) == "GET" and str(args[2]) == "/health" and str(args[4]) == "200"
