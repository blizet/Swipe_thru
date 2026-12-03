"""Filesystem roots that do not depend on a module's nesting depth.

File-backed stores used to locate ``app/data`` with
``Path(__file__).resolve().parents[3]``, which silently changes meaning the
moment a module moves between directories — flattening
``app/agents/orchestrator`` to ``app/orchestrator`` would have redirected every
data read to the repository root.

``core/`` sits directly under ``app/`` and does not move, so resolving the root
once here keeps callers correct however deep they are nested.
"""
from __future__ import annotations

from pathlib import Path

# core/paths.py -> parents[0] == core/, parents[1] == app/
APP_ROOT: Path = Path(__file__).resolve().parents[1]
DATA_ROOT: Path = APP_ROOT / "data"


def data_dir(*parts: str) -> Path:
    """Path under ``app/data`` (not created)."""
    return DATA_ROOT.joinpath(*parts)
