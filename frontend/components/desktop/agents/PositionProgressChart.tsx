"use client";

import { useId } from "react";
import { cn } from "@/lib/utils";
import { toEpochMs, formatSignedUsd, formatUsd } from "@/lib/format";
import type { Simulation } from "@/lib/types";
import { positionPayout } from "@/lib/agents/positionStatus";

function toneClass(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value) || value === 0) {
    return "text-muted-foreground";
  }
  return value > 0 ? "text-[var(--green)]" : "text-[var(--red)]";
}

function formatCents(raw: unknown): string {
  const v = Number(raw);
  if (!Number.isFinite(v)) return "—";
  return `${Math.round(v * 100)}¢`;
}

function formatWhenShort(ts: unknown): string {
  const ms = toEpochMs(ts);
  if (!ms) return "—";
  const d = new Date(ms);
  const day = d.getDate();
  const month = d.toLocaleString(undefined, { month: "short" });
  const time = d.toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
  return `${day} ${month}, ${time}`;
}

export function exitThreshold(
  plan: Simulation["exit_plan"] | undefined,
  type: string,
): number | null {
  for (const rule of plan || []) {
    if (String(rule.type || "").toLowerCase() !== type) continue;
    const n = Number(rule.threshold);
    if (Number.isFinite(n)) return n;
  }
  return null;
}

type ChartProps = {
  entryPrice: number | null | undefined;
  currentPrice: number | null | undefined;
  targetPrice: number | null;
  stopPrice: number | null;
  entryAt?: number | string | null;
  checkedAt?: number | string | null;
  className?: string;
  /** Hide title + footer metrics (used when a sibling summary carries them). */
  chrome?: "full" | "chart";
};

