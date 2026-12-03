"""Canonical chat-mode names with backwards-compatible legacy aliases."""
from __future__ import annotations

BRAINSTORM_MODE = "brainstorm"
SHAPE_MODE = "shape"


def normalize_chat_mode(mode: str | None) -> str:
    """Return a canonical Desk mode while preserving non-Desk mode values.

    ``discussion`` and ``training`` are accepted only as read compatibility for
    existing URLs, browser storage, and older clients. Legacy Markets desk
    names (``tools`` / ``polymarket`` / ``wallets``) map to Brainstorm so
    stale clients do not keep a hidden desk path.
    """
    normalized = (mode or "").strip().lower()
    if normalized in {SHAPE_MODE, "training"}:
        return SHAPE_MODE
    if normalized in {
        BRAINSTORM_MODE,
        "discussion",
        "tools",
        "polymarket",
        "wallets",
    }:
        return BRAINSTORM_MODE
    return normalized
