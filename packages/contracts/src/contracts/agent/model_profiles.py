"""User-selected Azure AI Foundry deployments for trading agents.

Every agent selects one approved deployment at creation. The control plane
persists that binding and the sandbox uses that same binding for load context,
reasoning, and decision.
"""
from __future__ import annotations

from dataclasses import dataclass

from contracts.agent.config import REASONING_EFFORT_DEFAULT, normalize_reasoning_effort

DEFAULT_AGENT_MODEL = "gpt-6-sol"
LLM_STATES = ("load_context", "reasoning", "decision")
#: The stages an agent's own ``reasoning_effort`` applies to. Load Context keeps
#: its tuned effort: its plan is a small JSON object sized separately.
EFFORT_OVERRIDE_STATES = ("reasoning", "decision")


@dataclass(frozen=True)
class ModelBinding:
    provider: str
    model: str
    #: ``reasoning_effort`` per loop state; a state not listed sends none.
    efforts: tuple[tuple[str, str], ...] = ()
    #: Thinking-token budget per user-selectable effort level. A level not
    #: listed is not offered for this model and runs as ``default``. The call's
    #: cap is the stage's answer budget plus this, so thinking cannot eat the
    #: JSON answer.
    think_budgets: tuple[tuple[str, int], ...] = ()
    #: Whether the provider stops hidden reasoning at the call's token cap.
    #: False means the budget is what the model was measured to use, not a
    #: limit: the wake deadline is the only backstop.
    think_cap_enforced: bool = True

    def effort_for(self, state: str) -> str | None:
        return dict(self.efforts).get(state)

    def think_budget(self, level: str) -> int | None:
        return dict(self.think_budgets).get(level)

    @property
    def offered_efforts(self) -> tuple[str, ...]:
        return tuple(level for level, _ in self.think_budgets)


# Efforts measured 2026-10-29 on ~38k-token wake-like prompts and replayed
# wakes. Reasoning and decision carry the trade, so they get the most thinking
# that still fits ~10 calls inside the 600s wake deadline.
# - gpt-6-sol: high is 22-39s a call with 0.8k-2.4k reasoning tokens. Its
#   planner at low ran one websearch and never searched for markets in 3 of 5
#   replayed wakes, so planning runs medium (as deep as no effort, ~15s).
# - grok-4.7: even "minimal" is 56-92s with 0.6k-1.6k reasoning tokens, so it
#   stays low everywhere. It rejects "none".
# - DeepSeek-V4.1-Flash: any effort switches on thinking (6.5k-8.2k tokens,
#   80-120s, and one call spent the whole 8,192 budget and returned broken
#   JSON). Sending none keeps it at 9-23s.
#
# User-selectable levels (think_budgets), measured 2026-11-22 by replaying six
# recorded wakes per model x level (.agents/ops/replay_wake.py --effort, 52k-71k
# input tokens per Reasoning/Decision call at low and medium). Budget =
# ceil_to_1k(largest thinking seen x 1.25), at least 2k; a level is offered only
# when every replayed wake finished inside 480s (80% of the 600s deadline).
# - gpt-6-sol: low max 247 thinking tokens (wake p95 157s); medium max 1,241
#   (p95 269s); high max 531 on ~10k-token windows, 1,258 across 2,825
#   production Decision calls, and 5.4k-6.1k in the 2026-10-29 replay, so high
#   is sized from that: 8k.
# - grok-4.7: its tuned default is already low (wake p95 554s, one 429).
#   Medium thought 3.6k-5.5k a call, ran wakes to 705-1,100s and failed 3 of 6
#   (429, reset, 90s stall). No level is offered. Neither max_tokens nor
#   max_completion_tokens stops its hidden reasoning (probe: 1,765-1,915
#   reasoning tokens under a 300-600 cap), so a budget could not be enforced.
# - DeepSeek-V4.1-Flash: the deployment now ignores reasoning_effort (sent
#   "high": 0 reasoning tokens, 1.6s), so a level would change nothing.
_GROK = ModelBinding(
    provider="grok",
    model="grok-4.7",
    efforts=(("load_context", "low"), ("reasoning", "low"), ("decision", "low")),
    think_cap_enforced=False,
)
_GPT = ModelBinding(
    provider="openai",
    model="gpt-6-sol",
    efforts=(("load_context", "medium"), ("reasoning", "high"), ("decision", "high")),
    think_budgets=(("low", 2000), ("medium", 2000), ("high", 8000)),
)
_DEEPSEEK = ModelBinding(provider="deepseek", model="DeepSeek-V4.1-Flash")

