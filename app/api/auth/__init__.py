"""Supabase-backed authentication for the Conduence server.

Exports the FastAPI dependency (`get_current_user`) plus helpers used by the
voice WebSocket route and tests. Supabase auth must be configured; the app no
longer falls back to a shared local user.
"""
from providers.supabase_auth import (
    AuthedUser,
    AuthError,
    auth_enabled,
    get_current_user,
    public_auth_config,
    resolve_user_from_token,
    verify_supabase_token,
)

__all__ = [
    "AuthedUser",
    "AuthError",
    "auth_enabled",
    "get_current_user",
    "public_auth_config",
    "resolve_user_from_token",
    "verify_supabase_token",
]
