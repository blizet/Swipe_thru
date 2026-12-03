"""Runtime package public surface without eager pipeline imports."""
from __future__ import annotations

from pkgutil import extend_path
from typing import Any

__path__ = extend_path(__path__, __name__)

__all__ = ["OrchestratorRunResult", "run_agent_goal"]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(name)
    from . import pipeline

    return getattr(pipeline, name)
