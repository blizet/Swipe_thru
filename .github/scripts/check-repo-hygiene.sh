#!/usr/bin/env bash
# Thin wrapper so existing CI and docs keep calling this path.
# The checks live in .agents/ops/check_repo_hygiene.py (a check_*.py is a
# stray anywhere else — that is the rule this script enforces).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
if command -v python >/dev/null 2>&1; then
  exec python "$ROOT/.agents/ops/check_repo_hygiene.py"
fi
exec python3 "$ROOT/.agents/ops/check_repo_hygiene.py"
