"""Which discovered markets survive to Reasoning, and which of those go on.

Discovery goes wide on purpose — the planner is told to sweep forty or fifty
rows — and some of what comes back is untradeable at any price. A dead market
with a famous name still reads as a candidate to a model that only sees it
listed next to live ones.

So this is a filter, and it runs before Reasoning ever sees the list. It is
ONLY a filter: Load Context removes dead markets and passes every live one
forward, with no cap on the count (harness contract). The narrowing happens at
the Reasoning → Decision edge instead, where the model names its own top
markets and only those are handed to Decision.

Two rules govern the filtering, and both exist because of what the rest of the
loop does with ``state.markets``:

1. **Nothing is removed from ``state.markets``.** That dict is read by
   ``decision._fill_metrics`` for pricing, by the veto layer for grounding, by
   exit resolution and by commit enrichment. Dropping a row there would break
   pricing for a market the agent already HOLDS. The shortlist is a separate
   list of ids.
2. **A held market is never dead.** Whatever its liquidity now, the agent has
   money in it and has to be able to reason about getting out.

Every drop is recorded with its reason and shown to the agent. A filter nobody
can see is an invisible cause of a bad call.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from orchestrator.loop.state import WakeState

# The dead-market floors scale with the largest stake THIS agent could place
# (equity x max_stake_fraction), because "thin" only means something against a
# size. Fixed $2,000 / $1,000 floors dropped about twenty on-topic markets per
# wake for a $40 agent — books that absorb its whole stake many times over —
# while saying nothing useful about a $25,000 one.
#
# Below these there is no book to trade against, and nothing changed hands
# yesterday, at any size.
MIN_LIQUIDITY_USD = 250.0
MIN_VOLUME_1D_USD = 50.0
# A live book holds at least this many of the agent's largest stake...
LIQUIDITY_STAKE_MULTIPLE = 3.0
# ...and at least one such stake traded yesterday.
VOLUME_STAKE_MULTIPLE = 1.0
# The scaled floors never rise above the fixed floors every agent used before,
# and an agent whose size is unknown gets exactly these.
MAX_LIQUIDITY_FLOOR_USD = 2_000.0
MAX_VOLUME_1D_FLOOR_USD = 1_000.0

# Harness contract: Reasoning hands Decision its top markets — at most this many.
DECISION_BOARD_CAP = 10

_CLOSED_STATUSES = {"closed", "resolved", "settled", "archived", "inactive"}


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def _held_ids(state: WakeState) -> set[str]:
    return {
        _norm(p.get("condition_id"))
        for p in (state.book.positions or [])
        if isinstance(p, dict) and _norm(p.get("condition_id"))
    }


def _number(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def liquidity_usd(row: dict[str, Any]) -> float | None:
    """Quotable liquidity, or ``None`` when the row does not actually report it.

    A ``0`` is not a reading. The discovery normalizer coerces a liquidity the
    provider did not send to ``0.0`` (``vendors.predexon.client``), so a zero is
    indistinguishable from "not enriched" and is treated like an absent field:
    unknown demotes, it never removes. A market that truly has no book has no
    flow either, and the volume floor still catches it.
    """
    for key in ("liquidity_usd", "liquidityNum", "liquidity"):
        value = _number(row.get(key))
        if value is not None and value > 0:
            return value
    return None


def volume_1d_usd(row: dict[str, Any]) -> float | None:
    """24-hour volume, from the rolling block first.

    Never ``volume_all_time``, and never the flat ``volume24hr`` alias before
    the rolling reading: that alias borrows the lifetime total when the venue
    reported no 24-hour flow, which prints a huge number on exactly the dead
    markets this module exists to remove.
    """
    rolling = row.get("rollingMetrics")
    if isinstance(rolling, dict):
        value = _number(rolling.get("volume_1d"))
        if value is not None:
            return value
    for key in ("volume_1d", "volume_24h"):
        value = _number(row.get(key))
        if value is not None:
            return value
    return None


def is_closed(row: dict[str, Any]) -> bool:
    if row.get("closed") is True:
        return True
    status = str(row.get("status") or "").strip().lower()
    return status in _CLOSED_STATUSES


def largest_stake_usd(state: WakeState) -> float | None:
    """The most one entry of this agent could stake, or ``None`` when unknown.

    Equity (starting capital less net realized losses) times the policy's
    ``max_stake_fraction`` — the same per-entry ceiling sizing applies.
    """
    from contracts.agent.scoring_policy import MAX_FRACTION

    bankroll = state.book.bankroll
    equity = _number(getattr(bankroll, "equity_usd", None))
    if equity is None or equity <= 0:
        return None
    config = state.config
    policy = config.scoring_policy if config is not None else None
    fraction = _number(getattr(policy, "max_stake_fraction", None))
    if fraction is None:
        fraction = MAX_FRACTION
    fraction = min(max(fraction, 0.0), 1.0)
    if fraction <= 0:
        return None
    return equity * fraction


def floors_for(state: WakeState) -> tuple[float, float]:
    """``(min_liquidity_usd, min_volume_1d_usd)`` for this agent's own size."""
    stake = largest_stake_usd(state)
    if stake is None:
        return MAX_LIQUIDITY_FLOOR_USD, MAX_VOLUME_1D_FLOOR_USD
    liquidity = min(
        MAX_LIQUIDITY_FLOOR_USD, max(MIN_LIQUIDITY_USD, LIQUIDITY_STAKE_MULTIPLE * stake)
    )
    volume = min(
        MAX_VOLUME_1D_FLOOR_USD, max(MIN_VOLUME_1D_USD, VOLUME_STAKE_MULTIPLE * stake)
    )
    return liquidity, volume


