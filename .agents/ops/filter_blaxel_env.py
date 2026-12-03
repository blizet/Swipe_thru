"""Build a least-privilege env file for one Blaxel service.

The operator keeps one root ``.env``. This script copies only the allowlisted
keys for ``mcp``, ``event-dispatcher``, or ``orchestrator``.
``--dry-run`` prints the selected names and never values.

``EXA_API_KEY`` belongs to Unified MCP and the control plane (which is not
deployed here and reads the root ``.env``). Do not copy it onto the event
dispatcher or the orchestrator.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SHARED = (
    "BL_WORKSPACE",
    "BL_API_KEY",
    "CONDUENCE_MCP_SIGNING_SECRET",
)

MCP_KEYS = SHARED + (
    "PREDEXON_API_KEY",
    "SIX551_TOKEN",
    "OPENNEWS_TOKEN",
    "OPENTWITTER_TOKEN",
    "TWITTER_TOKEN",
    "UNIFIED_MCP_SERVICE_TOKEN",
    "EXA_API_KEY",
    "MCP_TIMEOUT_FAST_S",
    "MCP_TIMEOUT_STANDARD_S",
    "MCP_TIMEOUT_HEAVY_S",
    "MCP_TIMEOUT_RESEARCH_S",
    "MCP_SERVER_TIMEOUT_FAST_S",
    "MCP_SERVER_TIMEOUT_STANDARD_S",
    "MCP_SERVER_TIMEOUT_HEAVY_S",
    "MCP_SERVER_TIMEOUT_RESEARCH_S",
    "FIND_MARKETS_DEADLINE_S",
    "PREDEXON_HTTP_TIMEOUT_S",
    "EXA_HTTP_TIMEOUT_S",
    "SIX551_HTTP_TIMEOUT_S",
    "OPENNEWS_API_BASE",
    "SIX551_API_BASE",
    "OPENNEWS_MAX_ROWS",
)

# conduence-event-dispatcher: the NewsLiquid sockets, the leader lease, every
# in-memory map, the free-slot table, the per-agent queues and wake dispatch.
#
# One grant where there were once two services; the keys only the deleted
# services needed are gone rather than merged.
#
# This service does parse untrusted external input (NewsLiquid WSS frames) and it
# does hold SUPABASE_SERVICE_ROLE_KEY. That is the cost of consolidating, and it
# is why the audit write is the only database traffic left on the event path:
# the narrower the use, the shorter the list of things a parser bug could reach.
#
# Absent on purpose, though the image can still import the code that reads them:
# STRIPE_SECRET_KEY, ZEP_*, AZURE_*, UNIFIED_MCP_*, MCP_GATEWAY_TOKEN,
# EXA_API_KEY. The env allowlist is the live boundary until the COPY allowlist in
# tests/contract/test_service_isolation.py closes the gap structurally.
EVENT_DISPATCHER_KEYS = SHARED + (
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "CONDUENCE_WAKE_AUTH_TOKEN",
    "CONTROL_PLANE_URL",
    # The dispatcher gives this URL to every trusted worker so completion
    # reports can release capacity immediately instead of waiting for a poll.
    "EVENT_DISPATCHER_URL",
    "EVENT_DISPATCHER_AUTH_TOKEN",
    "INGESTION_AUTH_TOKEN",
    # Gateway credential for the self-heartbeat, and only that. The platform
    # strips the reserved ``BL_`` namespace out of the runtime environment, so
    # the allowlisted BL_API_KEY does not survive into the replica: the ping
    # went out unauthenticated, the gateway answered 401, and a rejected ping
    # never reaches the process it is supposed to keep resident. The worker's
    # copy of this mitigation works only because MCP_GATEWAY_TOKEN carries no
    # such prefix. This service is deliberately denied that token (it grants
    # MCP), hence a second name for the same workspace key.
    "SELF_HEARTBEAT_TOKEN",
    # NewsLiquid ingress
    "SIX551_TOKEN",
    "OPENNEWS_TOKEN",
    "OPENTWITTER_TOKEN",
    "NEWSLIQUID_WSS_URL",
    "OPENNEWS_WSS_URL",
    "NEWSLIQUID_WSS_CONNECTIONS",
    "INGESTION_WSS_MAX_CONN_AGE_S",
    "INGESTION_WSS_SILENCE_RECYCLE_S",
    # In-memory queues, executors and the occupancy poll
    "DISPATCH_QUEUE_MAX_PER_AGENT",
    "DISPATCH_QUEUE_MAX_AGE_S",
    "DISPATCH_EXECUTORS",
    "AGENT_DEFAULT_MAX_SLOTS",
    "OCCUPANCY_POLL_SECONDS",
    "ROUTE_RECONCILE_SECONDS",
    # On-demand config repair, and the gates before an agent is reported
    # unservable. CONTROL_PLANE_URL / CONDUENCE_WAKE_AUTH_TOKEN above are
    # what the report itself uses.
    "CONFIG_REPAIR_COOLDOWN_S",
    "CONFIG_REPAIR_MIN_INTERVAL_S",
    "CONFIG_REPAIR_TIMEOUT_S",
    "CONFIG_REPAIR_BOOT_GRACE_S",
    "AGENT_UNSERVABLE_REPORT_ENABLED",
    "AGENT_UNSERVABLE_REPORT_COOLDOWN_S",
    "AGENT_UNSERVABLE_MAX_PER_RUN",
    "AGENT_UNSERVABLE_MAX_FRACTION",
    # Fleet
    "SANDBOX_POOL_ENABLED",
    "SANDBOX_POOL_SIZE",
    "SANDBOX_BOOK_POOL_SIZE",
    "SANDBOX_POOL_SLOTS_PER_SANDBOX",
    "SANDBOX_POOL_MEMORY_MB",
    "SANDBOX_POOL_REGION",
    "SANDBOX_POOL_IMAGE",
    "SANDBOX_POOL_NAME_PREFIX",
    # The dispatcher is the pool fleet's creator: _apply_signing_and_tracing
    # (app/orchestrator/sandbox/manager.py) stamps these onto every pool VM's
    # creation env. Absent here, the whole fleet runs without LangSmith traces.
    "LANGSMITH_API_KEY",
    "LANGSMITH_PROJECT",
    # Everything below is the same story as LANGSMITH_* above, and is granted
    # for the same reason: _shared_sandbox_env reads these from the creating
    # process and _sandbox_create_payload DROPS empty values, so a key missing
    # here is not blank in the sandbox -- it is absent. Provisioning moved from
    # the control plane (which holds all of them) into this service, and the
    # credentials did not move with it.
    #
    # The Azure pair is what broke first: the worker built its Foundry client
    # with api_key="", and because that client is the OpenAI SDK pointed at a
    # Foundry endpoint, every wake died on the SDK's own generic
    # "Missing credentials ... set OPENAI_API_KEY" -- which reads like the code
    # wants OpenAI, and does not.
    #
    # MCP_GATEWAY_TOKEN is deliberately NOT here. It grants MCP, this service
    # is denied it on purpose, and _sandbox_mcp_env already falls back to
    # SELF_HEARTBEAT_TOKEN (same workspace key, unstripped name) to stamp a
    # working gateway credential onto each VM.
    "AZURE_AI_FOUNDRY_API_KEY",
    "AZURE_AI_FOUNDRY_ENDPOINT",
    "AI_MODEL",
    "LLM_PROVIDER",
    "ZEP_API_KEY",
    # MCP_URL is read at import in manager.py; without it every pool VM is
    # created pointing at an empty Unified MCP endpoint.
    "UNIFIED_MCP_URL",
    "LLM_GROK_STALL_TIMEOUT_S",
    "LLM_GPT_STALL_TIMEOUT_S",
    "LLM_DEEPSEEK_STALL_TIMEOUT_S",
    "LLM_STALL_TIMEOUT_S",
    "LLM_CALL_CEILING_TIMEOUT_S",
    "MCP_TIMEOUT_FAST_S",
    "MCP_TIMEOUT_STANDARD_S",
    "MCP_TIMEOUT_HEAVY_S",
    "MCP_TIMEOUT_RESEARCH_S",
    "BLAXEL_WAKE_ENABLED",
    "BLAXEL_WAKE_TIMEOUT_S",
    "BLAXEL_ORCHESTRATOR_IMAGE",
    "BLAXEL_ORCHESTRATOR_REGION",
    "BLAXEL_ORCHESTRATOR_MEMORY_MB",
    "BILLING_ENFORCED",
    "CP_BILLING_ENFORCED",
    "REQUIRE_SUPABASE_ROUTES",
)

ORCHESTRATOR_KEYS = SHARED + (
    "CONDUENCE_WAKE_AUTH_TOKEN",
    "CONTROL_PLANE_URL",
    # Per-agent workers and pool workers share the same completion endpoint.
    "EVENT_DISPATCHER_URL",
    "ZEP_API_KEY",
    "UNIFIED_MCP_URL",
    "MCP_GATEWAY_TOKEN",
    "AZURE_AI_FOUNDRY_API_KEY",
    "AZURE_AI_FOUNDRY_ENDPOINT",
    "LLM_PROVIDER",
    "AI_MODEL",
    "BLAXEL_ORCHESTRATOR_IMAGE",
    "MCP_TIMEOUT_FAST_S",
    "MCP_TIMEOUT_STANDARD_S",
    "MCP_TIMEOUT_HEAVY_S",
    "MCP_TIMEOUT_RESEARCH_S",
    "LLM_GROK_STALL_TIMEOUT_S",
    "LLM_GPT_STALL_TIMEOUT_S",
    "LLM_DEEPSEEK_STALL_TIMEOUT_S",
    "LLM_STALL_TIMEOUT_S",
    "LLM_CALL_CEILING_TIMEOUT_S",
)

SERVICE_KEYS: dict[str, tuple[str, ...]] = {
    "mcp": MCP_KEYS,
    "event-dispatcher": EVENT_DISPATCHER_KEYS,
    "orchestrator": ORCHESTRATOR_KEYS,
}


def parse_env(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines. Last assignment wins. Comments and blanks skip."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def select_keys(source: dict[str, str], allowlist: tuple[str, ...]) -> dict[str, str]:
    return {key: source[key] for key in allowlist if key in source}


def render_env(selected: dict[str, str], allowlist: tuple[str, ...]) -> str:
    lines = [f"{key}={selected[key]}" for key in allowlist if key in selected]
    return "\n".join(lines) + ("\n" if lines else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", choices=sorted(SERVICE_KEYS), required=True)
    parser.add_argument("--source", type=Path, default=Path(".env"))
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not args.source.is_file():
        raise SystemExit(f"source env file not found: {args.source}")
    allowlist = SERVICE_KEYS[args.service]
    selected = select_keys(parse_env(args.source.read_text(encoding="utf-8")), allowlist)
    report = {
        "service": args.service,
        "source": str(args.source),
        "selected": [key for key in allowlist if key in selected],
    }
    print(json.dumps(report, indent=2))
    if args.dry_run:
        return 0
    out = args.out or Path(f".env.blaxel.{args.service}")
    out.write_text(render_env(selected, allowlist), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
