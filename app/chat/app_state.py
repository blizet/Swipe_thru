"""Shared mutable state between server.py and voice_agent.py.

Kept in a separate module so neither file needs to import the other
(which would create a circular import).

Multi-tenant: every payload is stored on the owning user's `UserSession`
(see user_state.py). Callers must pass the authenticated user's Zep user id.
"""
from __future__ import annotations

from typing import Any

from chat.user_state import get_session


def _resolve(user_id: str):
    if not user_id:
        raise ValueError("user_id is required for per-user app state")
    return get_session(user_id)


def get_pending_voice_market_lookup(user_id: str) -> dict[str, Any] | None:
    return _resolve(user_id).pending_voice_market_lookup


def queue_voice_ui(result, user_id: str) -> None:
    """Queue a one-shot voice UI payload (markets, clarification chips, etc.)."""
    session = _resolve(user_id)
    if hasattr(result, "to_api_dict"):
        session.pending_voice_market_lookup = result.to_api_dict()
    elif isinstance(result, dict):
        session.pending_voice_market_lookup = result
    elif hasattr(result, "market_storage") and result.market_storage:
        session.pending_voice_market_lookup = {
            "action": getattr(result, "action", "market_lookup"),
            "markets": getattr(result, "markets", []),
            "sort_mode": getattr(result, "sort_mode", None),
        }


def clear_voice_ui(user_id: str) -> None:
    """Clear any queued voice UI payload."""
    _resolve(user_id).pending_voice_market_lookup = None
