"""Sandbox wake-slot fair share. No fleet/tier planners, no Blaxel APIs."""
from __future__ import annotations

from typing import Iterable, Mapping, Sequence


def fair_share_slots(
    total_slots: int,
    waiting_agent_ids: Sequence[str],
    *,
    rotate: int = 0,
) -> dict[str, int]:
    """Equal share of ``total_slots`` among agents with pending work.

    For ``N <= total``, each waiting agent gets ``floor(total / N)`` then the
    remainder rotates one-at-a-time. For ``N > total``, one agent per lane
    and the rest wait; extras rotate so no agent starves.
    """
    total = max(0, int(total_slots or 0))
    waiting = [str(a).strip() for a in waiting_agent_ids if str(a).strip()]
    unique: list[str] = []
    seen: set[str] = set()
    for agent_id in waiting:
        if agent_id in seen:
            continue
        seen.add(agent_id)
        unique.append(agent_id)
    n = len(unique)
    if n == 0 or total == 0:
        return {}
    base = total // n
    remainder = total % n
    start = int(rotate or 0) % n
    shares = {agent_id: base for agent_id in unique}
    for offset in range(remainder):
        shares[unique[(start + offset) % n]] += 1
    return shares


def may_grant_wake(
    *,
    agent_id: str,
    total_slots: int,
    running_by_agent: Mapping[str, int],
    waiting_agent_ids: Iterable[str],
    rotate: int = 0,
) -> bool:
    """Whether ``agent_id`` may start a new wake without starving a waiter.

    Idle shares are borrowable. The moment another agent waits below its fair
    share, this agent must not start a *new* borrowed wake. Already-running
    work is never preempted (this function only gates new grants).
    """
    aid = str(agent_id or "").strip()
    if not aid:
        return False
    waiting = [str(a).strip() for a in waiting_agent_ids if str(a).strip()]
    if aid not in waiting:
        waiting.append(aid)
    shares = fair_share_slots(total_slots, waiting, rotate=rotate)
    running = max(0, int(running_by_agent.get(aid, 0) or 0))
    fair = int(shares.get(aid, 0) or 0)
    if running < fair:
        return True
    for other in waiting:
        if other == aid:
            continue
        other_running = max(0, int(running_by_agent.get(other, 0) or 0))
        other_fair = int(shares.get(other, 0) or 0)
        if other_running < other_fair:
            return False
    occupied = sum(max(0, int(v or 0)) for v in running_by_agent.values())
    return occupied < max(0, int(total_slots or 0))
