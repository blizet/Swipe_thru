"use client";

import { useEffect, useMemo, useState } from "react";
import { cn } from "@/lib/utils";
import { capitalLimitUsd } from "@/lib/agents/capital";
import {
  formatSignedPct,
  formatSignedUsd,
  formatUsd,
  toEpochMs,
} from "@/lib/format";
import {
  positionTag,
  sidePrice,
  type PositionTag,
} from "@/lib/agents/positionStatus";
import {
  peekCatalogGraphs,
  peekCatalogTriggers,
  readCatalogGraphs,
  readCatalogTriggers,
  writeCatalogGraphs,
  writeCatalogTriggers,
} from "@/lib/agents/agentsCache";
import { fetchGraphs, fetchTriggers } from "@/lib/api";
import { marketMarkPrice } from "@/components/desktop/agents/LiveMarketMeta";
import type {
  AgentBankroll,
  AgentGraph,
  AgentTrigger,
  ClosedTrade,
  OpenMarket,
  PositionStatistics,
  Simulation,
} from "@/lib/types";
import { graphDisplayName } from "@/lib/types";

function toneClass(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value) || value === 0) {
    return "text-muted-foreground";
  }
  return value > 0 ? "text-[var(--green)]" : "text-[var(--red)]";
}

function CapabilityItem({ title }: { title: string }) {
  return (
    <li
      className="truncate text-[13px] font-medium text-foreground/90"
      title={title}
    >
      {title}
    </li>
  );
}

function marketLabel(row: OpenMarket | ClosedTrade): string {
  return String(row.title || row.question || "Untitled market").trim();
}

type Row = {
  key: string;
  title: string;
  side: string | null;
  tag: PositionTag;
  stake: number | null;
  entryPrice: number | null;
  exitOrMarkPrice: number | null;
  isLive: boolean;
  pnlUsd: number | null;
  pnlPct: number | null;
  entryAtMs: number;
  exitAtMs: number;
  exitReason: string | null;
  orderState: LiveOrderState | null;
};

/** Venue-side state of a live position, for rows that have one. */
type LiveOrderState = {
  label: string;
  detail: string;
  /** True while the position is not fully settled on the venue. */
  unsettled: boolean;
};

const LIVE_ORDER_LABELS: Record<string, { label: string; unsettled: boolean }> =
  {
    submitting: { label: "Submitting", unsettled: true },
    pending: { label: "Unfilled", unsettled: true },
    partial: { label: "Part filled", unsettled: true },
    matched: { label: "Filled", unsettled: false },
    closing: { label: "Closing", unsettled: true },
    closed: { label: "Closed", unsettled: false },
    failed: { label: "Order failed", unsettled: true },
    pending_settlement: { label: "Awaiting settlement", unsettled: true },
  };

function liveOrderState(sim: Simulation | undefined): LiveOrderState | null {
  const status = String(sim?.live_order_status || "")
    .trim()
    .toLowerCase();
  if (!status) return null;
  const known = LIVE_ORDER_LABELS[status];
  const shares = sim?.shares;
  const detail = [
    shares != null && Number.isFinite(Number(shares))
      ? `${Number(shares).toLocaleString()} shares`
      : null,
    sim?.exchange_order_id ? `order ${sim.exchange_order_id}` : null,
  ]
    .filter(Boolean)
    .join(" · ");
  return {
    label: known?.label ?? status,
    detail,
    unsettled: known?.unsettled ?? true,
  };
}

function toRow(row: OpenMarket | ClosedTrade, index: number): Row {
  const sim = row.simulation;
  const tag = positionTag(sim);
  const entryAtMs = toEpochMs(sim?.entry_at);
  const exitAtMs = toEpochMs(sim?.exit_at);
  const isClosed = tag === "settled" || tag === "closed";
  return {
    key: row.condition_id || `idx:${index}`,
    title: marketLabel(row),
    side: sim?.side ? String(sim.side).toUpperCase() : null,
    tag,
    stake: sim?.stake_usd ?? null,
    // Side-relative: prices are stored YES-space whichever side was bought, so
    // a NO position would otherwise display the complement of what it paid.
    entryPrice: sidePrice(sim?.entry_price, sim?.side),
    exitOrMarkPrice: sidePrice(
      isClosed
        ? sim?.exit_price
        : (marketMarkPrice(row as OpenMarket) ??
            (row as OpenMarket).last_price),
      sim?.side,
    ),
    isLive: !isClosed,
    pnlUsd: isClosed
      ? (sim?.realized_pnl_usd ?? null)
      : (sim?.unrealized_pnl_usd ?? null),
    pnlPct: isClosed
      ? (sim?.realized_pnl_pct ?? null)
      : (sim?.unrealized_pnl_pct ?? null),
    entryAtMs,
    exitAtMs,
    exitReason: sim?.exit_reason || null,
    orderState: liveOrderState(sim),
  };
}

