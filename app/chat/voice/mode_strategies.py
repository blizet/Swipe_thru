"""Per-mode strategy registry for the Pipecat voice pipeline.

Centralizes what varies by chat mode (Brainstorm=\"brainstorm\",
Shape=\"shape\") so `voice_agent.run_bot` assembles its pipeline from data
instead of inline `if mode == ...` branches scattered through the module.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

from chat.history_window import trim_brainstorm_history, trim_shape_history
from core.llm import (
    DISCUSSION_MAX_TOKENS,
    DISCUSSION_REASONING_MAX_TOKENS,
    SHAPE_MAX_TOKENS,
    SHAPE_REASONING_MAX_TOKENS,
)

HistoryTrimmer = Callable[[Sequence[dict[str, str]]], list[dict[str, str]]]


def _brainstorm_prompt(graph_context: str | None, latest_user_text: str | None) -> str:
    from chat.brainstorm.agent import build_brainstorm_prompt

    return build_brainstorm_prompt(graph_context)


def _shape_prompt(graph_context: str | None, latest_user_text: str | None) -> str:
    from chat.intent import is_shape_recall_question
    from chat.shape.agent import (
        SHAPE_GRAPH_TOOL_PROMPT,
        build_shape_recall_prompt,
        build_shape_teach_prompt,
    )

    base = (
        build_shape_recall_prompt(graph_context)
        if is_shape_recall_question(latest_user_text or "")
        else build_shape_teach_prompt(graph_context)
    )
    # Voice Shape offers query_graph exactly as text chat does.
    return f"{base}\n{SHAPE_GRAPH_TOOL_PROMPT}"


@dataclass(frozen=True)
class VoiceModeStrategy:
    """What varies by chat mode in the voice pipeline.

    `build_prompt` takes (graph_context, latest_user_text) and returns the
    mode's base system prompt (before the shared voice-delivery suffix and
    UTC time context are appended in `voice_agent.build_voice_system_prompt`).
    """

    name: str
    build_prompt: Callable[[str | None, str | None], str]
    needs_action_router: bool = False
    zep_write_enabled: bool = False
    history_trim: HistoryTrimmer | None = None
    max_tokens: int | None = None
    reasoning_max_tokens: int | None = None
    needs_brainstorm_tool_grounding: bool = False
    needs_thesis_save: bool = False
    needs_input_guardrail: bool = False
    needs_graph_query_tool: bool = False


BRAINSTORM_STRATEGY = VoiceModeStrategy(
    name="brainstorm",
    build_prompt=_brainstorm_prompt,
    history_trim=trim_brainstorm_history,
    max_tokens=DISCUSSION_MAX_TOKENS,
    reasoning_max_tokens=DISCUSSION_REASONING_MAX_TOKENS,
    needs_brainstorm_tool_grounding=True,
    needs_thesis_save=True,
    needs_input_guardrail=True,
)
SHAPE_STRATEGY = VoiceModeStrategy(
    name="shape",
    build_prompt=_shape_prompt,
    zep_write_enabled=True,
    history_trim=trim_shape_history,
    max_tokens=SHAPE_MAX_TOKENS,
    reasoning_max_tokens=SHAPE_REASONING_MAX_TOKENS,
    needs_input_guardrail=True,
    needs_graph_query_tool=True,
)

MODE_STRATEGIES: dict[str, VoiceModeStrategy] = {
    "brainstorm": BRAINSTORM_STRATEGY,
    "shape": SHAPE_STRATEGY,
}


def get_mode_strategy(mode: str) -> VoiceModeStrategy:
    """Look up the strategy for an already-normalized mode string.

    Callers are expected to normalize first (see `voice_agent.normalize_voice_mode`);
    this falls back to Brainstorm for anything unrecognized so a bad
    lookup degrades to the safest read-only mode rather than raising.
    """
    return MODE_STRATEGIES.get(mode, BRAINSTORM_STRATEGY)
