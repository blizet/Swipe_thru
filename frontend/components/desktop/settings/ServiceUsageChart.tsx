"use client";

import { useState } from "react";
import { formatCp } from "@/components/desktop/settings/cpDisplay";

type ServiceUsageDatum = {
  key: string;
  label: string;
  cp: number;
};

/** Ordered so neighboring slices stay distinct. */
const SEGMENT_COLORS = [
  "#142549",
  "#91ABE1",
  "#0B0B0C",
  "#B5C7EB",
  "#315DB6",
  "#6C90D7",
  "#1E386D",
  "#4874CD",
];
const CHART_SIZE = 240;
const RADIUS = 88;
const STROKE_WIDTH = 30;
const CIRCUMFERENCE = 2 * Math.PI * RADIUS;

export function ServiceUsageChart({
  services,
  total,
}: {
  services: ServiceUsageDatum[];
  total: number;
}) {
  const [hoveredKey, setHoveredKey] = useState<string | null>(null);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const ranked = [...services].sort((a, b) => b.cp - a.cp);
  const chartTotal = total > 0 ? total : ranked.reduce((sum, item) => sum + item.cp, 0);
  const activeKey = hoveredKey ?? selectedKey;
  const activeService = ranked.find((service) => service.key === activeKey);
  const segments = ranked.map((service, index) => {
    const fraction = chartTotal > 0 ? service.cp / chartTotal : 0;
    const length = fraction * CIRCUMFERENCE;
    const gap = Math.min(3, length * 0.15);
    const start = ranked.slice(0, index).reduce(
      (sum, item) => sum + (chartTotal > 0 ? item.cp / chartTotal : 0) * CIRCUMFERENCE,
      0,
    );
    const segment = {
      ...service,
      color: SEGMENT_COLORS[index % SEGMENT_COLORS.length],
      fraction,
      dashLength: Math.max(0, length - gap),
      dashOffset: -(start + gap / 2),
    };
    return segment;
  });

  return (
    <figure className="py-2">
      <div className="grid items-center gap-7 sm:grid-cols-[minmax(0,280px)_minmax(0,1fr)] sm:gap-12">
        <div className="mx-auto w-full max-w-[280px]">
          <div className="relative mx-auto aspect-square w-full max-w-[240px]">
            <svg
              viewBox={`0 0 ${CHART_SIZE} ${CHART_SIZE}`}
              className="h-full w-full overflow-visible"
              role="group"
              aria-label="CP consumption by service"
            >
              <circle
                cx="120"
                cy="120"
                r={RADIUS}
                fill="none"
                stroke="var(--surface-2)"
                strokeWidth={STROKE_WIDTH}
                aria-hidden="true"
              />
              {segments.map((segment) => (
                <circle
                  key={segment.key}
                  cx="120"
                  cy="120"
                  r={RADIUS}
                  fill="none"
                  stroke={segment.color}
                  strokeWidth={activeKey === segment.key ? STROKE_WIDTH + 6 : STROKE_WIDTH}
                  strokeDasharray={`${segment.dashLength} ${CIRCUMFERENCE - segment.dashLength}`}
                  strokeDashoffset={segment.dashOffset}
                  transform="rotate(-90 120 120)"
                  className="cursor-pointer motion-safe:transition-[stroke-width,opacity] motion-safe:duration-200"
                  role="button"
                  tabIndex={0}
                  aria-label={`${segment.label}: ${formatCp(segment.cp)} CP, ${(segment.fraction * 100).toFixed(1)}% of total usage`}
                  onPointerEnter={(event) => {
                    if (event.pointerType !== "touch") setHoveredKey(segment.key);
                  }}
                  onPointerLeave={() => setHoveredKey(null)}
                  onFocus={() => setSelectedKey(segment.key)}
                  onBlur={() => setSelectedKey(null)}
                  onClick={() => setSelectedKey(segment.key)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      setSelectedKey(segment.key);
                    }
                  }}
                />
              ))}
            </svg>
            <div
              className="pointer-events-none absolute inset-0 flex flex-col items-center justify-center px-12 text-center"
              aria-live="polite"
            >
              <span className="max-w-[145px] text-[11px] leading-snug font-medium text-muted-foreground">
                {activeService?.label ?? "Total usage"}
              </span>
              <span className="mt-1.5 whitespace-nowrap font-mono text-[23px] leading-none font-semibold tracking-tight tabular-nums text-foreground">
                {formatCp(activeService?.cp ?? chartTotal)}
                <span className="ml-1 text-xs font-medium text-muted-foreground">CP</span>
              </span>
              {activeService ? (
                <span className="mt-1.5 text-[11px] tabular-nums text-muted-foreground">
                  {(chartTotal > 0 ? (activeService.cp / chartTotal) * 100 : 0).toFixed(1)}% of total
                </span>
              ) : null}
            </div>
          </div>
        </div>

        <ul className="m-0 list-none p-0" aria-label="Services">
          {segments.map((segment) => (
            <li key={segment.key} className="border-b border-black/[0.07] first:border-t">
              <button
                type="button"
                className="flex w-full items-center justify-between gap-3 px-2.5 py-4 text-left outline-none transition-opacity hover:opacity-70 focus-visible:rounded-lg focus-visible:ring-2 focus-visible:ring-black/25"
                aria-label={`${segment.label}: ${formatCp(segment.cp)} CP, ${(segment.fraction * 100).toFixed(1)}% of total usage`}
                aria-pressed={activeKey === segment.key}
                onMouseEnter={() => setHoveredKey(segment.key)}
                onMouseLeave={() => setHoveredKey(null)}
                onFocus={() => setSelectedKey(segment.key)}
                onBlur={() => setSelectedKey(null)}
                onClick={() => setSelectedKey(segment.key)}
              >
                <span className="flex min-w-0 items-center gap-3">
                  <span
                    className="size-2.5 shrink-0 rounded-full"
                    style={{ backgroundColor: segment.color }}
                    aria-hidden="true"
                  />
                  <span className="truncate text-[13px] font-medium text-foreground">
                    {segment.label}
                  </span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      </div>
    </figure>
  );
}
