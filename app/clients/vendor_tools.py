"""The control plane's one door to vendor tools.

Brainstorm evidence, the markets desk (``agents.predexon_mcp``), live marks
and wallet reconcile all run vendor tools through :func:`call_provider_tool`.
The tool runs in this process with this process's credentials, as the same
function Unified MCP would run (``vendors.catalog``): no MCP hop and no
dependency on the MCP deployment for anything the frontend waits on.

A failed call is retried once, and only when its envelope says the failure
could clear on its own (``vendors.transport.is_retryable``): a timeout, a
dropped connection or a 5xx. Nothing here sets a deadline; the vendor HTTP
clients own the only request timeout.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from clients.polymarket_public import aclose_polymarket_public_client
from core.telemetry import Timer, record_tool_call, traced_span_async
from vendors import transport
from vendors.catalog import call_vendor_tool, provider_for
from vendors.envelope import aclose_six551_client
from vendors.ownership import CONTROL_PLANE, allowed_tools, missing_credentials, transport_limits
from vendors.predexon.client import aclose_predexon_client

logger = logging.getLogger(__name__)

_CONTROL_PLANE_TOOLS = allowed_tools(CONTROL_PLANE)


def configure_control_plane_vendors() -> dict[str, tuple[str, ...]]:
    """Startup: install the ownership table's breakers and concurrency caps,
    and report every vendor that has no credential here.

    Not fatal — a vendor without a key fails its own tools with a clear
    envelope while the rest of the API serves — but each gap is logged once,
    with the variables that would close it.
    """
    transport.configure(transport_limits(CONTROL_PLANE))
    missing = missing_credentials(CONTROL_PLANE)
    for provider, names in missing.items():
        logger.warning(
            "vendor %s has no credential on the control plane; set one of %s",
            provider,
            ", ".join(names),
        )
    return missing


async def aclose_vendor_clients() -> None:
    """Shutdown: drain every pooled vendor client."""
    from vendors.http import aclose_clients as aclose_venue_clients

    for close in (
        aclose_predexon_client,
        aclose_six551_client,
        aclose_polymarket_public_client,
        aclose_venue_clients,
    ):
        try:
            await close()
        except Exception:  # noqa: BLE001 - one pool failing to close must not skip the rest
            logger.exception("vendor client shutdown failed: %s", close.__name__)


def _refused(name: str) -> dict[str, Any]:
    return {
        "tool": name or "unknown",
        "success": False,
        "data": None,
        "error": f"tool {name} is not available to the control plane",
    }


async def _call_direct(name: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await call_vendor_tool(name, args)
    if not isinstance(result, dict):
        return {"tool": name, "success": False, "data": None, "error": "invalid tool result"}
    # JSON types only — no aliasing of objects a vendor module keeps in its
    # response cache for later callers.
    return json.loads(json.dumps(result, default=str))


async def call_provider_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one vendor tool for the control plane. Never raises for a vendor
    or transport failure: every outcome is a tool envelope."""
    tool_name = str(name or "").strip()
    args = arguments if isinstance(arguments, dict) else {}
    if tool_name not in _CONTROL_PLANE_TOOLS:
        return _refused(tool_name)
    timer = Timer()
    async with traced_span_async(
        "conduence.tool.call",
        {
            "conduence.tool.name": tool_name,
            "conduence.tool.transport": "direct",
            "conduence.tool.provider": provider_for(tool_name) or "",
        },
    ):
        result = await _call_direct(tool_name, args)
        if result.get("retryable"):
            await transport.pause_before_retry()
            result = await _call_direct(tool_name, args)
        record_tool_call(
            tool=tool_name,
            success=bool(result.get("success")),
            duration_ms=timer.ms(),
            arguments=args,
            error=str(result.get("error") or ""),
            transport="direct",
        )
    return result
