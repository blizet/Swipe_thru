"""Market arithmetic for binary prediction markets (YES and NO).

Edge, expected value, and fractional-Kelly stake sizing. That is all this does
now — the agent decides *whether* to enter, and this module only answers "how
much, at most?" and "what is the arithmetic on this pair of probabilities?".

The deterministic scorer that used to live here (score_candidate,
select_best_candidate, decide_action, compute_conviction, and the
evidence-confidence heuristics) is gone. It second-guessed the agent on
judgement grounds and was the main reason the orchestrator abstained on every
historical event. Vetoes are now facts only — see ``loop.vetoes``.
"""
from __future__ import annotations

from contracts.agent.scoring_policy import (
    KELLY_FRACTION,
    MAX_FRACTION,
    PAPER_BANKROLL_USD,
    calibration_sigma,
)


def compute_edge_ev(
    estimated_prob: float | None,
    market_implied_prob: float | None,
) -> tuple[float | None, float | None, float | None]:
    """Return (edge, ev_per_share, ev_per_dollar). Guards m in {0, 1}.

    Both probabilities must describe the same outcome — whichever one is
    actually being bet on. There is no side parameter here and no flipping:
    the caller is responsible for expressing ``estimated_prob`` and
    ``market_implied_prob`` as the probability of that one outcome, however
    it's labeled. Passing a YES-probability against a NO-probability produces
    a meaningless edge.
    """
    if estimated_prob is None or market_implied_prob is None:
        return None, None, None
    p = float(estimated_prob)
    m = float(market_implied_prob)
    edge = p - m
    ev_per_share = edge
    if not (0.0 < m < 1.0):
        return edge, ev_per_share, None
    return edge, ev_per_share, edge / m


def kelly_stake(
    *,
    estimated_prob: float,
    market_implied_prob: float,
    confidence: float,
    bankroll: float = PAPER_BANKROLL_USD,
    kelly_fraction: float = KELLY_FRACTION,
    max_fraction: float = MAX_FRACTION,
) -> float | None:
    """Kelly on the pessimistic end of the agent's own probability.

    Side-agnostic by design: ``estimated_prob`` and ``market_implied_prob``
    must already describe the probability of the specific outcome being bet
    on (whichever side that is) — the caller converts before calling this, and
    nothing here flips anything again. The Kelly formula itself doesn't need
    to know which outcome is labeled YES or NO; it only needs a probability and
    a matching market price for the same outcome.

    **Why this is not textbook Kelly on the point estimate.** Kelly's optimal
    fraction is ``f = p - (1-p)/b`` with ``b = (1-m)/m``. Differentiate it and
    ``df/dp = 1 + 1/b = 1 + m/(1-m)``: at a 50c price a one-point error in ``p``
    moves ``f`` by three points, but at 94c it moves it by seventeen. Textbook
    Kelly fed a point estimate therefore bets *hardest* exactly where the agent
    can least afford to be slightly wrong — it wanted 66% of the bankroll on a
    3.9-point edge at 94c, on an estimate produced by reading news.

    So instead of betting ``p``, bet ``p - sigma``: the worst case the agent's
    own confidence admits.

    What that actually buys, stated precisely, because it is easy to overclaim:
    since ``f`` is linear in ``p``, the stake is scaled by
    ``(edge - sigma) / edge``. That ratio is **independent of price** and
    **strongly dependent on edge width** — a 4-point edge is cut by about 80%
    while a 30-point edge is untouched. So this discriminates on the quality of
    the edge, not on where the price sits. It is the right filter to have: a
    thin edge is precisely the one an estimation error can erase, and it is
    thin edges that a near-0/near-1 price can offer at all (the widest edge
    available at price ``m`` is only ``1 - m``). The correlation with extreme
    prices is a consequence, not the mechanism.

    It also gives the loop a meaningful entry condition for free. ``f`` crosses
    zero exactly at ``p - sigma == m``, so a position is taken **only when the
    edge is larger than the agent's own uncertainty** — which is what having an
    edge means. That is a statement about arithmetic, not a judgement threshold
    someone picked.

    **What this does not fix.** ``f`` is still proportional to ``1/(1-m)``, so
    for a *given* edge that clears sigma, a favourite is still sized larger than
    a long shot. That is genuine Kelly under log utility — the favourite really
    does carry less variance per dollar — and changing it means adopting a
    different objective (capping EV-per-dollar, or a drawdown-aware utility),
    not fixing a bug. Left alone deliberately.

    ``confidence`` sizes ``sigma`` and nothing else. It used to be a plain
    multiplier on the finished stake, which quietly kept negative-expectation
    bets alive: a hair-thin edge scaled by 0.3 confidence is still a bet, when
    the honest answer is no bet at all.

    ``kelly_fraction`` survives as a separate, genuinely different knob:
    ``sigma`` prices *estimation error*, while fractional Kelly prices
    *drawdown tolerance*. Full Kelly maximises long-run log growth and is
    famously brutal to sit through even with perfect probabilities, so scaling
    it down stays a legitimate preference rather than a fudge for bad inputs.

    Returns None when the pair of probabilities admits no position — a market
    at 0 or 1, or an estimate at 0 or 1. Returns 0.0 for a real but
    insufficient edge: a definite "do not bet", not a missing answer.
    """
    p = float(estimated_prob)
    m = float(market_implied_prob)
    if not (0.0 < m < 1.0) or not (0.0 < p < 1.0):
        return None
    b = (1.0 - m) / m
    if b <= 0:
        return None

    p_safe = p - calibration_sigma(confidence)
    if p_safe <= 0.0:
        # The downside of the agent's own band reaches zero: nothing to bet on.
        return 0.0
    p_safe = min(p_safe, 1.0)

    f_full = p_safe - (1.0 - p_safe) / b
    f = min(max(0.0, float(kelly_fraction) * f_full), float(max_fraction))
    return round(max(0.0, float(bankroll) * f), 2)
