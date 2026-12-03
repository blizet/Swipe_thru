"""POST one ``websearch`` call against the deployed Unified MCP.

Idempotent in the operator sense: re-running asks the same question again.
``--dry-run`` prints the planned request and exits without touching the network.

CI must not run this. It needs a live ``UNIFIED_MCP_URL`` and spends the
Exa search budget.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=True)
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "services" / "unified-mcp" / "src"))


def _arguments(*, query: str, queries: list[str], limit: int) -> dict[str, object]:
    """``queries`` when several questions were asked, else the single form."""
    if queries:
        return {"queries": queries, "limit": limit}
    return {"query": query, "limit": limit}


def _plan(*, query: str, queries: list[str], limit: int) -> dict[str, object]:
    url = (os.getenv("UNIFIED_MCP_URL") or "").rstrip("/")
    return {
        "method": "POST",
        "url": f"{url}/tools/call" if url else "(UNIFIED_MCP_URL unset)",
        "body": {
            "name": "websearch",
            "arguments": _arguments(query=query, queries=queries, limit=limit),
        },
        "UNIFIED_MCP_URL_set": bool(url),
        "UNIFIED_MCP_SERVICE_TOKEN_set": bool(
            (os.getenv("UNIFIED_MCP_SERVICE_TOKEN") or "").strip()
        ),
        "MCP_GATEWAY_TOKEN_set": bool((os.getenv("MCP_GATEWAY_TOKEN") or "").strip()),
        "EXA_API_KEY": "MCP-only (not read by this script)",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--query", default="OPEC supply")
    parser.add_argument(
        "--queries",
        action="append",
        default=[],
        metavar="QUESTION",
        help="repeatable — search several questions in ONE MCP call; "
        "overrides --query. Use this to verify a deployed MCP accepts "
        "`queries` before the orchestrator starts emitting it.",
    )
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args()
    plan = _plan(query=args.query, queries=args.queries, limit=args.limit)
    print(json.dumps(plan, indent=2))
    if args.dry_run:
        return
    if not plan["UNIFIED_MCP_URL_set"]:
        raise SystemExit("UNIFIED_MCP_URL is required")
    from unified_mcp.client import call_service_tool

    result = asyncio.run(
        call_service_tool(
            "websearch",
            _arguments(query=args.query, queries=args.queries, limit=args.limit),
        )
    )
    data = result.get("data") if isinstance(result.get("data"), dict) else None
    items = data.get("items") if isinstance(data, dict) else None
    urls = [
        str(row.get("url") or "")
        for row in (items or [])
        if isinstance(row, dict) and str(row.get("url") or "").strip()
    ]
    excerpts = [
        str(row.get("content") or "").strip()
        for row in (items or [])
        if isinstance(row, dict) and str(row.get("content") or "").strip()
    ]
    summary = {
        "tool": result.get("tool"),
        "success": bool(result.get("success")),
        "error": result.get("error"),
        "partial": bool(result.get("partial")),
        "source_count": len(urls),
        "excerpt_count": len(excerpts),
        "questions_asked": (data.get("queries") if isinstance(data, dict) else None)
        or ([args.query] if not args.queries else args.queries),
        "urls": urls[:8],
    }
    print(json.dumps(summary, indent=2))
    if not result.get("success") or result.get("partial"):
        raise SystemExit(1)
    if not isinstance(data, dict) or not isinstance(items, list):
        raise SystemExit("malformed search package")
    if not urls:
        raise SystemExit("no retained source URL")
    if not excerpts:
        raise SystemExit("no retained highlight excerpts")


if __name__ == "__main__":
    main()
