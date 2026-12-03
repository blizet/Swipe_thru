"""The orchestrator's single reasoning loop.

One wake runs one loop::

    ┌──────────────┐      ┌───────────┐      ┌──────────┐
    │ Load Context │─────▶│ Reasoning │─────▶│ Decision │
    └──────▲───────┘      └───────────┘      └────┬─────┘
           └─────────────────── repeat ───────────┘

- **Load Context** (``context``) plans and runs tool calls to close the gap the
  previous Decision named, then assembles the prompt window.
- **Reasoning** (``reasoning``) is one free-text analysis call over everything
  gathered so far.
- **Decision** (``decision``) commits: ``enter``, ``skip``, or ``gather`` — the
  last being the edge back to Load Context.

There is no inner loop and no graph engine; ``run.run_wake_loop`` is a plain
``while``. Nothing is executed — this is paper only, so an entry names a market
and a side and stops there.

Imports are lazy so lightweight consumers can import this package without
pulling the LLM/MCP stack.
"""
from __future__ import annotations

from pkgutil import extend_path
from typing import Any

__path__ = extend_path(__path__, __name__)

__all__ = [
    "Decision",
    "MarketEntry",
    "WakeState",
    "WorkingState",
    "build_run_payload",
    "run_wake_loop",
]

_EXPORTS: dict[str, tuple[str, str]] = {
    "Decision": ("orchestrator.loop.state", "Decision"),
    "MarketEntry": ("orchestrator.loop.state", "MarketEntry"),
    "WakeState": ("orchestrator.loop.state", "WakeState"),
    "WorkingState": ("orchestrator.loop.state", "WorkingState"),
    "build_run_payload": ("orchestrator.loop.record", "build_run_payload"),
    "run_wake_loop": ("orchestrator.loop.run", "run_wake_loop"),
}


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr = target
    import importlib

    value = getattr(importlib.import_module(module_name), attr)
    globals()[name] = value
    return value