def is_dead(
    row: dict[str, Any],
    *,
    min_liquidity: float = MAX_LIQUIDITY_FLOOR_USD,
    min_volume: float = MAX_VOLUME_1D_FLOOR_USD,
) -> tuple[bool, str]:
    """``(dead, reason)`` for one market row, against the given floors.

    The defaults are the strictest floors, for a caller that does not know the
    agent's size; ``build`` passes ``floors_for(state)``.

    An ABSENT volume field is not zero. The tradeability doctrine tells the
    model to read a missing ``volume_1d`` as no flow, which is sound advice for
    a judgement and unsound as a silent mechanical delete — the field is also
    missing on rows a provider simply did not enrich. Unknown demotes; only a
    number below the floor removes. A liquidity of 0 is unknown in the same way
    (see ``liquidity_usd``).
    """
    if is_closed(row):
        return True, "closed"

    liquidity = liquidity_usd(row)
    if liquidity is not None and liquidity < min_liquidity:
        return True, f"liquidity {liquidity:,.0f} < {min_liquidity:,.0f}"

    volume = volume_1d_usd(row)
    if volume is not None and volume < min_volume:
        return True, f"24h volume {volume:,.0f} < {min_volume:,.0f}"

    return False, ""


def _rank_key(row: dict[str, Any]) -> tuple[float, float]:
    """Most tradeable first. Unknown sorts last without being removed."""
    return (
        -(volume_1d_usd(row) or -1.0),
        -(liquidity_usd(row) or -1.0),
    )


