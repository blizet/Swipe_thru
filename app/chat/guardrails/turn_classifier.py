"""One ``gpt-6-luna`` call that both guards a Brainstorm turn and plans its tools.

A turn used to wait on two model calls before any tool ran: the input
guardrail on luna, then the tool planner on the reply model. This call makes
the guardrail decision and returns the tool plan, the subjects the message is
about and whether it states a view, from one prompt whose fixed part (the
guardrail rules, the planning rules and the tool catalog) is a cached prefix.

Off unless ``BRAINSTORM_MERGED_CLASSIFIER`` is set. Without it the streamed
turns call no planner: the router's families run through the deterministic
adapters while the guardrail runs. This classifier trades that overlap for a
planned fetch, so it waits until the prompt eval shows its plans are worth it.

Failure keeps today's behaviour for safety, which fails open, and plans no
calls, so the router's families run through the deterministic adapters
instead of a second, slower planner on a provider that just failed.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import zlib
from dataclasses import dataclass, replace
from typing import Any

from chat.brainstorm.tool_policy import (
    BRAINSTORM_TOOL_ALLOWLIST,
    MAX_PLANNER_CALLS,
    configured_brainstorm_tools,
)
from chat.brainstorm.tool_registry import brainstorm_tool_catalog
from chat.brainstorm.working_set import WorkingSet, render_for_planner
from core.config import Settings
from core.llm import generate_reply

from .input_guardrail import (
    GUARDRAIL_MODEL,
    _build_user_content,
    _fail_open_result,
    _obvious_financial_request,
)
from .prompts import BRAINSTORM_TURN_PLAN_INSTRUCTIONS, INPUT_GUARDRAIL_SYSTEM_PROMPT
from .schemas import BrainstormTurnClassification, InputGuardrailResult, PlannedToolCall

logger = logging.getLogger(__name__)

ENABLE_ENV = "BRAINSTORM_MERGED_CLASSIFIER"
CLASSIFIER_MODEL = GUARDRAIL_MODEL
#: Azure stops reading one cache key past roughly 15 requests a minute, so the
#: shared prefix is spread over a few keys, each user always on the same one.
CACHE_SHARDS = 4
_MAX_COMPLETION_TOKENS = 3072
_MAX_SUBJECTS = 3


def merged_classifier_enabled() -> bool:
    return (os.environ.get(ENABLE_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class TurnClassification:
    """What a Brainstorm turn knows before its tools run.

    ``tool_calls`` is ``None`` when no classifier planned the turn (it is off,
    or the message took the guardrail's fast path), so the planner runs as
    before; ``[]`` means plan nothing. ``thesis_signal`` is ``None`` when the
    route should fall back to its keyword check.
    """

    guardrail: InputGuardrailResult
    tool_calls: list[dict[str, Any]] | None = None
    subjects: tuple[str, ...] = ()
    thesis_signal: bool | None = None


def cache_key(scope: str) -> str:
    return f"brainstorm:classifier:{zlib.crc32(scope.encode('utf-8')) % CACHE_SHARDS}"


@functools.lru_cache(maxsize=8)
def _system_prompt(tool_names: tuple[str, ...]) -> str:
    plan = BRAINSTORM_TURN_PLAN_INSTRUCTIONS.format(
        max_calls=MAX_PLANNER_CALLS,
        catalog=brainstorm_tool_catalog(tool_names) or "(no tools are configured)",
    )
    return INPUT_GUARDRAIL_SYSTEM_PROMPT.rstrip() + "\n" + plan


def response_format() -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "BrainstormTurnClassification",
            "strict": True,
            "schema": BrainstormTurnClassification.model_json_schema(),
        },
    }


def parse_tool_calls(
    raw: list[PlannedToolCall], allowed: set[str]
) -> list[dict[str, Any]]:
    """Calls to catalog tools whose arguments are a JSON object, at most the cap."""
    calls: list[dict[str, Any]] = []
    for item in raw:
        name = item.tool.strip()
        if name not in allowed:
            continue
        try:
            arguments = json.loads(item.arguments_json or "{}")
        except ValueError:
            continue
        if not isinstance(arguments, dict):
            continue
        calls.append({"tool": name, "arguments": arguments})
        if len(calls) >= MAX_PLANNER_CALLS:
            break
    return calls


def _subjects(raw: list[str]) -> tuple[str, ...]:
    kept: dict[str, str] = {}
    for item in raw:
        subject = " ".join(str(item or "").split()).strip()
        if subject:
            kept.setdefault(subject.casefold(), subject)
    return tuple(list(kept.values())[:_MAX_SUBJECTS])


def _user_content(
    message: str, prior_assistant_turn: str | None, working_set: WorkingSet | None
) -> str:
    content = _build_user_content(message, prior_assistant_turn)
    earlier = render_for_planner(working_set) if working_set else ""
    if earlier:
        content = f"EARLIER_IN_CONVERSATION (context only, do not classify this):\n{earlier}\n\n{content}"
    return content


async def classify_brainstorm_turn(
    settings: Settings,
    message: str,
    *,
    prior_assistant_turn: str | None = None,
    working_set: WorkingSet | None = None,
    cache_scope: str = "",
) -> TurnClassification:
    """Guard the latest message and plan its tools in one call."""
    obvious = _obvious_financial_request(message)
    if obvious is not None:
        return TurnClassification(guardrail=obvious)

    tool_names = configured_brainstorm_tools()
    system = _system_prompt(tuple(tool_names))
    try:
        response = await asyncio.to_thread(
            generate_reply,
            replace(settings, model=CLASSIFIER_MODEL),
            system_prompt=system,
            system_blocks=[{"text": system, "cache": True, "role": "brainstorm_classifier"}],
            messages=[
                {
                    "role": "user",
                    "content": _user_content(message, prior_assistant_turn, working_set),
                }
            ],
            max_tokens=_MAX_COMPLETION_TOKENS,
            reasoning_max_tokens=_MAX_COMPLETION_TOKENS,
            # gpt-6 has no "minimal" effort.
            reasoning_effort="low",
            append_utc=False,
            response_format=response_format(),
            prompt_cache=True,
            prompt_cache_key=cache_key(cache_scope or "anon"),
        )
        result = BrainstormTurnClassification.model_validate_json(response)
    except Exception:  # noqa: BLE001 — safety fails open, tools fall back
        logger.exception(
            "brainstorm_turn_classifier_failed",
            extra={"message_length": len(message or ""), "tripwire_triggered": False},
        )
        return TurnClassification(guardrail=_fail_open_result(), tool_calls=[])

    guardrail = InputGuardrailResult(
        **result.model_dump(include=set(InputGuardrailResult.model_fields))
    )
    if not guardrail.allowed:
        return TurnClassification(guardrail=guardrail, tool_calls=[], thesis_signal=False)
    allowed = set(tool_names) & set(BRAINSTORM_TOOL_ALLOWLIST)
    return TurnClassification(
        guardrail=guardrail,
        tool_calls=parse_tool_calls(result.tool_calls, allowed),
        subjects=_subjects(result.subjects),
        thesis_signal=result.thesis_signal,
    )