/** Cumulative P&L over time, hand-rolled — no chart library in this codebase.
 * Settled returns form the history and the final point includes the current
 * live unrealized P&L, so open-only agents show their mark-to-market result. */
function EquityCurve({
  startingCapital,
  points,
}: {
  startingCapital: number;
  points: Array<{ atMs: number; pnlUsd: number }>;
}) {
  const width = 640;
  const height = 148;
  const pad = { left: 44, right: 8, top: 10, bottom: 8 };

  const series = useMemo(() => {
    const sorted = [...points].sort((a, b) => a.atMs - b.atMs);
    let running = startingCapital;
    const out: Array<{ x: number; y: number }> = [{ x: 0, y: startingCapital }];
    sorted.forEach((p, i) => {
      running += p.pnlUsd;
      out.push({ x: i + 1, y: running });
    });
    return out;
  }, [points, startingCapital]);

  if (series.length < 2) {
    return (
      <p className="border-t border-border px-1 pt-3 text-[11px] text-muted-foreground">
        Equity curve fills in as positions settle.
      </p>
    );
  }

  const ys = series.map((p) => p.y);
  const minY = Math.min(...ys, startingCapital);
  const maxY = Math.max(...ys, startingCapital);
  const rangeY = maxY - minY || 1;
  const scaleX = (x: number) =>
    pad.left + (x / (series.length - 1)) * (width - pad.left - pad.right);
  const scaleY = (y: number) =>
    height -
    pad.bottom -
    ((y - minY) / rangeY) * (height - pad.top - pad.bottom);

  const path = series
    .map((p, i) => `${i === 0 ? "M" : "L"} ${scaleX(p.x)} ${scaleY(p.y)}`)
    .join(" ");
  const area =
    `${path} L ${scaleX(series[series.length - 1].x)} ${height - pad.bottom} ` +
    `L ${scaleX(0)} ${height - pad.bottom} Z`;

  const last = series[series.length - 1];
  const up = last.y >= startingCapital;
  const lineColor = up ? "var(--green)" : "var(--red)";

  return (
    <svg
      viewBox={`0 0 ${width} ${height}`}
      // min-w-0: SVG viewBox intrinsic width must not inflate the overview
      // flex column past the ChatWorkspace frame (clips the right border).
      className="h-[148px] w-full min-w-0 max-w-full"
      role="img"
      aria-label="Total equity over time"
    >
      <line
        x1={pad.left}
        y1={scaleY(startingCapital)}
        x2={width - pad.right}
        y2={scaleY(startingCapital)}
        stroke="rgba(11, 11, 12,0.14)"
        strokeWidth={1}
        strokeDasharray="3 4"
      />
      <text
        x={pad.left - 6}
        y={scaleY(startingCapital) + 3.5}
        textAnchor="end"
        fontSize={10}
        fill="#5C5C60"
      >
        {formatUsd(startingCapital)}
      </text>
      <path d={area} fill={lineColor} fillOpacity={0.1} />
      <path
        d={path}
        fill="none"
        stroke={lineColor}
        strokeWidth={2}
        strokeLinejoin="round"
        strokeLinecap="round"
      />
      <circle cx={scaleX(last.x)} cy={scaleY(last.y)} r={4} fill={lineColor} />
    </svg>
  );
}

