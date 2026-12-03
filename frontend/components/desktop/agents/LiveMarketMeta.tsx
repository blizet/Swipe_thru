"use client";

import { cn } from "@/lib/utils";
import { formatSignedUsd, formatUsd } from "@/lib/format";
import { sidePrice } from "@/lib/agents/positionStatus";
import type { OpenMarket, Simulation } from "@/lib/types";

function formatCents(raw: unknown): string {
  const v = Number(raw);
  if (!Number.isFinite(v)) return "—";
  return `${Math.round(v * 100)}¢`;
}

function formatCompactUsd(n: unknown): string {
  const v = Number(n);
  if (!Number.isFinite(v) || v <= 0) return "";
  if (v >= 1_000_000) return `$${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `$${(v / 1_000).toFixed(0)}k`;
  return formatUsd(v);
}

function toneClass(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value) || value === 0) {
    return "text-muted-foreground";
  }
  return value > 0 ? "text-[var(--green)]" : "text-[var(--red)]";
}

/** Current YES-space mark preferring live Predexon overlay. */
export function marketMarkPrice(row: OpenMarket): number | null {
  const live = row.live?.mark;
  if (live != null && Number.isFinite(Number(live))) return Number(live);
  const last = row.last_price;
  if (last != null && Number.isFinite(Number(last))) return Number(last);
  return null;
}

/**
 * Compact live strip for open-market list rows:
 * mark · Δ vs entry · unrealized $/% · muted vol/liq when present.
 */
export function LiveMarketMeta({
  row,
  className,
}: {
  row: OpenMarket;
  className?: string;
}) {
  const sim = row.simulation as Simulation | undefined;
  const side = sim?.side;
  const markYes = marketMarkPrice(row);
  const mark = sidePrice(markYes, side);
  const entry = sidePrice(sim?.entry_price, side);
  const delta =
    mark != null && entry != null ? mark - entry : null;
  const upnlUsd = sim?.unrealized_pnl_usd;
  const upnlPct = sim?.unrealized_pnl_pct;
  const vol = formatCompactUsd(row.live?.volume_24h_usd);
  const liq = formatCompactUsd(row.live?.liquidity_usd);

  if (
    mark == null &&
    upnlUsd == null &&
    !vol &&
    !liq
  ) {
    return null;
  }

  return (
    <p
      className={cn(
        "mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[11px] tabular-nums text-muted-foreground",
        className,
      )}
    >
      {mark != null ? <span className="text-foreground/80">{formatCents(mark)}</span> : null}
      {delta != null ? (
        <span className={toneClass(delta)}>
          {delta > 0 ? "+" : ""}
          {Math.round(delta * 100)}¢
        </span>
      ) : null}
      {upnlUsd != null && Number.isFinite(Number(upnlUsd)) ? (
        <span className={toneClass(Number(upnlUsd))}>
          {formatSignedUsd(upnlUsd)}
          {upnlPct != null && Number.isFinite(Number(upnlPct))
            ? ` (${Number(upnlPct) > 0 ? "+" : ""}${Number(upnlPct).toFixed(1)}%)`
            : ""}
        </span>
      ) : null}
      {vol ? <span className="text-muted-foreground/70">vol {vol}</span> : null}
      {liq ? <span className="text-muted-foreground/70">liq {liq}</span> : null}
    </p>
  );
}
