"""Regression coverage for canonical Desk mode names."""
from __future__ import annotations


from chat.mode import normalize_chat_mode


def test_normalize_chat_mode_uses_canonical_desk_names() -> None:
    assert normalize_chat_mode("brainstorm") == "brainstorm"
    assert normalize_chat_mode("shape") == "shape"


def test_normalize_chat_mode_accepts_legacy_desk_aliases() -> None:
    assert normalize_chat_mode("discussion") == "brainstorm"
    assert normalize_chat_mode("training") == "shape"


def test_normalize_chat_mode_maps_legacy_markets_desk_to_brainstorm() -> None:
    assert normalize_chat_mode("tools") == "brainstorm"
    assert normalize_chat_mode("polymarket") == "brainstorm"
    assert normalize_chat_mode("wallets") == "brainstorm"


def test_normalize_chat_mode_preserves_non_desk_modes() -> None:
    assert normalize_chat_mode("agents") == "agents"