/** Target vs current mark — shows how the open position is moving toward exit. */
export function PositionProgressChart({
  entryPrice,
  currentPrice,
  targetPrice,
  stopPrice,
  entryAt,
  checkedAt,
  className,
  chrome = "full",
}: ChartProps) {
  const reactId = useId().replace(/:/g, "");
  const entry = Number(entryPrice);
  const current = Number(currentPrice);
  if (!Number.isFinite(entry) || !Number.isFinite(current)) return null;

  const target =
    targetPrice != null && Number.isFinite(targetPrice) ? targetPrice : null;
  const stop =
    stopPrice != null && Number.isFinite(stopPrice) ? stopPrice : null;

  const width = 560;
  const height = chrome === "chart" ? 168 : 180;
  const pad = {
    top: 16,
    right: target != null || stop != null ? 56 : 20,
    bottom: 30,
    left: 44,
  };
  const innerW = width - pad.left - pad.right;
  const innerH = height - pad.top - pad.bottom;
  const plotBottom = pad.top + innerH;

  const ys = [entry, current, target, stop].filter(
    (v): v is number => v != null && Number.isFinite(v),
  );
  const minY = Math.max(0, Math.min(...ys) - 0.05);
  const maxY = Math.min(1, Math.max(...ys) + 0.05);
  const yRange = Math.max(maxY - minY, 0.1);

  const startMs = toEpochMs(entryAt) || Date.now() - 15 * 60_000;
  const endMs = toEpochMs(checkedAt) || Date.now();
  const span = Math.max(endMs - startMs, 60_000);

  const steps = 28;
  const points: Array<{ x: number; y: number }> = [];
  for (let i = 0; i <= steps; i++) {
    const t = i / steps;
    const eased = 1 - (1 - t) * (1 - t);
    points.push({ x: startMs + span * t, y: entry + (current - entry) * eased });
  }

  const scaleX = (x: number) => pad.left + ((x - startMs) / span) * innerW;
  const scaleY = (y: number) =>
    pad.top + innerH - ((y - minY) / yRange) * innerH;

  const path = points
    .map(
      (p, i) =>
        `${i ? "L" : "M"}${scaleX(p.x).toFixed(1)},${scaleY(p.y).toFixed(1)}`,
    )
    .join(" ");
  const last = points[points.length - 1];
  const area = `${path} L${scaleX(last.x).toFixed(1)},${plotBottom.toFixed(1)} L${scaleX(points[0].x).toFixed(1)},${plotBottom.toFixed(1)} Z`;

  // Left-axis ticks: entry + current (skip if nearly identical).
  const leftTicks: Array<{ v: number; label: string }> = [
    { v: entry, label: formatCents(entry) },
  ];
  if (Math.abs(current - entry) >= 0.02) {
    leftTicks.push({ v: current, label: formatCents(current) });
  }

  const growing = current >= entry;
  const progressToTarget =
    target != null && target !== entry
      ? Math.max(0, Math.min(1, (current - entry) / (target - entry)))
      : null;

  const clipId = `pos-progress-clip-${reactId}`;
  const fillId = `pos-progress-fill-${reactId}`;

  return (
    <section className={cn("min-w-0", className)}>
      {chrome === "full" ? (
        <div>
          <p className="text-[10px] font-bold tracking-[0.12em] text-[var(--amber)] uppercase">
            Position vs target
          </p>
          <p className="mt-1 text-[12px] text-muted-foreground">
            Current mark against take-profit and stop
          </p>
        </div>
      ) : (
        <div className="mb-2.5 flex items-center justify-between gap-2">
          <p className="text-[10px] font-bold tracking-[0.12em] text-[var(--amber)] uppercase">
            Position vs target
          </p>
          <div className="flex shrink-0 items-center gap-3 text-[10px] font-medium text-muted-foreground">
            <span className="inline-flex items-center gap-1.5">
              <span className="size-1.5 rounded-full bg-[var(--amber)]" />
              Current
            </span>
            {target != null ? (
              <span className="inline-flex items-center gap-1.5">
                <span className="size-1.5 rounded-full bg-[var(--green)]" />
                Target
              </span>
            ) : null}
            {stop != null ? (
              <span className="inline-flex items-center gap-1.5">
                <span className="size-1.5 rounded-full bg-[var(--red)]" />
                Stop
              </span>
            ) : null}
          </div>
        </div>
      )}

      <div
        className={cn(
          "overflow-hidden rounded-xl border border-border/70 bg-white",
          chrome === "full" && "mt-3",
          chrome === "chart" && "flex min-h-0 flex-1 flex-col justify-center",
        )}
      >
        <svg
          viewBox={`0 0 ${width} ${height}`}
          className={cn(
            "w-full min-w-0 max-w-full",
            chrome === "chart" ? "h-full min-h-[148px]" : "h-[168px]",
          )}
          role="img"
          aria-label="Position progress toward target"
        >
          <defs>
            <linearGradient id={fillId} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="var(--amber)" stopOpacity="0.18" />
              <stop offset="100%" stopColor="var(--amber)" stopOpacity="0.02" />
            </linearGradient>
            <clipPath id={clipId}>
              <rect
                x={pad.left}
                y={pad.top}
                width={innerW}
                height={innerH}
              />
            </clipPath>
          </defs>

          {/* Plot frame */}
          <rect
            x={pad.left}
            y={pad.top}
            width={innerW}
            height={innerH}
            fill="transparent"
            stroke="rgba(11, 11, 12, 0.06)"
            strokeWidth={1}
            rx={4}
          />

          {/* Soft horizontal guides */}
          {[0.25, 0.5, 0.75].map((t) => {
            const y = pad.top + innerH * (1 - t);
            return (
              <line
                key={`guide-${t}`}
                x1={pad.left}
                y1={y}
                x2={width - pad.right}
                y2={y}
                stroke="rgba(11, 11, 12, 0.05)"
                strokeWidth={1}
              />
            );
          })}

          {stop != null ? (
            <g>
              <line
                x1={pad.left}
                y1={scaleY(stop)}
                x2={width - pad.right}
                y2={scaleY(stop)}
                stroke="var(--red)"
                strokeOpacity={0.85}
                strokeWidth={1.5}
                strokeDasharray="5 4"
              />
              <text
                x={width - pad.right + 6}
                y={scaleY(stop) + 3.5}
                fontSize={10}
                fontWeight={600}
                fill="var(--red)"
              >
                {formatCents(stop)}
              </text>
            </g>
          ) : null}

          {target != null ? (
            <g>
              <line
                x1={pad.left}
                y1={scaleY(target)}
                x2={width - pad.right}
                y2={scaleY(target)}
                stroke="var(--green)"
                strokeOpacity={0.85}
                strokeWidth={1.5}
                strokeDasharray="5 4"
              />
              <text
                x={width - pad.right + 6}
                y={scaleY(target) + 3.5}
                fontSize={10}
                fontWeight={600}
                fill="var(--green)"
              >
                {formatCents(target)}
              </text>
            </g>
          ) : null}

          <g clipPath={`url(#${clipId})`}>
            <path d={area} fill={`url(#${fillId})`} />
            <path
              d={path}
              fill="none"
              stroke="var(--amber)"
              strokeWidth={2.25}
              strokeLinejoin="round"
              strokeLinecap="round"
            />
          </g>

          {/* Entry + current markers (outside clip so stroke stays crisp) */}
          <circle
            cx={scaleX(points[0].x)}
            cy={scaleY(points[0].y)}
            r={3.5}
            fill="#FFFFFF"
            stroke="var(--amber)"
            strokeWidth={1.75}
          />
          <circle
            cx={scaleX(last.x)}
            cy={scaleY(last.y)}
            r={4.5}
            fill="var(--amber)"
            stroke="#FFFFFF"
            strokeWidth={2}
          />

          {leftTicks.map(({ v, label }) => (
            <text
              key={`left-${label}-${v}`}
              x={pad.left - 8}
              y={scaleY(v) + 3.5}
              textAnchor="end"
              fontSize={10}
              fontWeight={500}
              fill="#4E4E52"
            >
              {label}
            </text>
          ))}

          <text
            x={pad.left}
            y={height - 10}
            fontSize={10}
            fontWeight={500}
            fill="#4E4E52"
          >
            Entry {formatWhenShort(entryAt)}
          </text>
          <text
            x={width - pad.right}
            y={height - 10}
            textAnchor="end"
            fontSize={10}
            fontWeight={500}
            fill="#4E4E52"
          >
            Now
          </text>
        </svg>
      </div>

      {chrome === "full" ? (
        <div className="mt-2.5 flex flex-nowrap items-center justify-between gap-3 overflow-x-auto">
          <div className="flex shrink-0 items-center gap-x-4 font-mono text-[11px] tabular-nums text-muted-foreground">
            <span>
              Entry{" "}
              <span className="text-foreground/85">{formatCents(entry)}</span>
            </span>
            <span>
              Current{" "}
              <span className={toneClass(current - entry)}>
                {formatCents(current)}
              </span>
            </span>
            {target != null ? (
              <span>
                Target{" "}
                <span className="text-[var(--green)]">
                  {formatCents(target)}
                </span>
              </span>
            ) : null}
            {progressToTarget != null ? (
              <span>
                Progress{" "}
                <span
                  className={
                    growing ? "text-[var(--green)]" : "text-[var(--red)]"
                  }
                >
                  {Math.round(progressToTarget * 100)}%
                </span>
              </span>
            ) : null}
          </div>
          <div className="flex shrink-0 items-center gap-3 text-[11px] text-muted-foreground">
            <span className="inline-flex items-center gap-1.5">
              <span className="size-1.5 rounded-full bg-[var(--amber)]" />
              Current
            </span>
            {target != null ? (
              <span className="inline-flex items-center gap-1.5">
                <span className="size-1.5 rounded-full bg-[var(--green)]" />
                Target
              </span>
            ) : null}
            {stop != null ? (
              <span className="inline-flex items-center gap-1.5">
                <span className="size-1.5 rounded-full bg-[var(--red)]" />
                Stop
              </span>
            ) : null}
          </div>
        </div>
      ) : null}
    </section>
  );
}