AGENT_MODELS: dict[str, ModelBinding] = {
    "grok-4.7": _GROK,
    "gpt-6-sol": _GPT,
    "deepseek-v4.1-flash": _DEEPSEEK,
    # Retired deployments: agents stored with them run on their replacement.
    # grok-4.6 was a Preview at ~27 tokens/s; Azure disabled FW-DeepSeek-V4-Pro.
    "grok-4.6": _GROK,
    "fw-deepseek-v4-pro": _DEEPSEEK,
}
AGENT_MODEL_IDS = tuple(dict.fromkeys(binding.model for binding in AGENT_MODELS.values()))
AGENT_MODEL_LABELS: dict[str, str] = {
    "grok-4.7": "Grok 4.7",
    "gpt-6-sol": "GPT-6 Sol",
    "DeepSeek-V4.1-Flash": "DeepSeek V4.1 Flash",
}
SELECT_AGENT_MODEL_ERROR = "Select {}, or {}.".format(
    ", ".join(AGENT_MODEL_LABELS[model] for model in AGENT_MODEL_IDS[:-1]),
    AGENT_MODEL_LABELS[AGENT_MODEL_IDS[-1]],
)


def normalize_agent_model(value: str | None) -> str:
    """Return an approved deployment id, preserving its canonical casing."""
    binding = AGENT_MODELS.get(str(value or "").strip().lower())
    return binding.model if binding is not None else ""


def model_binding_for_model(value: str | None) -> ModelBinding | None:
    """Resolve one approved, user-selectable deployment."""
    return AGENT_MODELS.get(str(value or "").strip().lower())


def resolve_agent_model(requested: str | None) -> tuple[ModelBinding, dict[str, str]]:
    """The deployment an agent runs on, and the fallback taken, if any.

    One rule for every side that normalizes a stored model (the control
    plane's ``AgentConfig`` and the sandbox's ``WakeConfig``). A retired
    deployment remapped on purpose (grok-4.6 -> grok-4.7) is an approved
    binding, not a fallback. A missing or unapproved model runs on
    ``DEFAULT_AGENT_MODEL``, and the second value says so:
    ``{"requested", "used", "reason"}``; it is empty when no fallback happened.
    """
    name = str(requested or "").strip()
    binding = model_binding_for_model(name)
    if binding is not None:
        return binding, {}
    default = model_binding_for_model(DEFAULT_AGENT_MODEL)
    assert default is not None
    return default, {
        "requested": name,
        "used": default.model,
        "reason": "unknown_model" if name else "missing_model",
    }


def _state_key(state: str | None) -> str:
    return str(state or "").removesuffix("_repair").strip().lower()


def model_binding_for_state(model: str | None, state: str | None) -> ModelBinding | None:
    """Resolve the selected deployment for one named loop state."""
    if _state_key(state) not in LLM_STATES:
        return None
    return model_binding_for_model(model)


def effective_reasoning_effort(model: str | None, requested: str | None) -> str:
    """The effort level an agent runs at: ``requested`` if its model offers it.

    Anything else, including a level the model does not offer, is ``default``.
    """
    level = normalize_reasoning_effort(requested)
    binding = model_binding_for_model(model)
    if level == REASONING_EFFORT_DEFAULT or binding is None:
        return REASONING_EFFORT_DEFAULT
    return level if binding.think_budget(level) is not None else REASONING_EFFORT_DEFAULT


def _override_level(model: str | None, state: str | None, override: str | None) -> str | None:
    """The agent's level when it applies to ``state``, else None."""
    if _state_key(state) not in EFFORT_OVERRIDE_STATES:
        return None
    level = effective_reasoning_effort(model, override)
    return None if level == REASONING_EFFORT_DEFAULT else level


def reasoning_effort_for_state(
    model: str | None, state: str | None, override: str | None = None
) -> str | None:
    """The ``reasoning_effort`` the selected deployment uses in one loop state.

    A JSON repair shares its stage's effort. ``override`` is the agent's own
    ``reasoning_effort``; it replaces the tuned effort for Reasoning and
    Decision when the model offers it.
    """
    binding = model_binding_for_state(model, state)
    if binding is None:
        return None
    level = _override_level(model, state, override)
    return level if level is not None else binding.effort_for(_state_key(state))


def thinking_budget_for(
    model: str | None, state: str | None, override: str | None = None
) -> int | None:
    """Thinking tokens allowed on top of the stage's answer budget, or None.

    None means the stage keeps its caller's cap (the ``default`` level, or a
    stage the agent's level does not apply to).
    """
    binding = model_binding_for_state(model, state)
    level = _override_level(model, state, override)
    if binding is None or level is None:
        return None
    return binding.think_budget(level)
