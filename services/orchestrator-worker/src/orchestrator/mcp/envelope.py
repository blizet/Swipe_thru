"""Minimal tool result envelopes for memory helpers (no provider clients).

The control plane must be able to build tool envelopes without importing the
Unified MCP provider package, which lives in ``services/unified-mcp`` and holds
vendor credentials. Provider-side code has its own copy of these helpers in
``envelope`` (in ``services/unified-mcp/src``) alongside the 6551 HTTP plumbing; the two
must stay byte-compatible in shape:

    {"tool": <name>, "success": bool, "data": ..., "error": str | None}
"""
from __future__ import annotations

from typing import Any


def ok(tool: str, data: Any) -> dict[str, Any]:
    return {"tool": tool, "success": True, "data": data, "error": None}


def err(tool: str, error: str) -> dict[str, Any]:
    return {"tool": tool, "success": False, "data": None, "error": error}
