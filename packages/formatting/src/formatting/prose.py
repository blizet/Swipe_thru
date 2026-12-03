"""Small prose-style helpers shared across chat modes.

Moved from app/core/prose_style.py per cleanup.md Phase 1. Standalone: no
app imports, copied into every Blaxel image that renders prose.
"""
from __future__ import annotations

WRITING_STYLE_NO_DASHES = (
    "Do not use hyphens or dashes ( - or — ) in answers or spoken output. "
    "Rephrase with commas, periods, or separate sentences instead."
)


def sanitize_prose_no_dashes(text: str) -> str:
    """Strip em/en dashes from user-facing prose while preserving minus signs."""
    if not text:
        return text
    text = text.replace(" — ", ". ")
    text = text.replace(" – ", ". ")
    return text.replace("—", ", ").replace("–", ", ")
