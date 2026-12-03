"""Streamable-HTTP-compatible tool server wrapping unified_mcp callables.

Exposes:
- GET  /health
- GET  /tools           — tool manifest
- POST /tools/call      — execute one tool (requires capability token)
"""
from __future__ import annotations

from core.telemetry import enable_traceability, set_span_attrs

enable_traceability(service_name="conduence-unified-mcp")

import asyncio
import logging
import os
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from unified_mcp.manifest import (
    TOOL_MANIFEST,
    TOOL_NAMES,
    tool_manifest_catalog,
    tool_timeout_band,
)
# Import the verifier directly, not via sandbox.manager: that module pulls
# AgentConfig and would drag the whole orchestrator loop into this image.
from contracts.security.capability_tokens import verify_capability_token
from resource_usage import ProcessUsageSampler
from registry import call_unified_tool
from vendors.envelope import timed_out

logger = logging.getLogger(__name__)

SERVICE_TOKEN = (
    os.getenv("UNIFIED_MCP_SERVICE_TOKEN")
    or os.getenv("BL_API_KEY")
    or ""
).strip()

_PROCESS_USAGE = ProcessUsageSampler("unified_mcp_function")


def _deadline_for(name: str) -> float:
    """The server's deadline for one tool's band.

    The heavy and research defaults sit under the worker client's for the same
    band (``unified_mcp.client.mcp_tool_timeout_s``), so the worker reads this
    server's structured timeout instead of its own: heavy is 11s against the
    client's 12s, with find_markets' own 10s inner deadline under both. The fast
    and standard defaults equal the client's, so there either may fire first.

    Heavy was 7s. Roughly one find_markets call in ten still came back empty at
    that deadline — a discovery miss is a wake with nothing to price — so the
    whole chain moved up together, keeping its order.
    """
    defaults = {
        "fast": 2,
        "standard": 3.0,
        "heavy": 11.0,
        "research": 12.0,
    }
    band = tool_timeout_band(name)
    try:
        value = float(os.getenv(f"MCP_SERVER_TIMEOUT_{band.upper()}_S") or defaults[band])
    except ValueError:
        value = defaults[band]
    return max(0.5, value)

app = FastAPI(title="Conduence Unified MCP")


def _extract_bearer(authorization: str | None) -> str:
    raw = (authorization or "").strip()
    if raw.startswith("Bearer "):
        return raw[7:].strip()
    return ""


def _require_service_or_capability(
    authorization: str | None,
    *,
    capability_header: str | None = None,
) -> tuple[str, set[str] | None]:
    """Return (agent_id, allowed_tools). allowed_tools None = unrestricted service.

    Prefer ``X-Conduence-Capability-Token`` when present so Blaxel gateways can
    consume ``Authorization`` / ``X-Blaxel-Authorization`` for their own JWT
    while the app still enforces the HMAC allowlist.
    """
    candidates = [
        (capability_header or "").strip(),
        _extract_bearer(authorization),
    ]
    for token in candidates:
        if not token:
            continue
        if SERVICE_TOKEN and token == SERVICE_TOKEN:
            return "service", None
        verified = verify_capability_token(token)
        if verified is not None:
            return verified[0], verified[1]
    if not any(candidates):
        raise HTTPException(status_code=401, detail="missing bearer token")
    raise HTTPException(status_code=401, detail="invalid capability token")


def _deadline_result(name: str) -> dict[str, Any]:
    """The envelope for a call this server cut at its band deadline.

    A timeout is never a success. Soft-timeout tools used to answer
    ``success: true, data: []`` here, which a caller reads as "searched and
    found nothing". The handler was cancelled, so nothing it held survives:
    a tool that wants to keep partial rows must return before this fires.
    """
    envelope = timed_out(name, reason="server_deadline")
    if name == "websearch":
        envelope.update(
            error="tool timeout",
            partial=True,
            note="server research deadline exceeded",
        )
    return envelope


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "tools": len(TOOL_MANIFEST)}


@app.get("/tools")
async def list_tools(
    authorization: str | None = Header(default=None),
    x_conduence_capability_token: str | None = Header(default=None),
) -> JSONResponse:
    _require_service_or_capability(
        authorization, capability_header=x_conduence_capability_token
    )
    return JSONResponse(tool_manifest_catalog())


@app.post("/tools/call")
async def call_tool(
    request: Request,
    authorization: str | None = Header(default=None),
    x_conduence_agent_id: str | None = Header(default=None),
    x_conduence_capability_token: str | None = Header(default=None),
) -> JSONResponse:
    agent_id, allowed = _require_service_or_capability(
        authorization, capability_header=x_conduence_capability_token
    )
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="invalid body")
    name = str(body.get("name") or "").strip()
    arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
    header_agent = (x_conduence_agent_id or "").strip()
    if allowed is not None and header_agent and header_agent != agent_id:
        raise HTTPException(status_code=403, detail="agent identity mismatch")
    if name and name not in TOOL_NAMES:
        return JSONResponse(
            {
                "tool": name,
                "success": False,
                "data": None,
                "error": f"unknown tool: {name}",
            },
            status_code=404,
        )
    if allowed is not None and name not in allowed:
        return JSONResponse(
            {
                "tool": name,
                "success": False,
                "data": None,
                "error": f"tool {name} is not available to this agent",
            },
            status_code=403,
        )
    usage_token = await _PROCESS_USAGE.begin()
    try:
        try:
            deadline = _deadline_for(name)
            result = await asyncio.wait_for(
                call_unified_tool(name, arguments, allowed=allowed),
                timeout=deadline,
            )
        except asyncio.TimeoutError:
            logger.warning("tool %s exceeded server deadline %.1fs", name, _deadline_for(name))
            result = _deadline_result(name)
    finally:
        resource_usage = await _PROCESS_USAGE.end(usage_token)
        set_span_attrs(
            {
                "conduence.cpu.measurement_scope": resource_usage.get("measurement_scope", ""),
                "conduence.cpu.user_ms": resource_usage.get("cpu_user_ms"),
                "conduence.cpu.system_ms": resource_usage.get("cpu_system_ms"),
                "conduence.cpu.total_ms": resource_usage.get("cpu_total_ms"),
                "conduence.cpu.allocation_method": resource_usage.get("allocation_method", ""),
            }
        )
    response = dict(result) if isinstance(result, dict) else {"data": result}
    response["resource_usage"] = resource_usage
    return JSONResponse(response)


def main() -> None:
    import uvicorn

    host = os.getenv("HOST") or "0.0.0.0"
    # Blaxel function runtime expects 80; local/dev can override via PORT.
    port = int(os.getenv("PORT") or "80")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
