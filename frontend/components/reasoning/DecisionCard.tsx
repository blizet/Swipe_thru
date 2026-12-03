"use client";

import { toConvictionPct } from "@/lib/aiState";
import type { OrchestratorDecision } from "@/lib/types";
import { cn } from "@/lib/utils";

type DecisionCardProps = {
  decision: OrchestratorDecision;
  className?: string;
  /** Optional counts when evidence arrays aren't hydrated */
  supportingCount?: number;
  contradictingCount?: number;
  /** Hide Market / Edge / EV foot — render separately after thesis. */
  hideMetrics?: boolean;
};

type DecisionMetricsProps = {
  decision: OrchestratorDecision;
  className?: string;
  supportingCount?: number;
  contradictingCount?: number;
};

function toPct(v: number | null | undefined): number | null {
  return toConvictionPct(v);
}

function formatEv(v: number | null | undefined): string | null {
  if (v == null || Number.isNaN(Number(v))) return null;
  const n = Number(v);
  const sign = n > 0 ? "+" : "";
  return `${sign}${n.toFixed(2)}`;
}

/** Scorecard lines like `edge +0.20 conf 0.63 … -> enter YES` — hide from traders. */
function isScorecardFormula(raw?: string | null): boolean {
  const text = String(raw || "").trim();
  if (!text) return false;
  const lower = text.toLowerCase();
  if (lower.includes("ev/$") || lower.includes("ev/$=")) return true;
  if (/\bedge\b/.test(lower) && /\bconf\b/.test(lower)) return true;
  if (/->\s*(enter|ignore|avoid|hold|blocked)\b/i.test(text)) return true;
  if (/\bstake\s*=\s*\$/.test(lower) && /\bconv\b/.test(lower)) return true;
  return false;
}

export function resolveDecisionMetrics(
  decision: OrchestratorDecision,
  supportingCount?: number,
  contradictingCount?: number,
) {
  const market = toPct(decision.market_implied_prob);
  const estimated = toPct(decision.estimated_prob);
  const edgePct =
    decision.edge != null && !Number.isNaN(Number(decision.edge))
      ? Math.round(Number(decision.edge) * 100)
      : market != null && estimated != null
        ? estimated - market
        : null;
  const ev =
    formatEv(decision.expected_value) ?? formatEv(decision.ev_per_dollar);
  const support =
    supportingCount ?? decision.supporting_evidence_ids?.length ?? 0;
  const contradict =
    contradictingCount ?? decision.contradicting_evidence_ids?.length ?? 0;
  const marketUrl = String(decision.market_url || "").trim();
  const metricCount =
    Number(market != null) +
    Number(estimated != null) +
    Number(edgePct != null) +
    Number(ev != null);
  return {
    market,
    estimated,
    edgePct,
    ev,
    support,
    contradict,
    marketUrl,
    metricCount,
  };
}

/** Market / Estimated / Edge / EV + evidence counts. */
export function DecisionMetrics({
  decision,
  className,
  supportingCount,
  contradictingCount,
}: DecisionMetricsProps) {
  const {
    market,
    estimated,
    edgePct,
    ev,
    support,
    contradict,
    marketUrl,
    metricCount,
  } = resolveDecisionMetrics(decision, supportingCount, contradictingCount);

  if (metricCount <= 0 && support <= 0 && contradict <= 0) return null;

  return (
    <div
      className={cn(
        "decision-card",
        edgePct != null && edgePct > 0 && "decision-card--edge-up",
        edgePct != null && edgePct < 0 && "decision-card--edge-down",
        className,
      )}
    >
      <div className="decision-card__foot">
        {metricCount > 0 ? (
          <dl className="decision-card__metrics">
            {market != null ? (
              <div>
                <dt>Market</dt>
                <dd>
                  {marketUrl ? (
                    <a
                      href={marketUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="underline-offset-2 hover:underline"
                    >
                      {market}%
                    </a>
                  ) : (
                    <>{market}%</>
                  )}
                </dd>
              </div>
            ) : null}
            {estimated != null ? (
              <div>
                <dt>Estimated</dt>
                <dd>{estimated}%</dd>
              </div>
            ) : null}
            {edgePct != null ? (
              <div className="decision-card__edge">
                <dt>Edge</dt>
                <dd>
                  {edgePct > 0 ? "+" : ""}
                  {edgePct}%
                </dd>
              </div>
            ) : null}
            {ev != null ? (
              <div>
                <dt>EV</dt>
                <dd>{ev}</dd>
              </div>
            ) : null}
          </dl>
        ) : null}
        <p className="decision-card__evidence">
          <span>{support} Supporting</span>
          <span aria-hidden="true"> · </span>
          <span>{contradict} Contradicting</span>
        </p>
      </div>
    </div>
  );
}

/**
 * Canonical "what did the AI do and why" unit.
 * One accent: the Edge figure (green if positive, red if negative).
 */
export function DecisionCard({
  decision,
  className,
  supportingCount,
  contradictingCount,
  hideMetrics = false,
}: DecisionCardProps) {
  const { edgePct } = resolveDecisionMetrics(
    decision,
    supportingCount,
    contradictingCount,
  );
  const reason = String(decision.reasoning_summary || "").trim();
  const showReason = Boolean(reason) && !isScorecardFormula(reason);

  return (
    <article
      className={cn(
        "decision-card",
        edgePct != null && edgePct > 0 && "decision-card--edge-up",
        edgePct != null && edgePct < 0 && "decision-card--edge-down",
        className,
      )}
    >
      <header className="decision-card__head">
        <span className="decision-card__kicker">Decision</span>
      </header>

      {showReason ? (
        <p className="decision-card__reason">{reason}</p>
      ) : null}

      {!hideMetrics ? (
        <DecisionMetrics
          decision={decision}
          supportingCount={supportingCount}
          contradictingCount={contradictingCount}
        />
      ) : null}
    </article>
  );
}