def build(
    state: WakeState,
    *,
    focus_ids: list[str] | None = None,
    exclude_ids: list[str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """``(shortlist_ids, rejected)`` from everything the wake has discovered.

    Every live market is kept — there is deliberately NO cap on length. The
    harness contract says Load Context removes dead markets and passes all the
    rest to Reasoning; the narrowing to a handful happens later, at the
    Reasoning → Decision edge (see ``forward``).

    ``focus_ids`` are pinned to the front and survive the filter — a stage that
    named a market explicitly is asking about that market, and answering "it
    looked thin so I dropped it" is a worse outcome than showing it with its
    numbers attached.
    """
    focus = {_norm(i) for i in (focus_ids or []) if _norm(i)}
    exclude = {_norm(i) for i in (exclude_ids or []) if _norm(i)}
    held = _held_ids(state)
    min_liquidity, min_volume = floors_for(state)

    seen: set[str] = set()
    live: list[tuple[str, dict[str, Any]]] = []
    pinned: list[tuple[str, dict[str, Any]]] = []
    rejected: list[dict[str, Any]] = []

    for key, row in (state.markets.rows or {}).items():
        if not isinstance(row, dict):
            continue
        cid = _norm(row.get("conditionId") or row.get("condition_id") or key)
        if not cid or cid in seen:
            continue
        seen.add(cid)
        if cid in exclude:
            rejected.append(_rejection(cid, row, "excluded by the request"))
            continue
        if cid in focus:
            pinned.append((cid, row))
            continue
        if cid in held:
            # Held markets are always reasonable to reason about — the agent's
            # money is in them and it has to be able to argue its way out.
            live.append((cid, row))
            continue
        dead, reason = is_dead(row, min_liquidity=min_liquidity, min_volume=min_volume)
        if dead:
            rejected.append(_rejection(cid, row, reason))
            continue
        live.append((cid, row))

    live.sort(key=lambda pair: _rank_key(pair[1]))
    ordered = [cid for cid, _ in pinned] + [cid for cid, _ in live]
    return ordered, rejected


def forward(
    state: WakeState,
    *,
    candidates: list[Any] | None = None,
    cap: int = DECISION_BOARD_CAP,
) -> list[str]:
    """The markets Reasoning hands to Decision.

    Harness contract: Load Context passes every live market to Reasoning, and
    Reasoning shares its top markets (2-10) with Decision. The model's choice
    is its ``candidates`` array — those are forwarded verbatim, in the model's
    order, and markets the model did not name do NOT make the board. Padding
    the board back to a fixed width would hand Decision exactly the markets
    Reasoning just argued out.

    Two exceptions to "only what was named":

    - **Pinned markets** ride along: Decision may need to argue an exit on a
      held market, and a market a stage focused on was asked about explicitly.
      They take slots over the trailing candidates.
    - **An empty ``candidates``** means the Reasoning reply was unstructured;
      Decision still needs a board, so the tradeability order Load Context
      built stands in, capped the same way.
    """
    max_keep = min(max(1, int(cap)), DECISION_BOARD_CAP)
    shortlist: list[str] = list(state.markets.shortlist or [])
    known = {_norm(cid) for cid in shortlist}
    focus = {_norm(i) for i in (state.markets.focus_market_ids or [])}
    pinned = focus | _held_ids(state)

    named: list[str] = []
    for cand in candidates or []:
        if isinstance(cand, dict):
            ident = _norm(cand.get("condition_id") or cand.get("slug"))
        else:
            ident = _norm(getattr(cand, "condition_id", "") or getattr(cand, "slug", ""))
        if ident and ident in known and ident not in named:
            named.append(ident)

    if not named:
        return shortlist[:max_keep]

    pinned_missing = [cid for cid in shortlist if cid in pinned and cid not in named]
    board = named[: max(0, max_keep - len(pinned_missing))]
    board += pinned_missing
    return board[:max_keep]


def _rejection(cid: str, row: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "condition_id": cid,
        "question": str(row.get("question") or row.get("title") or "").strip()[:110],
        "reason": reason,
    }


def summarize(rejected: list[dict[str, Any]], *, name_limit: int = 5) -> str:
    """One line the agent can read, plus the worst few by name.

    The count alone is not enough: "dropped 14" invites the model to assume the
    fourteen were irrelevant, when one of them may be the market it was looking
    for.
    """
    if not rejected:
        return ""
    counts: dict[str, int] = {}
    for row in rejected:
        head = str(row.get("reason") or "").split("<")[0].strip() or "dropped"
        key = head.split()[0] if head else "dropped"
        counts[key] = counts.get(key, 0) + 1
    tally = ", ".join(f"{n} {k}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1]))
    lines = [
        f"Dropped {len(rejected)} discovered market(s) before this list: {tally}.",
        'Ask for one back by naming it in a context request if you disagree.',
    ]
    for row in rejected[:name_limit]:
        question = row.get("question") or "(untitled)"
        lines.append(f"  [{row['condition_id']}] \"{question}\" — {row['reason']}")
    return "\n".join(lines)
