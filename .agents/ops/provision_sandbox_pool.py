"""Bring the shared sandbox pool to the shape SANDBOX_POOL_* asks for.

    python .agents/ops/provision_sandbox_pool.py --dry-run
    python .agents/ops/provision_sandbox_pool.py

Idempotent, with no registry behind it: the names are a pure function of env
and ``create_if_not_exists`` makes a second run a no-op against the same VMs.
Creates what is missing and health-checks it. A node above SANDBOX_POOL_SIZE
is reported, never deleted here -- it has already stopped receiving wakes (the
dispatcher admits only the desired names), and a held slot is running a wake.

Pool size is an operator decision expressed in env: this script never reads
demand and never scales on its own.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
# The env file is loaded in main(), after --env-file is parsed and before
# _run imports sandbox_pool / fleet.manager (which read env at import time).
# Keep this script directory first so ``sandbox_pool`` is its sibling module.
sys.path[1:1] = [
    str(ROOT / "app"),
    str(ROOT / "packages" / "contracts" / "src"),
    str(ROOT / "packages" / "formatting" / "src"),
]


def _report(title: str, rows: list[tuple[str, object]]) -> None:
    print(f"\n{title}")
    width = max((len(k) for k, _ in rows), default=0)
    for key, value in rows:
        print(f"  {key.ljust(width)}  {value}")


async def _run(args: argparse.Namespace) -> int:
    import sandbox_pool as pool
    from sandbox_pool import reconcile_pool

    book_size = pool.book_pool_size()
    _report(
        "configuration",
        [
            ("SANDBOX_POOL_ENABLED", pool.pool_enabled()),
            ("SANDBOX_POOL_SIZE (research)", pool.pool_size()),
            ("SANDBOX_BOOK_POOL_SIZE (book)", book_size),
            ("SANDBOX_POOL_SLOTS_PER_SANDBOX", pool.slots_per_sandbox()),
            ("SANDBOX_POOL_MEMORY_MB", pool.pool_memory_mb()),
            ("SANDBOX_POOL_REGION", pool.pool_region() or "(inherits BL_REGION)"),
            ("SANDBOX_POOL_LEASE_TTL_S", pool.lease_ttl_s()),
            ("image", pool.pool_image()),
            (
                "total threads",
                (pool.pool_size() + book_size) * pool.slots_per_sandbox(),
            ),
        ],
    )
    if pool.pool_size() <= 0 and book_size <= 0:
        print(
            "\nSANDBOX_POOL_SIZE and SANDBOX_BOOK_POOL_SIZE are both 0 "
            "— nothing to provision."
        )
        return 0
    if book_size <= 0:
        print(
            "\nSANDBOX_BOOK_POOL_SIZE is 0 — book dispatch will decline for lack "
            "of capacity; research is unaffected."
        )

    if args.dry_run:
        print("\nwould provision:")
        for node in pool.desired_nodes("research") + pool.desired_nodes("book"):
            print(
                f"  {node.pool_index:>3}  [{node.fleet:<8}]  {node.sandbox_name}  "
                f"{node.memory_mb} MB  {node.total_slots} slots  {node.image_version}"
            )
        print("\n--dry-run: nothing created, nothing written.")
        return 0

    summary = await reconcile_pool()
    nodes = summary.pop("nodes", [])
    retiring = summary.pop("retiring", [])
    _report("reconcile", sorted(summary.items()))

    if nodes:
        print("\npool:")
        for node in nodes:
            print(
                f"  {node.pool_index:>3}  [{node.fleet:<8}]  {node.state:<13} "
                f"{node.sandbox_name:<24} {node.total_slots} slots  "
                f"{node.last_error[:60]}"
            )
    if retiring:
        print("\nabove SANDBOX_POOL_SIZE — takes no new wakes, delete once idle:")
        for name in retiring:
            print(f"  {name}")
    if args.json:
        print(json.dumps(summary, indent=2, default=str))
    return 0 if summary.get("ready") else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan; create nothing"
    )
    parser.add_argument("--json", action="store_true", help="emit the summary as JSON")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=ROOT / ".env",
        help="env file the pool is provisioned from (default: repo-root .env)",
    )
    args = parser.parse_args()
    env_file = args.env_file if args.env_file.is_absolute() else ROOT / args.env_file
    if not env_file.is_file():
        parser.error(f"env file not found: {env_file}")
    load_dotenv(env_file, override=True)
    print(f"env file: {env_file}")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
