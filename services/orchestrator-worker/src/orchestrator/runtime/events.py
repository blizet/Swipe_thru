"""Event-driven wake envelope. Dispatch/fan-out lives in ``event_dispatch`` (CP)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from orchestrator.agent.config import WakeConfig

EVENT_KINDS = (
    "new_market",
    "news",
    "trigger",
    "social",
    "wallet_activity",
    "graph_update",
    "user_interaction",
    "capability_result",
)


@dataclass
class OrchestratorEvent:
    kind: str
    user_id: str
    agent_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    source: str = ""
    event_id: str = ""

    def trigger_id(self) -> str:
        return str(
            self.payload.get("local_trigger_id")
            or self.payload.get("trigger_id")
            or ""
        ).strip()

    def goal_text(self, config: WakeConfig) -> str:
        """Agent user_prompt as research goal; wake facts carry the event body."""
        from orchestrator.runtime.wake_facts import event_goal_text

        return event_goal_text(self, config)

    def summary(self) -> str:
        bits = [f"kind={self.kind}", f"source={self.source or 'unknown'}"]
        if self.event_id:
            bits.append(f"event_id={self.event_id}")
        sid = self.trigger_id()
        if sid:
            bits.append(f"trigger_id={sid}")
        if self.payload.get("message"):
            bits.append(str(self.payload["message"])[:240])
        elif self.payload.get("headline"):
            bits.append(str(self.payload["headline"])[:240])
        elif self.payload.get("summary"):
            bits.append(str(self.payload["summary"])[:240])
        return " | ".join(bits)

    def to_wake_envelope(self) -> dict[str, Any]:
        return {
            "version": 1,
            "event_id": self.event_id,
            "kind": self.kind,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "source": self.source,
            "payload": self.payload,
        }