function Stat({
  label,
  value,
  valueClassName,
  title,
}: {
  label: string;
  value: string;
  valueClassName?: string;
  title?: string;
}) {
  return (
    <div className="min-w-0" title={title}>
      <p className="text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase">
        {label}
      </p>
      <p
        className={cn(
          "mt-0.5 truncate font-mono text-[13px] tabular-nums text-foreground/90",
          valueClassName,
        )}
      >
        {value}
      </p>
    </div>
  );
}

export type PositionDecisionStats = {
  estimatedPct?: number | null;
  edgePct?: number | null;
};

/** Agent stake facts (left) + position-vs-target chart (right). */
export function PositionOverview({
  simulation,
  entryPrice,
  currentPrice,
  targetPrice,
  stopPrice,
  entryAt,
  checkedAt,
  decisionStats,
  className,
}: ChartProps & {
  simulation?: Simulation | null;
  decisionStats?: PositionDecisionStats | null;
}) {
  const entry = Number(entryPrice);
  const current = Number(currentPrice);
  if (!Number.isFinite(entry) || !Number.isFinite(current)) return null;

  const side = String(simulation?.side || "yes").trim().toUpperCase() || "YES";
  const stake = Number(simulation?.stake_usd);
  // A closed position has no unrealized P&L; it shows what the close realized.
  const closed = String(simulation?.status || "").trim().toLowerCase() === "closed";
  const upnlUsd = closed
    ? simulation?.realized_pnl_usd
    : simulation?.unrealized_pnl_usd;
  const upnlPct = closed
    ? simulation?.realized_pnl_pct
    : simulation?.unrealized_pnl_pct;
  const markDelta = current - entry;
  const markDeltaCents = Math.round(markDelta * 100);
  const estimatedPct = decisionStats?.estimatedPct;
  const edgePct = decisionStats?.edgePct;
  const payout = positionPayout(simulation);

  return (
    <div
      className={cn(
        "grid min-w-0 gap-4 sm:grid-cols-[minmax(15rem,0.95fr)_minmax(0,1.25fr)] sm:items-stretch",
        className,
      )}
    >
      <aside className="flex h-full min-h-0 min-w-0 flex-col justify-center gap-3.5 py-1">
        <div className="grid grid-cols-3 gap-x-3">
          <Stat label="Entry" value={formatCents(entry)} />
          <Stat label="Side" value={side} />
          <Stat
            label="Stake"
            value={Number.isFinite(stake) ? formatUsd(stake) : "—"}
          />
        </div>
        <div className="grid grid-cols-3 gap-x-3">
          <div className="min-w-0">
            <p className="text-[10px] font-medium tracking-[0.08em] text-muted-foreground uppercase">
              {closed ? "Exit" : "Current"}
            </p>
            <p className="mt-0.5 font-mono text-[13px] tabular-nums text-foreground/90">
              {formatCents(current)}
              <span className={cn("ml-2", toneClass(markDelta))}>
                {markDeltaCents > 0 ? "+" : ""}
                {markDeltaCents}¢
              </span>
            </p>
          </div>
          <Stat
            label="Estimated"
            value={
              estimatedPct != null && Number.isFinite(estimatedPct)
                ? `${estimatedPct}%`
                : "—"
            }
          />
          <Stat
            label="Edge"
            value={
              edgePct != null && Number.isFinite(edgePct)
                ? `${edgePct > 0 ? "+" : ""}${edgePct}%`
                : "—"
            }
            valueClassName={toneClass(edgePct)}
          />
        </div>
        {payout ? (
          <div
            className="min-w-0"
            title={`Paid if ${side} wins: $1 a share. The second figure is the profit over the stake.`}
          >
            <p className="text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase">
              To win
            </p>
            <p className="mt-0.5 truncate font-mono text-[13px] tabular-nums text-foreground/90">
              {formatUsd(payout.payoutUsd)}
              {payout.profitUsd != null ? (
                <span className={cn("ml-2", toneClass(payout.profitUsd))}>
                  {formatSignedUsd(payout.profitUsd)} profit
                </span>
              ) : null}
            </p>
          </div>
        ) : null}
        <Stat
          label={closed ? "Realized" : "Unrealized"}
          value={
            upnlUsd != null && Number.isFinite(Number(upnlUsd))
              ? `${formatSignedUsd(upnlUsd)}${
                  upnlPct != null && Number.isFinite(Number(upnlPct))
                    ? ` · ${Number(upnlPct) >= 0 ? "+" : ""}${Number(upnlPct).toFixed(1)}%`
                    : ""
                }`
              : "—"
          }
          valueClassName={toneClass(
            upnlUsd != null ? Number(upnlUsd) : markDelta,
          )}
        />
        <LiveOrderStat simulation={simulation} />
      </aside>

      <PositionProgressChart
        entryPrice={entryPrice}
        currentPrice={currentPrice}
        targetPrice={targetPrice}
        stopPrice={stopPrice}
        entryAt={entryAt}
        checkedAt={checkedAt}
        chrome="chart"
        className="flex h-full min-w-0 flex-col"
      />
    </div>
  );
}

