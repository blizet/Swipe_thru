"""A single-slot mailbox for interrupting a running wake at its next pass.

The loop (``run.py``) only ever needs to ask "is there a newer event waiting
for me" at its pass boundary — it must not know who constructed this, or what
backs it (an ``AgentRuntime`` field, today). ``set`` overwrites: only the
latest interrupt matters, never a backlog of them.
"""
from __future__ import annotations

from typing import Any


class PendingSplice:
    """Last-write-wins holder for one not-yet-consumed interrupt envelope."""

    def __init__(self) -> None:
        self._envelope: dict[str, Any] | None = None

    def set(self, envelope: dict[str, Any]) -> None:
        self._envelope = envelope

    def pop(self) -> dict[str, Any] | None:
        envelope, self._envelope = self._envelope, None
        return envelope
