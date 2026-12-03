"""Shared Brainstorm UI payload builder for text chat and voice.

Keeps the client-rendered Brainstorm surfaces (live sources, thesis draft,
market cards, considered evidence) versioned alongside the durable assistant
turn in ``brainstorm_messages.ui_payload``.
"""
from __future__ import annotations

from typing import Any

BRAINSTORM_UI_PAYLOAD_KEYS = (
    "live_sources",
    "tool_usage",
    "market_cards",
    "thesis_draft",
    "considered_nodes",
    "considered_edges",
    "considered_node_names",
    "considered_edge_ids",
    # The focused memory search as Zep ran it, for the Evidence panel.
    "memory_search",
    # A market lookup's chips, its list, and a looked-up wallet's card.
    "pending_market_selection",
    "markets",
    "sort_mode",
    "wallet",
)


def brainstorm_ui_payload(response_payload: dict[str, Any]) -> dict[str, Any] | None:
    """Keep client-rendered Brainstorm data with its durable assistant turn."""
    data = {
        key: response_payload[key]
        for key in BRAINSTORM_UI_PAYLOAD_KEYS
        if key in response_payload
    }
    return {"version": 1, "data": data} if data else None
