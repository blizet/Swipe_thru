"""Orchestrator-owned tool plumbing that is *not* part of the Unified MCP contract.

The shared contract — the tool schema and the HTTP client that executes it —
lives in the top-level ``unified_mcp`` package, because the API and Brainstorm
depend on it too and should not have to import orchestrator internals to reach
it. What stays here is used only by the wake loop:

- ``memory_tools`` — Zep graph reads, in-process; not Unified MCP and not gated
  by the MCP allowlist
- ``tool_observations`` — compaction of a raw result into a salient summary +
  fingerprint. The full result is kept by ``loop.state.EvidenceStore``; this is
  only for indexing and dedupe.
- ``envelope`` — the pure ``ok`` / ``err`` result shape those helpers build,
  with no provider clients behind it.

Tool *planning* lives in ``loop.context`` / ``loop.toolplan``, not here.
"""
