"""Unified MCP contract: the tool schema, and the client that executes it.

This is the shared boundary between everything that *wants* a tool run and the
service that actually runs it. It lives in ``services/unified-mcp/src`` so the
control plane, the worker, and the MCP image import the same package.

- ``manifest`` — tool names, per-agent subsets, prompt catalogs. Schema only:
  no provider implementations and no vendor credentials, so it is safe to
  import from the API process and from the MCP service alike.
- ``client``   — ``call_agent_tool`` (per-agent, capability-token authorised)
  and ``call_service_tool`` (control-plane callers). Both POST to
  ``UNIFIED_MCP_URL``; there is no in-process fallback.

Provider implementations live beside this package in ``services/unified-mcp/src``
and are not importable as ``unified_mcp.*``. Orchestrator-owned MCP plumbing
that is *not* part of this contract (Zep memory reads, observation compaction)
stays in ``orchestrator.mcp``.
"""
from unified_mcp.manifest import (
    TOOL_MANIFEST,
    TOOL_NAMES,
    agent_tool_catalog,
    format_manifest_catalog,
    manifest_for_agent,
    tool_manifest_catalog,
    tools_for_names,
)

__all__ = [
    "TOOL_MANIFEST",
    "TOOL_NAMES",
    "agent_tool_catalog",
    "format_manifest_catalog",
    "manifest_for_agent",
    "tool_manifest_catalog",
    "tools_for_names",
]
