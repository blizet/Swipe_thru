"""A trader's scoring policy as a create or edit request carries it.

Control plane only. The policy itself — fields, defaults, lenient load — is
the shared ``contracts.agent.scoring_policy.ScoringPolicy``.
"""
from __future__ import annotations

from typing import Any

from contracts.agent.scoring_policy import ScoringPolicy

# Set by the trader in the create/edit panels and sent on every save.
USER_SET_FIELDS = (
    "mode",
    "min_score",
    "min_confidence",
    "min_conviction",
    "kelly_fraction",
    "max_stake_fraction",
    "starting_capital_usd",
)


def policy_from_user_input(raw: Any) -> tuple[ScoringPolicy | None, str | None]:
    """Build the policy from a create or edit request, or say why not.

    Strict where ``from_dict`` is lenient: every ``USER_SET_FIELDS`` value
    must be present and numeric (``mode`` aside), because a missing or
    garbled value silently becoming a backend default is exactly how an
    agent ends up trading on numbers its owner never chose.
    """
    if not isinstance(raw, dict):
        return None, "scoring_policy is required."
    missing = [key for key in USER_SET_FIELDS if raw.get(key) in (None, "")]
    if missing:
        return None, f"scoring_policy is missing {', '.join(missing)}."
    for key in USER_SET_FIELDS:
        if key == "mode":
            continue
        try:
            float(raw[key])
        except (TypeError, ValueError):
            return None, f"{key} must be a number."
    policy = ScoringPolicy.from_dict(raw)
    error = policy.validate()
    return (None, error) if error else (policy, None)
