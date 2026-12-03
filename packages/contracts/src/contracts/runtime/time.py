"""TimeCapability — the one UTC instant a reasoning cycle reasons against.

Shared because both sides stamp it: the control plane validates rule and
temporal windows against it, and the sandbox captures one per wake and writes
its ``iso`` into every prompt and record.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


@dataclass(frozen=True)
class TimeCapability:
    """Captured once at the start of a run; never inferred from prompts."""

    utc_now: datetime

    @classmethod
    def capture(cls) -> "TimeCapability":
        return cls(utc_now=datetime.now(timezone.utc))

    @classmethod
    def from_iso(cls, value: str | None) -> "TimeCapability":
        if not value:
            return cls.capture()
        try:
            text = str(value).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return cls(utc_now=dt.astimezone(timezone.utc))
        except Exception:  # noqa: BLE001
            return cls.capture()

    @property
    def iso(self) -> str:
        return self.utc_now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def epoch_ms(self) -> int:
        return int(self.utc_now.timestamp() * 1000)

    def to_dict(self) -> dict[str, Any]:
        return {"utc_now": self.iso, "epoch_ms": self.epoch_ms}
