"use client";

import type { ReactNode } from "react";
import { Info } from "lucide-react";

import type {
  TwoSidedCandidateAudit,
  TwoSidedScoringAudit,
} from "@/lib/types";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";

type TwoSidedFormulaPanelProps = {
  scoring?: TwoSidedScoringAudit;
  candidates?: TwoSidedCandidateAudit[];
  className?: string;
};

function pct(value: number | null | undefined): string {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return `${(Number(value) * 100).toFixed(1)}%`;
}

function signed(value: number | null | undefined): string {
  if (value == null || Number.isNaN(Number(value))) return "—";
  const number = Number(value);
  return `${number >= 0 ? "+" : ""}${(number * 100).toFixed(1)}pt`;
}

function decimal(value: number | null | undefined): string {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return Number(value).toFixed(3);
}

function selectedMarketRows(
  scoring: TwoSidedScoringAudit | undefined,
  candidates: TwoSidedCandidateAudit[] | undefined,
): TwoSidedCandidateAudit[] {
  if (!candidates?.length) return [];
  const selectedSide = String(scoring?.selected_side || "").toUpperCase();
  const selected = candidates.find(
    (candidate) =>
      candidate.passed &&
      String(candidate.side || "").toUpperCase() === selectedSide,
  );
  if (!selected) return candidates.slice(0, 2);
  const identity = selected.condition_id || selected.slug;
  return candidates.filter(
    (candidate) => (candidate.condition_id || candidate.slug) === identity,
  );
}

function LabelTip({ label, tip }: { label: ReactNode; tip: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="cursor-help underline decoration-dotted decoration-muted-foreground/50 underline-offset-2">
          {label}
        </span>
      </TooltipTrigger>
      <TooltipContent sideOffset={4}>
        <p className="max-w-[240px] text-xs leading-snug">{tip}</p>
      </TooltipContent>
    </Tooltip>
  );
}

/** Compact, deterministic explanation for binary YES/NO score selection. */
export function TwoSidedFormulaPanel({
  scoring,
  candidates,
  className = "",
}: TwoSidedFormulaPanelProps) {
  if (!scoring && !candidates?.length) return null;

  const rows = selectedMarketRows(scoring, candidates);
  const pYes = scoring?.estimated_prob_yes ?? rows[0]?.estimated_prob_yes;
  const mYes =
    scoring?.market_implied_prob_yes ?? rows[0]?.market_implied_prob_yes;
  const selectedSide = String(scoring?.selected_side || "").toUpperCase();

  return (
    <TooltipProvider delayDuration={300}>
      <section
        className={`mt-4 rounded-lg border border-border/60 bg-muted/20 p-3 ${className}`}
        aria-label="Two-sided market scoring"
      >
        <div className="flex items-baseline justify-between gap-3">
          <div className="flex items-center gap-1.5">
            <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
              YES / NO score
            </p>
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  className="inline-flex text-muted-foreground/70 transition-colors hover:text-muted-foreground"
                  aria-label="About YES / NO score"
                >
                  <Info className="size-3" />
                </button>
              </TooltipTrigger>
              <TooltipContent sideOffset={4}>
                <p className="max-w-[260px] text-xs leading-snug">
                  Two-sided scoring: the system scores YES and NO sides; the
                  selected side is the best that passes thresholds. Score
                  formulas: probability_gap uses score = edge; gap_over_price
                  uses score = edge / m.
                </p>
              </TooltipContent>
            </Tooltip>
          </div>
          {selectedSide ? (
            <span className="font-mono text-xs text-foreground">
              Selected: {selectedSide}
            </span>
          ) : null}
        </div>

        <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-2 text-xs">
          <div>
            <dt className="text-muted-foreground">
              <LabelTip
                label="P(YES)"
                tip="Agent's estimated probability that the market resolves YES (from research)."
              />
            </dt>
            <dd className="font-mono text-foreground">{pct(pYes)}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">
              <LabelTip
                label="Market YES"
                tip="Market's current implied YES price from the market snapshot."
              />
            </dt>
            <dd className="font-mono text-foreground">{pct(mYes)}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">
              <LabelTip
                label="P(NO)"
                tip="1 − P(YES): agent's estimated probability of NO."
              />
            </dt>
            <dd className="font-mono text-foreground">
              {pYes == null ? "—" : pct(1 - Number(pYes))}
            </dd>
          </div>
          <div>
            <dt className="text-muted-foreground">
              <LabelTip
                label="Market NO"
                tip="1 − Market YES: market's implied NO price."
              />
            </dt>
            <dd className="font-mono text-foreground">
              {mYes == null ? "—" : pct(1 - Number(mYes))}
            </dd>
          </div>
        </dl>

        {rows.length ? (
          <div className="mt-3 grid gap-2">
            {rows.map((row) => (
              <div
                key={`${row.condition_id || row.slug || "market"}:${row.side || "side"}`}
                className="grid grid-cols-[auto_1fr_auto] items-center gap-2 rounded border border-border/40 px-2 py-1.5 text-xs"
              >
                <span className="font-mono text-muted-foreground">
                  {String(row.side || "—").toUpperCase()}
                </span>
                <span className="text-muted-foreground">
                  <LabelTip
                    label="edge"
                    tip="P − m for YES (or m − P for NO), in probability points."
                  />{" "}
                  {signed(row.edge)} ·{" "}
                  <LabelTip
                    label="score"
                    tip="probability_gap: score = edge. gap_over_price: score = edge / m. Compared to Min score."
                  />{" "}
                  {decimal(row.score)} ·{" "}
                  <LabelTip
                    label="conviction"
                    tip="max(edge, 0) × confidence × liquidity factor. Compared to Min conviction."
                  />{" "}
                  {decimal(row.conviction)}
                </span>
                <span
                  className={
                    row.passed ? "text-[var(--green)]" : "text-muted-foreground"
                  }
                >
                  {row.passed ? "passes" : row.reason || "rejected"}
                </span>
              </div>
            ))}
          </div>
        ) : null}

        <p className="mt-3 text-xs text-muted-foreground">
          <LabelTip
            label="Min score"
            tip="Configured gate from the agent's scoring policy: minimum score required to enter."
          />{" "}
          {decimal(scoring?.score_threshold)} ·{" "}
          <LabelTip
            label="confidence"
            tip="Configured gate from the agent's scoring policy: minimum research confidence required."
          />{" "}
          {pct(scoring?.confidence_threshold)} ·{" "}
          <LabelTip
            label="conviction"
            tip="Configured gate from the agent's scoring policy: minimum conviction required."
          />{" "}
          {decimal(scoring?.conviction_threshold)}
          {scoring?.kelly_stake_usd != null
            ? ` · Kelly $${Number(scoring.kelly_stake_usd).toFixed(2)}`
            : ""}
        </p>
        {scoring?.final_reason ? (
          <p className="mt-1 text-xs text-muted-foreground">
            {scoring.final_reason}
          </p>
        ) : null}
      </section>
    </TooltipProvider>
  );
}
