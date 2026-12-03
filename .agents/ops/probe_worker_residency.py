"""Check that a ``keepAlive`` process holds a pool sandbox out of standby.

The worker holds one such process while it is busy (``worker._keepalive_tick``):
Blaxel puts a sandbox in standby ~15 s after it loses its active inbound
connections, and a wake waiting on an outbound model call has none. This probe
verifies the mechanism on one sandbox, with no other traffic to it:

1. start a named ``keepAlive`` process (``sleep``) through the sandbox-api;
2. read the sandbox ``state`` from the Blaxel control API (not inbound to the
   sandbox) for ``--hold-s`` seconds and require ``RUNNING`` throughout;
3. kill the process and require ``STANDBY`` within ``--release-s`` seconds.

Idempotent: the process name is fixed and any leftover copy is killed first.
``--dry-run`` prints the plan and sends nothing. Pick an idle node: the probe
cannot tell its own keep-alive from a running wake's.

CI must not run this. It needs ``BL_API_KEY``/``BL_WORKSPACE`` and a live pool.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=True)

PROCESS_NAME = "conduence-residency-probe"
API = "https://api.blaxel.ai/v0"


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {os.getenv('BL_API_KEY') or ''}",
        "X-Blaxel-Workspace": os.getenv("BL_WORKSPACE") or "",
    }


def _plan(sandbox: str, hold_s: int, release_s: int) -> dict[str, object]:
    return {
        "sandbox": sandbox,
        "steps": [
            f"GET {API}/sandboxes/{sandbox} (resolve the sandbox-api URL)",
            f"DELETE <sandbox-api>/process/{PROCESS_NAME}/kill (leftover, ignored if absent)",
            f"POST <sandbox-api>/process name={PROCESS_NAME} keepAlive=true "
            f"timeout={hold_s + 60} command='sleep {hold_s + 60}'",
            f"poll {API}/sandboxes/{sandbox} state for {hold_s}s: must stay RUNNING",
            f"DELETE <sandbox-api>/process/{PROCESS_NAME}/kill",
            f"poll state for up to {release_s}s: must reach STANDBY",
        ],
        "credentials_present": bool(os.getenv("BL_API_KEY") and os.getenv("BL_WORKSPACE")),
    }


async def _state(client: httpx.AsyncClient, sandbox: str) -> str:
    res = await client.get(f"{API}/sandboxes/{sandbox}", headers=_headers())
    res.raise_for_status()
    return str(res.json().get("state") or "")


async def _run(sandbox: str, hold_s: int, release_s: int) -> dict[str, object]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        meta = await client.get(f"{API}/sandboxes/{sandbox}", headers=_headers())
        meta.raise_for_status()
        base = str((meta.json().get("metadata") or {}).get("url") or "").rstrip("/")
        if not base:
            return {"ok": False, "error": "sandbox has no URL"}
        await client.delete(f"{base}/process/{PROCESS_NAME}/kill", headers=_headers())
        started = await client.post(
            f"{base}/process",
            headers=_headers(),
            json={
                "name": PROCESS_NAME,
                "command": f"sleep {hold_s + 60}",
                "keepAlive": True,
                "timeout": hold_s + 60,
                "waitForCompletion": False,
            },
        )
        if started.status_code >= 400:
            return {"ok": False, "error": f"keepAlive start HTTP {started.status_code}"}
        held: list[str] = []
        deadline = time.monotonic() + hold_s
        while time.monotonic() < deadline:
            await asyncio.sleep(5)
            held.append(await _state(client, sandbox))
        await client.delete(f"{base}/process/{PROCESS_NAME}/kill", headers=_headers())
        released = ""
        deadline = time.monotonic() + release_s
        while time.monotonic() < deadline:
            await asyncio.sleep(5)
            released = await _state(client, sandbox)
            if released == "STANDBY":
                break
    stayed = bool(held) and all(state == "RUNNING" for state in held)
    return {
        "ok": stayed and released == "STANDBY",
        "held_states": held,
        "state_after_release": released,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sandbox", default="orch-pool-r-008", help="an idle pool sandbox")
    parser.add_argument("--hold-s", type=int, default=60, help="seconds to require RUNNING")
    parser.add_argument("--release-s", type=int, default=90, help="seconds allowed to reach STANDBY")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.dry_run:
        sys.stdout.write(json.dumps(_plan(args.sandbox, args.hold_s, args.release_s), indent=2) + "\n")
        return 0
    result = asyncio.run(_run(args.sandbox, args.hold_s, args.release_s))
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
