from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class InputGuardrailResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed: bool
    category: str
    subcategory: str | None
    recommended_tools: list[str]
    confidence: float
    reason: str


class PlannedToolCall(BaseModel):
    """One live-data call the turn classifier plans.

    ``arguments_json`` is a JSON object as text: a strict schema cannot hold a
    free-form object, and each tool takes different parameters.
    """

    model_config = ConfigDict(extra="forbid")

    tool: str
    arguments_json: str


class BrainstormTurnClassification(InputGuardrailResult):
    """The guardrail verdict plus the turn's tool plan, from one model call."""

    model_config = ConfigDict(extra="forbid")

    tool_calls: list[PlannedToolCall]
    subjects: list[str]
    thesis_signal: bool