/** Venue-side wording for a live position's order state. */
const LIVE_ORDER_COPY: Record<string, { label: string; hint: string }> = {
  submitting: { label: "Submitting", hint: "Order sent; no response yet." },
  pending: { label: "Unfilled", hint: "Resting on the book, nothing filled." },
  partial: { label: "Part filled", hint: "Some shares confirmed, rest still working." },
  matched: { label: "Filled", hint: "Shares confirmed on the venue." },
  closing: {
    label: "Closing",
    hint: "Exit filled; waiting on the venue's price before booking P&L.",
  },
  closed: { label: "Closed", hint: "Position unwound on the venue." },
  failed: { label: "Order failed", hint: "The venue rejected the order." },
  pending_settlement: {
    label: "Awaiting settlement",
    hint: "Market stopped trading before the exit; proceeds not yet redeemed.",
  },
};

/**
 * Live execution state. Renders nothing for a paper position, which never has
 * a live_order_status, so the paper panel is unchanged.
 */
function LiveOrderStat({ simulation }: { simulation?: Simulation | null }) {
  const status = String(simulation?.live_order_status || "").trim().toLowerCase();
  if (!status) return null;
  const copy = LIVE_ORDER_COPY[status];
  const shares = simulation?.shares;
  const sharesLabel =
    shares != null && Number.isFinite(Number(shares))
      ? `${Number(shares).toLocaleString()} sh`
      : null;
  return (
    <Stat
      label="Live order"
      value={[copy?.label ?? status, sharesLabel].filter(Boolean).join(" · ")}
      valueClassName={
        status === "failed" || status === "pending_settlement"
          ? "text-[var(--red)]"
          : undefined
      }
      title={
        [copy?.hint, simulation?.exchange_order_id ? `Order ${simulation.exchange_order_id}` : null]
          .filter(Boolean)
          .join(" ") || undefined
      }
    />
  );
}

