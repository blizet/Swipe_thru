"""Signed-in profile fields the shell reads on every session.

The avatar is chosen once, inside ``ensure_user_profile``, and this route
only reports the stored id.
"""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import AuthedUser, Depends, JSONResponse, get_current_user

router = APIRouter()


@router.get("/api/profile")
def profile(user: AuthedUser = Depends(get_current_user)):
    """Return the avatar assigned to this account. Does not reassign it."""
    from storage.user_profile_store import (
        avatar_id_for_user,
        coerce_avatar_id,
        ensure_user_profile,
    )

    row = ensure_user_profile(user, touch_only=True) or {}
    avatar_id = coerce_avatar_id(row.get("avatar_id"))
    if avatar_id is None:
        avatar_id = avatar_id_for_user(user.user_id)
    return JSONResponse({"avatar_id": avatar_id})
