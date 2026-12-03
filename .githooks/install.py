#!/usr/bin/env python3
"""Copy the versioned pre-commit hook into .git/hooks so local commits hit CI's gate.

Tool-neutral on purpose: Cursor sessionStart and Claude Code SessionStart both run
this one copy. It used to live under .cursor/hooks/, so the gate only ever installed
itself for whoever happened to open the repo in Cursor.

Idempotent. --dry-run reports what it would write and writes nothing.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# .githooks/install.py -> repo root is one level up. This was parents[2] while the
# file lived at .cursor/hooks/; the --dry-run flag caught the off-by-one on the move.
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / ".githooks" / "pre-commit"
DST = ROOT / ".git" / "hooks" / "pre-commit"


def main() -> None:
    parser = argparse.ArgumentParser(description="Install the versioned pre-commit hook.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report the target and whether it would change; write nothing.",
    )
    args, _ = parser.parse_known_args()

    # Hook runners pipe a JSON event on stdin and expect JSON back. Drain it so
    # neither side blocks; a human invocation has a tty and skips this.
    if not args.dry_run and not sys.stdin.isatty():
        sys.stdin.read()

    if SRC.is_file() and DST.parent.is_dir():
        body = SRC.read_bytes().replace(b"\r\n", b"\n")
        stale = not DST.is_file() or DST.read_bytes().replace(b"\r\n", b"\n") != body
        if args.dry_run:
            verb = "would install" if stale else "already current"
            print(f"{verb}: {DST} (from {SRC})")
            return
        if stale:
            DST.write_bytes(body)
        try:
            DST.chmod(DST.stat().st_mode | 0o111)
        except OSError:
            pass
    elif args.dry_run:
        print(f"nothing to do: {SRC} missing or {DST.parent} absent")
        return

    print(json.dumps({}))


if __name__ == "__main__":
    main()