function humanizeExitReason(reason: string): string {
  switch (reason) {
    case "take_profit":
      return "Take-profit hit";
    case "stop_loss":
      return "Stop-loss hit";
    case "market_closed":
      return "Market resolved";
    case "thesis_invalidated":
      return "Thesis invalidated";
    case "thesis_played_out":
      return "Thesis played out";
    case "priced_in":
      return "Already priced in";
    case "better_use_of_capital":
      return "Better use of capital";
    case "resolution_risk":
      return "Resolution risk";
    case "liquidity_gone":
      return "Liquidity gone";
    case "manual_close":
      return "Manually closed";
    default:
      return reason ? reason.replace(/_/g, " ") : "Closed";
  }
}

/**
 * Why a closed position closed. A mechanical exit (take-profit/stop-loss/
 * market resolution) fired arithmetically with no fresh reasoning attached —
 * this surfaces the market conditions it fired against instead, from
 * exit_criteria_met. An agent exit shows the rationale it gave at the time.
 */
export function ExitSummary({
  simulation,
  className,
}: {
  simulation?: Simulation | null;
  className?: string;
}) {
  const reason = String(simulation?.exit_reason || "").trim();
  if (!simulation || simulation.status !== "closed" || !reason) return null;

  const criteria = Array.isArray(simulation.exit_criteria_met)
    ? simulation.exit_criteria_met
    : [];
  const fired = criteria[0];
  const summary = fired?.summary ? String(fired.summary) : "";

  const contextBits: string[] = [];
  const liquidity = Number(fired?.liquidity_usd);
  if (Number.isFinite(liquidity)) {
    contextBits.push(`liquidity ${formatUsd(liquidity)}`);
  }
  const volume1d = Number(fired?.volume_1d);
  if (Number.isFinite(volume1d)) {
    contextBits.push(`24h volume ${formatUsd(volume1d)}`);
  }

  return (
    <section className={cn("min-w-0", className)}>
      <p className="text-[10px] font-bold tracking-[0.12em] text-[var(--amber)] uppercase">
        Why it closed
      </p>
      <p className="mt-2 text-[13px] font-medium text-foreground/90">
        {humanizeExitReason(reason)}
      </p>
      {summary ? (
        <p className="mt-1 text-[12px] leading-relaxed text-muted-foreground">
          {summary}
        </p>
      ) : null}
      {contextBits.length ? (
        <p className="mt-1.5 text-[11px] text-muted-foreground">
          Market at exit: {contextBits.join(" · ")}
        </p>
      ) : null}
    </section>
  );
}