export function AgentPerformanceView({
  open,
  closed,
  bankroll,
  stats,
  agentTriggers = [],
  agentMemory = [],
}: {
  open: OpenMarket[];
  closed: ClosedTrade[];
  bankroll: AgentBankroll | null;
  stats: PositionStatistics | null;
  agentTriggers?: string[];
  agentMemory?: string[];
}) {
  const [triggers, setTriggers] = useState<AgentTrigger[]>(
    () => peekCatalogTriggers() || [],
  );
  const [graphs, setGraphs] = useState<AgentGraph[]>(
    () => peekCatalogGraphs()?.graphs || [],
  );

  useEffect(() => {
    let cancelled = false;
    const warmTriggers = peekCatalogTriggers();
    const warmGraphs = peekCatalogGraphs();
    if (warmTriggers) setTriggers(warmTriggers);
    if (warmGraphs?.graphs) setGraphs(warmGraphs.graphs);

    (async () => {
      if (!warmTriggers) {
        const cached = await readCatalogTriggers().catch(() => null);
        if (!cancelled && cached) setTriggers(cached);
      }
      if (!warmGraphs) {
        const cached = await readCatalogGraphs().catch(() => null);
        if (!cancelled && cached?.graphs) setGraphs(cached.graphs);
      }
      const [triggerFresh, graphFresh] = await Promise.all([
        fetchTriggers().catch(() => null),
        fetchGraphs().catch(() => null),
      ]);
      if (cancelled) return;
      if (triggerFresh) {
        setTriggers(triggerFresh);
        void writeCatalogTriggers(triggerFresh);
      }
      if (graphFresh) {
        setGraphs(graphFresh.graphs);
        void writeCatalogGraphs({
          graphs: graphFresh.graphs,
          activeGraphId: graphFresh.activeGraphId,
        });
      }
    })();

    return () => {
      cancelled = true;
    };
  }, []);

  const triggerItems = useMemo(
    () =>
      agentTriggers.map((id) => {
        const row = triggers.find((t) => t.trigger_id === id);
        return { id, label: row?.name?.trim() || id };
      }),
    [agentTriggers, triggers],
  );

  const memoryItems = useMemo(() => {
    return agentMemory.map((id) => {
      const graph = graphs.find((g) => g.graph_id === id);
      if (graph) return { id, label: graphDisplayName(graph) };
      return { id, label: id };
    });
  }, [agentMemory, graphs]);

  const rows = useMemo(() => {
    const all = [
      ...open.map((r, i) => toRow(r, i)),
      ...closed.map((r, i) => toRow(r, open.length + i)),
    ];
    return all.sort(
      (a, b) => (b.exitAtMs || b.entryAtMs) - (a.exitAtMs || a.entryAtMs),
    );
  }, [open, closed]);

  const closedRows = useMemo(
    () =>
      rows.filter(
        (r) => r.pnlUsd != null && (r.tag === "settled" || r.tag === "closed"),
      ),
    [rows],
  );

  // Prefer live Predexon marks on open rows over stale bankroll.unrealized from
  // agent-state (which only updates on wake/settlement).
  const liveUnrealized = useMemo(() => {
    let sum = 0;
    let any = false;
    for (const row of open) {
      const v = row.simulation?.unrealized_pnl_usd;
      if (v == null || !Number.isFinite(Number(v))) continue;
      sum += Number(v);
      any = true;
    }
    return any ? sum : null;
  }, [open]);

  const liveDeployed = useMemo(() => {
    let sum = 0;
    let any = false;
    for (const row of open) {
      const stake = row.simulation?.stake_usd;
      if (stake == null || !Number.isFinite(Number(stake))) continue;
      if (String(row.simulation?.status || "open").toLowerCase() === "closed") {
        continue;
      }
      sum += Number(stake);
      any = true;
    }
    return any ? sum : null;
  }, [open]);

  const start = bankroll?.starting_capital_usd ?? null;
  const realized = bankroll?.realized_pnl_usd ?? 0;
  const unrealized = liveUnrealized ?? bankroll?.unrealized_pnl_usd ?? 0;
  const deployed = liveDeployed ?? bankroll?.deployed_capital_usd ?? null;
  const capitalLimit =
    start != null
      ? capitalLimitUsd(start, realized)
      : (bankroll?.total_equity_usd ?? null);
  const freeCash =
    capitalLimit != null && deployed != null
      ? Math.max(0, capitalLimit - deployed)
      : (bankroll?.free_cash_usd ?? null);
  const totalPnl = realized + unrealized;
  const totalPct = start ? totalPnl / start : null;
  const settledEquityPoints = closedRows
    .filter((r) => r.exitAtMs > 0 && r.pnlUsd != null)
    .map((r) => ({ atMs: r.exitAtMs, pnlUsd: r.pnlUsd as number }));
  // Add the live mark as the final delta. This lets the curve move with total
  // P&L even when the agent has not closed a position yet.
  const equityPoints =
    unrealized !== 0 || !settledEquityPoints.length
      ? [
          ...settledEquityPoints,
          {
            atMs:
              (settledEquityPoints[settledEquityPoints.length - 1]?.atMs ?? 0) +
              1,
            pnlUsd: unrealized,
          },
        ]
      : settledEquityPoints;

  return (
    <div className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto px-4 py-4 sm:px-5">
      <div className="mx-auto w-full min-w-0 max-w-[960px]">
        <div className="grid grid-cols-1 items-stretch gap-3 sm:grid-cols-2">
          <section className="flex min-w-0 flex-col rounded-2xl border border-border bg-[var(--surface)] px-4 py-3.5 sm:px-5">
            <div className="flex min-w-0 items-baseline justify-between gap-3">
              <p className="text-[12px] font-semibold text-muted-foreground">
                Capital
              </p>
              {stats?.closed_positions ? (
                <p
                  className="shrink-0 text-[11px] tabular-nums text-muted-foreground"
                  title={
                    stats.flat
                      ? `${stats.flat} close(s) booked exactly zero and are counted neither way`
                      : undefined
                  }
                >
                  {/* A flat close is neither a win nor a loss, so with an all-flat
                    book there is no rate to report. Showing "0% win" there reads
                    as "lost every trade" when nothing was won or lost at all. */}
                  {typeof stats.win_rate === "number"
                    ? `${Math.round(stats.win_rate * 100)}% win · `
                    : ""}
                  {stats.wins ?? 0}W / {stats.losses ?? 0}L
                  {stats.flat ? ` / ${stats.flat}F` : ""}
                </p>
              ) : null}
            </div>
            <div className="mt-3 flex flex-col gap-3.5">
              <div className="flex items-end justify-between gap-2">
                <div className="min-w-0 flex-1">
                  <p className="truncate font-mono text-[17px] font-medium tracking-tight tabular-nums text-foreground/90">
                    {formatUsd(capitalLimit ?? start)}
                  </p>
                  <p className="mt-1 text-[11px] text-muted-foreground">
                    Capital limit
                  </p>
                </div>
                <div className="min-w-0 flex-1 border-l border-border pl-3 sm:pl-4">
                  <p className="truncate font-mono text-[17px] font-medium tracking-tight tabular-nums text-foreground/90">
                    {formatUsd(deployed)}
                  </p>
                  <p className="mt-1 text-[11px] text-muted-foreground">
                    Deployed
                  </p>
                </div>
                <div className="min-w-0 flex-1 border-l border-border pl-3 sm:pl-4">
                  <p className="truncate font-mono text-[17px] font-medium tracking-tight tabular-nums text-foreground/90">
                    {formatUsd(freeCash)}
                  </p>
                  <p className="mt-1 text-[11px] text-muted-foreground">Free</p>
                </div>
              </div>
              <div className="flex items-end justify-between gap-2 border-t border-border/80 pt-3">
                <div className="min-w-0 flex-1">
                  <p
                    className={cn(
                      "truncate font-mono text-[17px] font-medium tracking-tight tabular-nums",
                      toneClass(realized),
                    )}
                  >
                    {formatSignedUsd(realized)}
                  </p>
                  <p className="mt-1 text-[11px] text-muted-foreground">
                    Realized
                  </p>
                </div>
                <div className="min-w-0 flex-1 border-l border-border pl-3 sm:pl-4">
                  <p
                    className={cn(
                      "truncate font-mono text-[17px] font-medium tracking-tight tabular-nums",
                      toneClass(unrealized),
                    )}
                  >
                    {formatSignedUsd(unrealized)}
                  </p>
                  <p className="mt-1 text-[11px] text-muted-foreground">
                    Unrealized
                  </p>
                </div>
              </div>
            </div>
          </section>

          <section className="flex min-w-0 flex-col overflow-hidden rounded-2xl border border-border bg-[var(--surface)] px-4 py-3.5 sm:px-5">
            <div className="min-w-0">
              <p className="text-[12px] font-semibold text-muted-foreground">
                <span className={cn("mr-1.5", toneClass(totalPnl))}>
                  {totalPnl >= 0 ? "▲" : "▼"}
                </span>
                Profit/Loss
              </p>
              <p
                className={cn(
                  "mt-0.5 font-mono text-[26px] font-medium tracking-tight tabular-nums",
                  toneClass(totalPnl),
                )}
              >
                {formatSignedUsd(totalPnl)}
              </p>
              <p className="mt-0.5 text-[11px] text-muted-foreground">
                {totalPct != null
                  ? `${formatSignedPct(totalPct)} all time`
                  : "All time"}
              </p>
            </div>
            <div className="mt-auto pt-2">
              <EquityCurve startingCapital={start ?? 0} points={equityPoints} />
            </div>
          </section>
        </div>

        <section className="mt-8">
          <p className="text-[10px] font-bold tracking-[0.12em] text-[var(--amber)] uppercase">
            Agent capabilities
          </p>

          <div className="mt-5 grid grid-cols-2 items-start gap-6">
            <section className="min-w-0">
              <p className="text-[10px] font-semibold tracking-[0.12em] text-[var(--amber)] uppercase">
                Triggers
              </p>
              {triggerItems.length ? (
                <ul className="mt-2.5 flex flex-col gap-1.5">
                  {triggerItems.map((trigger) => (
                    <CapabilityItem key={trigger.id} title={trigger.label} />
                  ))}
                </ul>
              ) : (
                <p className="mt-2.5 text-[12px] text-muted-foreground">
                  No triggers configured.
                </p>
              )}
            </section>

            <section className="min-w-0">
              <p className="text-[10px] font-semibold tracking-[0.12em] text-[var(--amber)] uppercase">
                Memory
              </p>
              {memoryItems.length ? (
                <ul className="mt-2.5 flex flex-col gap-1.5">
                  {memoryItems.map((memory) => (
                    <CapabilityItem key={memory.id} title={memory.label} />
                  ))}
                </ul>
              ) : (
                <p className="mt-2.5 text-[12px] text-muted-foreground">
                  No memory graph connected.
                </p>
              )}
            </section>
          </div>
        </section>
      </div>
    </div>
  );
}
