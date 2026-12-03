"""Rule version resolution — pick the authoritative rule as of the frozen clock.

Rules are advisory only: they are shown to the agent so it can obey them, but
nothing here mechanically blocks an action. A deterministic gating layer used
to live alongside this (blocks_entry/forces_hold/min_confirmations) and has
been removed — it second-guessed the agent on judgement grounds, the same
reason the old candidate scorer was removed from ``agent.scoring``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from agents.temporal import TemporalEvaluator, parse_utc
from contracts.runtime.time import TimeCapability
from persistence.domain import OrchestratorRule


def _normalize_target(value: str | None) -> str:
    text = re.sub(r"\s+", " ", str(value or "").strip().lower())
    text = re.sub(r"[^a-z0-9 ._/-]+", "", text)
    return text.strip(" ._/-")


def _logical_key_of(rule: OrchestratorRule) -> str:
    if rule.logical_key:
        return rule.logical_key
    scope = str(rule.scope or "agent").strip().lower() or "agent"
    target = _normalize_target(rule.target_ref) or "*"
    action = str(
        rule.governed_action
        or (rule.action_json or {}).get("action")
        or rule.rule_type
        or "preference"
    ).strip().lower().replace(" ", "_") or "preference"
    return f"{scope}:{target}:{action}"


@dataclass
class EffectiveRuleVerdict:
    effective_object: OrchestratorRule | None
    superseded_objects: list[OrchestratorRule] = field(default_factory=list)
    temporal_state: dict[str, Any] = field(default_factory=dict)
    as_of: str = ""
    needs_confirmation: bool = False
    explanation: str = ""
    logical_key: str = ""
    candidates: list[OrchestratorRule] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_object": (
                self.effective_object.to_dict() if self.effective_object else None
            ),
            "superseded_objects": [r.to_dict() for r in self.superseded_objects],
            "temporal_state": self.temporal_state,
            "as_of": self.as_of,
            "needs_confirmation": self.needs_confirmation,
            "explanation": self.explanation,
            "logical_key": self.logical_key,
            "candidate_rule_ids": [r.rule_id for r in self.candidates],
        }


def _version_sort_key(rule: OrchestratorRule) -> tuple:
    created = parse_utc(rule.created_at)
    valid = parse_utc(rule.valid_from)
    created_ts = created.timestamp() if created else 0.0
    valid_ts = valid.timestamp() if valid else created_ts
    return (created_ts, valid_ts, int(rule.version or 1), rule.rule_id)


def _scope_matches(
    rule: OrchestratorRule,
    *,
    topic: str = "",
    market_ref: str = "",
    entity_ref: str = "",
    trigger_id: str = "",
) -> bool:
    scope = str(rule.scope or "").lower()
    target = _normalize_target(rule.target_ref)
    if scope in {"", "agent", "preference"}:
        return True
    if scope == "trigger":
        return not rule.trigger_id or rule.trigger_id == trigger_id
    if not target:
        return True
    haystacks = {
        "topic": _normalize_target(topic),
        "market": _normalize_target(market_ref),
        "entity": _normalize_target(entity_ref),
    }
    hay = haystacks.get(scope, "")
    if not hay:
        return True
    return target in hay or hay in target


def resolve_effective_rule(
    candidates: list[OrchestratorRule],
    time_cap: TimeCapability,
    *,
    logical_key: str = "",
    topic: str = "",
    market_ref: str = "",
    entity_ref: str = "",
    trigger_id: str = "",
    require_scope_match: bool = False,
) -> EffectiveRuleVerdict:
    """Pick the authoritative rule version as of the frozen clock."""
    temporal = TemporalEvaluator(time_cap)
    rules = list(candidates)

    if logical_key:
        rules = [r for r in rules if _logical_key_of(r) == logical_key]

    if not logical_key and rules:
        keys = {_logical_key_of(r) for r in rules}
        if len(keys) > 1:
            return EffectiveRuleVerdict(
                effective_object=None,
                as_of=time_cap.iso,
                needs_confirmation=True,
                explanation=(
                    "Multiple logical identities in candidate set; "
                    "pass logical_key or resolve each chain separately."
                ),
                candidates=rules,
            )
        logical_key = next(iter(keys)) if keys else ""

    for rule in rules:
        if not rule.logical_key:
            rule.logical_key = logical_key or _logical_key_of(rule)

    ordered = sorted(rules, key=_version_sort_key)
    active: list[tuple[OrchestratorRule, Any]] = []
    superseded: list[OrchestratorRule] = []

    for rule in ordered:
        if require_scope_match and not _scope_matches(
            rule,
            topic=topic,
            market_ref=market_ref,
            entity_ref=entity_ref,
            trigger_id=trigger_id,
        ):
            superseded.append(rule)
            continue
        evaluation = temporal.evaluate(
            created_at=rule.created_at,
            valid_from=rule.valid_from,
            invalid_from=rule.invalid_from,
            expires_at=rule.expires_at,
            label=f"rule:{rule.rule_id}",
        )
        if evaluation.is_active:
            active.append((rule, evaluation))
        else:
            superseded.append(rule)

    if not active:
        return EffectiveRuleVerdict(
            effective_object=None,
            superseded_objects=superseded,
            temporal_state={"state": "none", "is_active": False},
            as_of=time_cap.iso,
            explanation="No active version in the chain as of utc_now.",
            logical_key=logical_key,
            candidates=ordered,
        )

    newest_rule, newest_eval = active[-1]
    for r, _ in active[:-1]:
        superseded.append(r)

    return EffectiveRuleVerdict(
        effective_object=newest_rule,
        superseded_objects=superseded,
        temporal_state=newest_eval.to_dict(),
        as_of=time_cap.iso,
        explanation=(
            f"Effective version {newest_rule.version} "
            f"({newest_rule.rule_id}) is {newest_eval.state} as of {time_cap.iso}."
        ),
        logical_key=logical_key,
        candidates=ordered,
    )


def resolve_effective_rules(
    candidates: list[OrchestratorRule],
    time_cap: TimeCapability,
    *,
    topic: str = "",
    market_ref: str = "",
    entity_ref: str = "",
    trigger_id: str = "",
) -> list[EffectiveRuleVerdict]:
    by_key: dict[str, list[OrchestratorRule]] = {}
    for rule in candidates:
        key = _logical_key_of(rule)
        rule.logical_key = key
        by_key.setdefault(key, []).append(rule)
    return [
        resolve_effective_rule(
            chain,
            time_cap,
            logical_key=key,
            topic=topic,
            market_ref=market_ref,
            entity_ref=entity_ref,
            trigger_id=trigger_id,
            require_scope_match=True,
        )
        for key, chain in sorted(by_key.items())
    ]


def active_rules_for_display(
    rules: list[OrchestratorRule],
    time_cap: TimeCapability,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for verdict in resolve_effective_rules(rules, time_cap):
        eff = verdict.effective_object
        if not eff:
            continue
        row = eff.to_dict()
        row["temporal"] = verdict.temporal_state
        rows.append(row)
    return rows
