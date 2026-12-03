"use client";

import { useEffect, useState, type ReactNode } from "react";
import { ChevronDown, ChevronLeft, ChevronRight } from "lucide-react";
import type { Agent, AgentTrigger, TriggerRawEvent } from "@/lib/types";
import {
  fetchAgents,
  fetchTriggerEventSeries,
  fetchTriggerEvents,
  type TriggerEventSeries,
  type TriggerEventSeriesWindow,
} from "@/lib/api";
import { cn } from "@/lib/utils";
import { Switch } from "@/components/ui/switch";
import {
  peekAgentsList,
  peekTriggerEvents,
  readAgentsList,
  readTriggerEvents,
  triggerEventsAgeMs,
  TRIGGER_EVENTS_FRESH_MS,
  writeAgentsList,
  writeTriggerEventsPage,
  writeTriggerEventSeries,
} from "@/lib/agents/agentsCache";

type TriggerDetailPanelProps = {
  trigger: AgentTrigger;
  /** Edit and other actions, shown beside the trigger name. */
  actions?: ReactNode;
  /** Turns Telegram delivery for this trigger on or off. */
  onTelegramChange?: (next: boolean) => void;
  telegramBusy?: boolean;
  /** Running state. The first toggle in the summary row sets this. */
  statusLive?: boolean;
  onStatusChange?: (active: boolean) => void;
  statusBusy?: boolean;
  footer?: ReactNode;
};

const EVENTS_PAGE_SIZE = 20;
const LIVE_POLL_MS = 5000;

const QUIET_LABEL =
  "text-[10px] font-medium tracking-[0.12em] text-black/45 uppercase";

const BOX_HEADING =
  "text-[15px] font-bold tracking-[0.12em] !text-[#274B92] uppercase";

const SECTION_HEADING = "text-[15px] font-semibold tracking-tight !text-[#274B92]";

/** Body copy under a heading: 10% smaller than the 15px heading. */
const UNDER_HEADING = "text-[13.5px]";

function agentNameFor(agent: Agent): string {
  return String(agent.name || agent.agent_id || "").trim();
}

const SHORT_MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

const LONG_MONTHS = [
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
];

function eventInstant(value?: string | null): Date | null {
  const raw = String(value || "").trim();
  if (!raw) return null;
  const ms = Date.parse(raw);
  if (!Number.isFinite(ms)) return null;
  return new Date(ms);
}

function agoLabel(count: number, unit: string): string {
  return count === 1 ? `1 ${unit} ago` : `${count} ${unit}s ago`;
}

/** How long before now this event was received, in the viewer's local time. */
function formatReceivedAgo(value?: string | null, nowMs = Date.now()): string | null {
  const d = eventInstant(value);
  if (!d) return null;
  const seconds = Math.max(0, Math.floor((nowMs - d.getTime()) / 1000));
  if (seconds < 60) return "just now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return agoLabel(minutes, "minute");
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return agoLabel(hours, "hour");
  const days = Math.floor(hours / 24);
  if (days < 7) return agoLabel(days, "day");
  const weeks = Math.floor(days / 7);
  if (weeks < 5) return agoLabel(weeks, "week");
  const months = Math.floor(days / 30);
  if (months < 12) return agoLabel(months, "month");
  return agoLabel(Math.max(1, Math.floor(days / 365)), "year");
}

function formatClock(d: Date): string {
  const hours = String(d.getHours()).padStart(2, "0");
  const minutes = String(d.getMinutes()).padStart(2, "0");
  return `${hours}:${minutes}`;
}

function formatLongDay(d: Date): string {
  return `${d.getDate()} ${LONG_MONTHS[d.getMonth()]}`;
}

/** Provider copy still waiting on the English rewrite. Short text is shown as stored. */
function eventNeedsEnglish(event: TriggerRawEvent): boolean {
  if (event.formatted === true) return false;
  const text = String(event.headline || event.summary || "").trim();
  return text.length >= 8;
}

function eventTitle(event: TriggerRawEvent): string {
  const headline = String(event.headline || "").trim();
  if (headline) return headline;
  const summary = String(event.summary || "").trim();
  if (summary) return summary;
  return `Event ${event.event_id}`;
}

/** Article body. Empty when it only repeats the headline. */
function eventDescription(event: TriggerRawEvent): string {
  const summary = String(event.summary || "").trim();
  if (!summary) return "";
  const headline = String(event.headline || "").trim();
  if (summary === headline) return "";
  return summary;
}

function eventSourceUrl(event: TriggerRawEvent): string {
  const url = String(event.source_url || "").trim();
  if (/^https?:\/\//i.test(url)) return url;
  return "";
}

/** Publisher name, or the URL host when the frame only carried a link. */
function eventSourceLabel(event: TriggerRawEvent, url: string): string {
  const name = String(event.source || "").trim();
  if (name) return name;
  if (!url) return "";
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

function stringList(value: unknown): string[] {
  if (typeof value === "string") {
    return value
      .split(/[,;\n]+/)
      .map((entry) => entry.trim())
      .filter(Boolean);
  }
  if (!Array.isArray(value)) return [];
  return value
    .filter((entry): entry is string => typeof entry === "string")
    .map((entry) => entry.trim())
    .filter(Boolean);
}

/** Coins, symbols, or keywords carried on the stored frame. */
function eventMatchLabels(event: TriggerRawEvent): string[] {
  const payload = event.payload;
  if (!payload) return [];
  const found: string[] = [];
  for (const key of ["keywords", "matched_keywords", "coins", "symbols", "tags"]) {
    const upper = key === "coins" || key === "symbols";
    for (const item of stringList(payload[key]).slice(0, 4)) {
      found.push(upper ? item.toUpperCase() : item);
    }
  }
  return [...new Set(found)].slice(0, 8);
}

function eventAction(event: TriggerRawEvent): string {
  const payload = event.payload;
  if (!payload) return "";
  const raw = payload.action ?? payload.final_action;
  return typeof raw === "string" ? raw.trim() : "";
}

function TriggerEventRow({
  event,
  expanded,
  onToggle,
}: {
  event: TriggerRawEvent;
  expanded: boolean;
  onToggle: () => void;
}) {
  const title = eventTitle(event);
  const receivedAt = event.received_at || event.triggered_at;
  const when = formatReceivedAgo(receivedAt);
  const description = eventDescription(event);
  const sourceUrl = eventSourceUrl(event);
  const sourceLabel = eventSourceLabel(event, sourceUrl);
  const matches = eventMatchLabels(event);
  const action = eventAction(event);

  return (
    <li
      className={cn(
        "bg-white",
        expanded && "rounded-lg ring-1 ring-black/10",
      )}
    >
      <button
        type="button"
        aria-expanded={expanded}
        onClick={onToggle}
        className="flex w-full items-start gap-3 px-2 py-3 text-left"
      >
        <span
          className={cn(
            "min-w-0 flex-1 text-[14px] font-medium leading-snug text-[#000]",
            expanded && "font-semibold",
          )}
        >
          {title}
        </span>
        {when ? (
          <time
            dateTime={receivedAt || undefined}
            className="shrink-0 pt-px text-[12px] leading-snug whitespace-nowrap text-black/55"
          >
            {when}
          </time>
        ) : null}
        <ChevronDown
          aria-hidden="true"
          className={cn(
            "mt-0.5 size-4 shrink-0 text-black/35 transition-transform",
            expanded && "rotate-180",
          )}
        />
      </button>
      {expanded ? (
        <div className="space-y-3 px-2 pb-3">
          <div>
            <p className="text-[12px] font-bold tracking-[0.12em] !text-[#274B92] uppercase">Source</p>
            {sourceUrl ? (
              <a
                href={sourceUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="mt-1 block text-[14px] leading-relaxed break-all text-black underline decoration-black/25 underline-offset-2 hover:decoration-black"
              >
                {sourceLabel && sourceLabel !== sourceUrl
                  ? `${sourceLabel} · ${sourceUrl}`
                  : sourceUrl}
              </a>
            ) : (
              <p className="mt-1 text-[14px] leading-relaxed text-black/70">
                {sourceLabel || "No source for this event."}
              </p>
            )}
          </div>
          <div>
            <p className="text-[12px] font-bold tracking-[0.12em] !text-[#274B92] uppercase">Description</p>
            <p className="mt-1 text-[14px] leading-relaxed text-[#000]">
              {description || "No description for this event."}
            </p>
          </div>
          {matches.length ? (
            <div>
              <p className={QUIET_LABEL}>Matched</p>
              <ul className="mt-1.5 flex flex-wrap gap-1.5">
                {matches.map((label) => (
                  <li
                    key={label}
                    className="rounded-full border border-[#E5E5E5] bg-white px-2 py-0.5 text-[11px] text-black"
                  >
                    {label}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {action ? (
            <div>
              <p className={QUIET_LABEL}>Agent action</p>
              <p className={`mt-1 ${UNDER_HEADING} leading-relaxed text-black`}>{action}</p>
            </div>
          ) : null}
        </div>
      ) : null}
    </li>
  );
}

function Stat({
  label,
  value,
  aside,
}: {
  label: string;
  value: string;
  aside?: string;
}) {
  return (
    <div className="min-w-0">
      <p className={SECTION_HEADING}>{label}</p>
      <p className="mt-1 flex items-baseline gap-2 leading-none">
        <span className={`${UNDER_HEADING} font-semibold tracking-tight text-black tabular-nums`}>
          {value}
        </span>
        {aside ? (
          <span className="truncate text-[13px] font-normal text-black/50">
            {aside}
          </span>
        ) : null}
      </p>
    </div>
  );
}

const SERIES_WINDOWS: {
  id: TriggerEventSeriesWindow;
  label: string;
  phrase: string;
}[] = [
  { id: "15m", label: "15 min", phrase: "the last 15 minutes" },
  { id: "1h", label: "1 hr", phrase: "the last hour" },
  { id: "7d", label: "7 days", phrase: "the last 7 days" },
];

function seriesPointLabel(
  start: string,
  window: TriggerEventSeriesWindow,
  count: number,
): string {
  const instant = eventInstant(start);
  if (!instant) return String(count);
  if (window === "7d") {
    return `${instant.getDate()} ${SHORT_MONTHS[instant.getMonth()]} · ${count}`;
  }
  return `${formatClock(instant)} · ${count}`;
}

function seriesAxisLabel(
  start: string | undefined,
  window: TriggerEventSeriesWindow,
): string {
  const instant = eventInstant(start);
  if (!instant) return "";
  if (window === "7d") {
    return `${instant.getDate()} ${SHORT_MONTHS[instant.getMonth()]}`;
  }
  return formatClock(instant);
}

function seriesBarHeight(count: number, max: number): number {
  if (count <= 0 || max <= 0) return 0;
  return Math.max(3, (count / max) * 82);
}

function EventsReceivedChart({
  window,
  series,
  loading,
  error,
  onWindow,
}: {
  window: TriggerEventSeriesWindow;
  series: TriggerEventSeries | null;
  loading: boolean;
  error: string | null;
  onWindow: (next: TriggerEventSeriesWindow) => void;
}) {
  const [hover, setHover] = useState<number | null>(null);
  const phrase =
    SERIES_WINDOWS.find((item) => item.id === window)?.phrase ||
    "the last 15 minutes";
  const buckets = series?.buckets || [];
  const total = series?.total ?? 0;
  const max = buckets.reduce((peak, bar) => Math.max(peak, bar.count), 0);
  const hasActivity = max > 0;
  const barWidth = buckets.length ? Math.min(0.2, 0.9 / buckets.length) : 0;
  const hoverBar = hover != null ? buckets[hover] : null;
  const hoverPct =
    hover == null || buckets.length === 0
      ? 0
      : ((hover + 0.5) / buckets.length) * 100;
  const hoverTip = 92 - seriesBarHeight(hoverBar?.count ?? 0, max);
  const hoverTranslateX =
    hoverPct < 8 ? "0%" : hoverPct > 92 ? "-100%" : "-50%";

  return (
    <section className="mt-6">
      <div className="flex items-baseline justify-between gap-3">
        <h2 className={SECTION_HEADING}>Events received</h2>
        <div className="flex items-center gap-3" role="group" aria-label="Event window">
          {SERIES_WINDOWS.map((item) => {
            const selected = item.id === window;
            return (
              <button
                key={item.id}
                type="button"
                aria-pressed={selected}
                onClick={() => onWindow(item.id)}
                className={cn(
                  "text-[12px]",
                  selected
                    ? "font-medium text-black"
                    : "text-black/40 hover:text-black/70",
                )}
              >
                {item.label}
              </button>
            );
          })}
        </div>
      </div>
      <p className={`mt-1 ${UNDER_HEADING} text-black/72`}>
        {loading ? "…" : error ? error : `${total} in ${phrase}`}
      </p>
      {loading && !hasActivity ? (
        <div
          role="status"
          className="mt-3 flex h-20 items-center justify-center rounded-lg border border-black/[0.06] bg-black/[0.02] text-[12px] text-black/45"
        >
          Loading event activity…
        </div>
      ) : error && !hasActivity ? null : !hasActivity ? (
        <div className="mt-3 flex h-20 flex-col items-center justify-center rounded-lg border border-dashed border-black/15 bg-black/[0.02] text-center">
          <p className="text-[13px] font-medium text-black/65">
            No events in this time range
          </p>
          <p className="mt-1 text-[11px] text-black/40">
            Events will appear here when this trigger fires.
          </p>
        </div>
      ) : (
        <div className="mt-3 pt-8">
          <div className="relative h-24">
            <svg
              viewBox={`0 0 ${buckets.length} 100`}
              preserveAspectRatio="none"
              role="img"
              aria-label={`${total} events in ${phrase}, shown by time bucket`}
              className="block h-full w-full"
              onMouseLeave={() => setHover(null)}
              onMouseMove={(event) => {
                if (!buckets.length) return;
                const rect = event.currentTarget.getBoundingClientRect();
                if (rect.width <= 0) return;
                const ratio = (event.clientX - rect.left) / rect.width;
                const index = Math.floor(ratio * buckets.length);
                setHover(Math.max(0, Math.min(buckets.length - 1, index)));
              }}
            >
              <line
                x1="0"
                x2={buckets.length}
                y1="92"
                y2="92"
                stroke="#E5E5E5"
                strokeWidth="1"
                vectorEffect="non-scaling-stroke"
              />
              {buckets.map((bar, index) => {
                if (bar.count <= 0) return null;
                const height = seriesBarHeight(bar.count, max);
                return (
                  <rect
                    key={bar.start || index}
                    x={index + 0.5 - barWidth / 2}
                    y={92 - height}
                    width={barWidth}
                    height={height}
                    rx={barWidth / 2}
                    fill="var(--amber)"
                    fillOpacity={hover === index ? 1 : 0.78}
                  />
                );
              })}
            </svg>
            {hoverBar ? (
              <p
                className="pointer-events-none absolute z-10 whitespace-nowrap bg-white px-1 text-[11px] text-black tabular-nums"
                style={{
                  left: `${hoverPct}%`,
                  top: `${hoverTip}%`,
                  transform: `translate(${hoverTranslateX}, calc(-100% - 6px))`,
                }}
              >
                {seriesPointLabel(hoverBar.start, window, hoverBar.count)}
              </p>
            ) : null}
          </div>
          <div className="mt-1 flex justify-between text-[10px] text-black/40 tabular-nums">
            <span>{seriesAxisLabel(buckets[0]?.start, window)}</span>
            <span>{seriesAxisLabel(buckets[buckets.length - 1]?.start, window)}</span>
          </div>
        </div>
      )}
    </section>
  );
}

const TRIGGER_TYPE_COPY: Record<string, { badge: string; detail: string }> = {
  news: { badge: "News", detail: "News monitoring" },
  market: { badge: "Market", detail: "Market monitoring" },
  twitter: { badge: "Twitter", detail: "Twitter monitoring" },
  wallet: { badge: "Wallet", detail: "Wallet monitoring" },
};

function triggerTypeCopy(row: AgentTrigger): { badge: string; detail: string } {
  const key = String(row.source_type || "").trim().toLowerCase();
  const known = TRIGGER_TYPE_COPY[key];
  if (known) return known;
  const label = key ? key.charAt(0).toUpperCase() + key.slice(1) : "Trigger";
  return { badge: label, detail: key ? `${label} monitoring` : "Monitoring" };
}

/** The store persists ``{ form, newsliquid }``; older rows were flat. */
function savedForm(row: AgentTrigger): Record<string, unknown> {
  const outer = (row.raw_config || {}) as Record<string, unknown>;
  const form = outer.form;
  if (form && typeof form === "object") return form as Record<string, unknown>;
  return outer;
}

/** Missing means on: the store defaults Telegram delivery to enabled. */
function telegramEnabled(row: AgentTrigger): boolean {
  const cfg = savedForm(row);
  if (typeof cfg.telegram_notify === "boolean") return cfg.telegram_notify;
  return row.telegram_notify !== false;
}

function triggerDescription(row: AgentTrigger): string {
  const cfg = savedForm(row);
  const direct =
    (typeof cfg.description === "string" && cfg.description.trim()) ||
    (typeof cfg.thesis === "string" && cfg.thesis.trim()) ||
    String(row.thesis_text || "").trim();
  if (direct) return direct;
  return "Watches for matching signals and fires when conditions are met.";
}

function listText(
  value: unknown,
  format: (text: string) => string = (text) => text,
): string {
  return [...new Set(stringList(value).map(format).filter((text) => text !== "any"))].join(
    ", ",
  );
}

function humanizeToken(value: string): string {
  const words = value.replace(/[_-]+/g, " ").replace(/\s+/g, " ").trim().toLowerCase();
  if (!words) return "";
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function windowPhrase(seconds: unknown): string {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n % 3600 === 0) {
    const hours = n / 3600;
    return hours === 1 ? "1 hour" : `${hours} hours`;
  }
  if (n % 60 === 0) {
    const minutes = n / 60;
    return minutes === 1 ? "1 min" : `${minutes} min`;
  }
  return `${n} sec`;
}

const PLATFORM_LABELS: Record<string, string> = {
  polymarket: "Polymarket",
  hyperliquid: "Perps",
};

type ConfigLine = { label: string; value: string };

type TriggerConfiguration = {
  fields: ConfigLine[];
  groups: { title: string; lines: ConfigLine[] }[];
};

function matchTypeLabel(value: string): string {
  const key = value.trim().toLowerCase();
  if (key === "exact") return "Exact";
  if (key === "contains") return "Contains";
  return humanizeToken(value);
}

function groupLines(group: Record<string, unknown>): ConfigLine[] {
  const items = group.items;
  if (!Array.isArray(items)) return [];
  const lines: ConfigLine[] = [];
  for (const item of items) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    if (typeof row.summary === "string" && row.summary.trim()) {
      lines.push({ label: "Summary", value: row.summary.trim() });
    }
    if (row.metric != null) {
      const metric = String(row.metric);
      const op = String(row.operator || row.op || ">=");
      const raw = row.value != null ? String(row.value) : "";
      if (metric === "news_score") {
        lines.push({
          label: "News score",
          value: [op, raw].filter(Boolean).join(" "),
        });
      } else {
        lines.push({ label: "Metric", value: humanizeToken(metric) });
        const span = windowPhrase(row.window);
        if (span) lines.push({ label: "Window", value: span });
        if (raw) lines.push({ label: "Threshold", value: `${op} ${raw}%` });
      }
    }
    if (row.keywords !== undefined) {
      lines.push({
        label: "Keywords",
        value: listText(row.keywords) || "None",
      });
      const match = row.matchType ?? row.match_type;
      if (typeof match === "string" && match.trim()) {
        lines.push({ label: "Match type", value: matchTypeLabel(match) });
      }
    }
    const eventTypes = row.eventTypes ?? row.event_types;
    if (eventTypes !== undefined) {
      lines.push({
        label: "Event type",
        value: listText(eventTypes, humanizeToken) || "None",
      });
    }
  }
  return lines;
}

function configurationOf(row: AgentTrigger): TriggerConfiguration {
  const cfg = savedForm(row);
  const source = String(row.source_type || cfg.sourceType || cfg.source_type || "")
    .trim()
    .toLowerCase();
  const fields: ConfigLine[] = [
    { label: "Trigger type", value: triggerTypeCopy(row).detail },
  ];

  const scope = (
    label: string,
    value: unknown,
    format?: (text: string) => string,
    empty = "No limit",
  ) => {
    fields.push({ label, value: listText(value, format) || empty });
  };

  if (source === "news") {
    scope("News type", cfg.newsSource ?? cfg.news_source ?? cfg.news_types, undefined, "All");
    scope(
      "Related coins",
      cfg.coin ?? cfg.coins ?? cfg.symbols,
      (text) => text.toUpperCase(),
      "All",
    );
    scope(
      "Excluded coins",
      cfg.excluded_coins ?? cfg.excluded_symbols,
      (text) => text.toUpperCase(),
      "All",
    );
  } else if (source === "market") {
    scope(
      "Symbols",
      cfg.symbols ?? cfg.coin ?? cfg.coins,
      (text) => text.toUpperCase(),
      "All",
    );
    scope(
      "Excluded symbols",
      cfg.excluded_symbols ?? cfg.excluded_coins,
      (text) => text.toUpperCase(),
      "All",
    );
    scope("CEX", cfg.exchanges ?? cfg.cex, (text) => text.toUpperCase(), "All");
  } else if (source === "twitter") {
    const accounts = listText(cfg.twitter_accounts ?? cfg.accounts, (text) =>
      text.startsWith("@") ? text : `@${text.replace(/^@/, "")}`,
    );
    fields.push({ label: "Watch accounts", value: accounts || "None" });
  } else if (source === "wallet") {
    const platform = String(cfg.platform || "").trim().toLowerCase();
    fields.push({
      label: "Platform",
      value: platform ? PLATFORM_LABELS[platform] || humanizeToken(platform) : "Not set",
    });
    fields.push({ label: "Wallets", value: listText(cfg.wallets) || "None" });
  }

  const groups: TriggerConfiguration["groups"] = [];
  if (source !== "wallet") {
    const stored = cfg.condition_groups ?? cfg.groups;
    if (Array.isArray(stored)) {
      for (const group of stored) {
        if (!group || typeof group !== "object") continue;
        const lines = groupLines(group as Record<string, unknown>);
        if (!lines.length) continue;
        groups.push({ title: `Condition ${groups.length + 1}`, lines });
      }
    }
    if (!groups.length) {
      groups.push({
        title: "Condition",
        lines: [{ label: "Condition", value: "No conditions set" }],
      });
    }
  }

  return { fields, groups };
}

/** At most three page indexes, centered on the current page. */
function pageWindow(page: number, pageCount: number): number[] {
  const size = Math.min(3, pageCount);
  let start = Math.max(0, page - 1);
  if (start > pageCount - size) start = Math.max(0, pageCount - size);
  return Array.from({ length: size }, (_, index) => start + index);
}

function EventPager({
  page,
  pageCount,
  busy,
  onPage,
}: {
  page: number;
  pageCount: number;
  busy: boolean;
  onPage: (next: number) => void;
}) {
  if (pageCount <= 1) return null;
  return (
    <nav
      className="mt-3 flex items-center justify-center gap-1"
      aria-label="Event pages"
    >
      <button
        type="button"
        aria-label="Previous page"
        onClick={() => onPage(page - 1)}
        disabled={busy || page <= 0}
        className="flex size-7 items-center justify-center rounded-md text-black hover:bg-[#F5F5F5] disabled:text-black disabled:opacity-100"
      >
        <ChevronLeft className="size-4 text-black" aria-hidden="true" />
      </button>
      {pageWindow(page, pageCount).map((item) => (
        <button
          key={item}
          type="button"
          aria-current={item === page ? "page" : undefined}
          onClick={() => onPage(item)}
          disabled={busy}
          className={cn(
            "min-w-7 rounded-md px-2 py-1 text-[13px] tabular-nums disabled:opacity-40",
            item === page
              ? "bg-[#F5F5F5] font-medium text-black"
              : "text-black/50 hover:bg-[#F5F5F5] hover:text-black",
          )}
        >
          {item + 1}
        </button>
      ))}
      <button
        type="button"
        aria-label="Next page"
        onClick={() => onPage(page + 1)}
        disabled={busy || page >= pageCount - 1}
        className="flex size-7 items-center justify-center rounded-md text-black hover:bg-[#F5F5F5] disabled:text-black disabled:opacity-100"
      >
        <ChevronRight className="size-4 text-black" aria-hidden="true" />
      </button>
    </nav>
  );
}

function agentsUsingTrigger(
  agents: Agent[] | null | undefined,
  triggerId: string,
  ownerAgentId: string,
): Agent[] {
  if (!Array.isArray(agents)) return [];
  const matches = agents.filter(
    (agent) =>
      Array.isArray(agent.enabled_triggers) &&
      agent.enabled_triggers.includes(triggerId),
  );
  if (!matches.length && ownerAgentId) {
    const owner = agents.find((agent) => agent.agent_id === ownerAgentId);
    if (owner) matches.push(owner);
  }
  return matches;
}

export function TriggerDetailPanel({
  trigger,
  actions,
  onTelegramChange,
  telegramBusy = false,
  statusLive = false,
  onStatusChange,
  statusBusy = false,
  footer,
}: TriggerDetailPanelProps) {
  const description = triggerDescription(trigger);
  const configuration = configurationOf(trigger);

  const triggerId = String(trigger.trigger_id || "").trim();
  const ownerAgentId = String(trigger.agent_id || "").trim();
  /** Agents whose enabled_triggers reference this trigger (null = loading). */
  const [usingAgents, setUsingAgents] = useState<Agent[] | null>(() => {
    if (!triggerId) return [];
    const warm = peekAgentsList();
    return warm ? agentsUsingTrigger(warm, triggerId, ownerAgentId) : null;
  });

  useEffect(() => {
    if (!triggerId) {
      setUsingAgents([]);
      return;
    }
    let cancelled = false;

    (async () => {
      const warm = peekAgentsList();
      if (warm) {
        if (!cancelled) {
          setUsingAgents(agentsUsingTrigger(warm, triggerId, ownerAgentId));
        }
        return;
      }

      const cached = await readAgentsList().catch(() => null);
      if (cancelled) return;
      if (cached) {
        setUsingAgents(agentsUsingTrigger(cached, triggerId, ownerAgentId));
        return;
      }

      const agents = await fetchAgents().catch(() => null);
      if (cancelled) return;
      if (agents) {
        void writeAgentsList(agents);
        setUsingAgents(agentsUsingTrigger(agents, triggerId, ownerAgentId));
      } else {
        setUsingAgents([]);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [triggerId, ownerAgentId]);

  const cachedEvents = triggerId ? peekTriggerEvents(triggerId) : null;
  const [events, setEvents] = useState<TriggerRawEvent[]>(
    () => cachedEvents?.events ?? [],
  );
  const [latestEvent, setLatestEvent] = useState<TriggerRawEvent | null>(
    () => cachedEvents?.events[0] ?? null,
  );
  const [eventPage, setEventPage] = useState(0);
  const [selectedEventKey, setSelectedEventKey] = useState<string | null>(null);
  const [eventsLoading, setEventsLoading] = useState(
    () => Boolean(triggerId) && !cachedEvents,
  );
  const [eventsPageLoading, setEventsPageLoading] = useState(false);
  const [eventsError, setEventsError] = useState<string | null>(null);
  const [eventsTotal, setEventsTotal] = useState(() => cachedEvents?.total ?? 0);
  const [eventsFormatting, setEventsFormatting] = useState(
    () => cachedEvents?.formatting ?? false,
  );
  const [seriesWindow, setSeriesWindow] =
    useState<TriggerEventSeriesWindow>("15m");
  const [series, setSeries] = useState<TriggerEventSeries | null>(
    () => cachedEvents?.series["15m"] ?? null,
  );
  const [seriesLoading, setSeriesLoading] = useState(
    () => Boolean(triggerId) && !cachedEvents?.series["15m"],
  );
  const [seriesError, setSeriesError] = useState<string | null>(null);
  const [boundTriggerId, setBoundTriggerId] = useState(triggerId);
  if (triggerId !== boundTriggerId) {
    const nextCache = triggerId ? peekTriggerEvents(triggerId) : null;
    setBoundTriggerId(triggerId);
    setEventPage(0);
    setEvents(nextCache?.events ?? []);
    setLatestEvent(nextCache?.events[0] ?? null);
    setEventsTotal(nextCache?.total ?? 0);
    setEventsFormatting(nextCache?.formatting ?? false);
    setEventsLoading(Boolean(triggerId) && !nextCache);
    setEventsError(null);
    setSeries(nextCache?.series[seriesWindow] ?? null);
    setSeriesLoading(Boolean(triggerId) && !nextCache?.series[seriesWindow]);
    setSeriesError(null);
  }

  useEffect(() => {
    if (!triggerId) {
      setEvents([]);
      setLatestEvent(null);
      setEventsLoading(false);
      setEventsPageLoading(false);
      setEventsError(null);
      setEventsTotal(0);
      setEventsFormatting(false);
      return;
    }
    let cancelled = false;
    const offset = eventPage * EVENTS_PAGE_SIZE;

    async function load() {
      let painted = false;
      if (offset === 0) {
        const stored = peekTriggerEvents(triggerId) ?? (await readTriggerEvents(triggerId));
        if (cancelled) return;
        if (stored) {
          painted = true;
          setEvents(stored.events);
          setEventsTotal(stored.total);
          setEventsFormatting(stored.formatting);
          setLatestEvent(stored.events[0] ?? null);
          setEventsLoading(false);
          setEventsPageLoading(false);
        }
        const age = triggerEventsAgeMs(triggerId);
        if (painted && age != null && age < TRIGGER_EVENTS_FRESH_MS) return;
      }
      if (!painted) setEventsPageLoading(true);
      setEventsError(null);
      try {
        const page = await fetchTriggerEvents(triggerId, {
          limit: EVENTS_PAGE_SIZE,
          offset,
        });
        if (cancelled) return;
        setEvents(page.events);
        setEventsTotal(page.total);
        setEventsFormatting(page.formatting);
        if (offset === 0) {
          setLatestEvent(page.events[0] ?? null);
          void writeTriggerEventsPage(triggerId, {
            events: page.events,
            total: page.total,
            formatting: page.formatting,
          });
        }
      } catch (err: unknown) {
        if (cancelled || painted) return;
        setEvents([]);
        setEventsTotal(0);
        setEventsFormatting(false);
        setEventsError(
          err instanceof Error ? err.message : "Failed to load events.",
        );
      } finally {
        if (!cancelled) {
          setEventsLoading(false);
          setEventsPageLoading(false);
        }
      }
    }

    void load();
    return () => {
      cancelled = true;
    };
  }, [triggerId, eventPage]);

  useEffect(() => {
    if (!triggerId) {
      setSeries(null);
      setSeriesLoading(false);
      setSeriesError(null);
      return;
    }
    let cancelled = false;

    async function load() {
      const stored =
        peekTriggerEvents(triggerId)?.series[seriesWindow] ??
        (await readTriggerEvents(triggerId))?.series[seriesWindow] ??
        null;
      if (cancelled) return;
      if (stored) {
        setSeries(stored);
        setSeriesLoading(false);
        const age = triggerEventsAgeMs(triggerId);
        if (age != null && age < TRIGGER_EVENTS_FRESH_MS) return;
      } else {
        setSeriesLoading(true);
      }
      setSeriesError(null);
      const tzOffsetMin = -new Date().getTimezoneOffset();
      try {
        const next = await fetchTriggerEventSeries(triggerId, seriesWindow, tzOffsetMin);
        if (cancelled) return;
        setSeries(next);
        void writeTriggerEventSeries(triggerId, next);
      } catch (err: unknown) {
        if (cancelled || stored) return;
        setSeries(null);
        setSeriesError(
          err instanceof Error ? err.message : "Failed to load events.",
        );
      } finally {
        if (!cancelled) setSeriesLoading(false);
      }
    }

    void load();
    return () => {
      cancelled = true;
    };
  }, [triggerId, seriesWindow]);

  useEffect(() => {
    if (!triggerId) return;
    let cancelled = false;
    let timer = 0;

    async function refresh() {
      if (document.visibilityState === "hidden") return;
      const tzOffsetMin = -new Date().getTimezoneOffset();
      const offset = eventPage * EVENTS_PAGE_SIZE;
      const [page, head, nextSeries] = await Promise.all([
        fetchTriggerEvents(triggerId, {
          limit: EVENTS_PAGE_SIZE,
          offset,
        }).catch(() => null),
        offset === 0
          ? Promise.resolve(null)
          : fetchTriggerEvents(triggerId, { limit: 1, offset: 0 }).catch(
              () => null,
            ),
        fetchTriggerEventSeries(triggerId, seriesWindow, tzOffsetMin).catch(
          () => null,
        ),
      ]);
      if (cancelled) return;
      if (page) {
        setEvents(page.events);
        setEventsTotal(page.total);
        setEventsFormatting(page.formatting);
        if (offset === 0) {
          setLatestEvent(page.events[0] ?? null);
          void writeTriggerEventsPage(triggerId, {
            events: page.events,
            total: page.total,
            formatting: page.formatting,
          });
        }
      }
      if (head) setLatestEvent(head.events[0] ?? null);
      if (nextSeries) {
        setSeries(nextSeries);
        setSeriesError(null);
        void writeTriggerEventSeries(triggerId, nextSeries);
      }
    }

    function arm() {
      window.clearInterval(timer);
      if (document.visibilityState === "hidden") return;
      timer = window.setInterval(() => {
        void refresh();
      }, LIVE_POLL_MS);
    }

    function onVisibility() {
      if (document.visibilityState === "visible") {
        void refresh();
        arm();
        return;
      }
      window.clearInterval(timer);
    }

    arm();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [triggerId, seriesWindow, eventPage]);

  const shownEvents = eventsFormatting
    ? events.filter((event) => !eventNeedsEnglish(event))
    : events;
  const translating =
    eventsFormatting && shownEvents.length < events.length;

  useEffect(() => {
    if (!triggerId || !eventsFormatting) return;
    let cancelled = false;
    const offset = eventPage * EVENTS_PAGE_SIZE;
    const timer = window.setInterval(() => {
      fetchTriggerEvents(triggerId, { limit: EVENTS_PAGE_SIZE, offset })
        .then((page) => {
          if (cancelled) return;
          setEvents(page.events);
          setEventsTotal(page.total);
          setEventsFormatting(page.formatting);
          if (offset === 0) {
            setLatestEvent(page.events[0] ?? null);
            void writeTriggerEventsPage(triggerId, {
              events: page.events,
              total: page.total,
              formatting: page.formatting,
            });
          }
        })
        .catch(() => {});
    }, 2000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [triggerId, eventsFormatting, eventPage]);

  useEffect(() => {
    const shown = eventsFormatting
      ? events.filter((event) => !eventNeedsEnglish(event))
      : events;
    if (!shown.length) {
      setSelectedEventKey(null);
      return;
    }
    setSelectedEventKey((current) => {
      if (
        current &&
        shown.some(
          (event) => `${event.event_id}:${event.trigger_id}` === current,
        )
      ) {
        return current;
      }
      return null;
    });
  }, [events, eventsFormatting]);

  const pageCount =
    eventsTotal > 0 ? Math.ceil(eventsTotal / EVENTS_PAGE_SIZE) : 0;
  if (pageCount > 0 && eventPage > pageCount - 1) {
    setEventPage(pageCount - 1);
  }

  const matchCount = eventsLoading ? "…" : String(eventsTotal);
  const agentCount = usingAgents === null ? "…" : String(usingAgents.length);
  const latestAt = latestEvent
    ? eventInstant(latestEvent.received_at || latestEvent.triggered_at)
    : null;
  const name = trigger.name || trigger.trigger_id;

  return (
    <div className="h-full min-h-0 flex-1 overflow-y-auto [scrollbar-width:none] [-ms-overflow-style:none] [&::-webkit-scrollbar]:hidden">
      <div className="min-h-full">
        <div className="flex items-start justify-between gap-4">
          <div className="min-w-0">
            <h1 className="truncate text-[20px] font-semibold tracking-tight text-black uppercase">
              {name}
            </h1>
          </div>
          {actions ? <div className="shrink-0">{actions}</div> : null}
        </div>

        <div className="mt-4 max-w-2xl">
          <h2 className={`${BOX_HEADING} !font-extrabold`}>Description</h2>
          <p className={`mt-1.5 ${UNDER_HEADING} leading-relaxed text-black`}>{description}</p>
        </div>

        <div className="mt-5 flex flex-wrap items-start gap-x-8 gap-y-4">
          <div className="shrink-0">
            <p className={SECTION_HEADING}>Status</p>
            <div className="mt-1.5 flex items-center gap-2">
              <Switch
                checked={statusLive}
                disabled={statusBusy || !onStatusChange}
                onCheckedChange={(checked) => onStatusChange?.(checked)}
                aria-label={statusLive ? "Trigger active" : "Trigger paused"}
              />
              <span className={`${UNDER_HEADING} font-semibold tracking-tight text-black`}>
                {statusLive ? "Active" : "Paused"}
              </span>
            </div>
          </div>
          <Stat label="Events detected" value={matchCount} />
          <Stat
            label="Connected agents"
            value={agentCount}
            aside={
              usingAgents?.length
                ? usingAgents.map(agentNameFor).join(", ")
                : undefined
            }
          />
          <Stat
            label="Latest event"
            value={eventsLoading ? "…" : latestAt ? formatClock(latestAt) : "—"}
            aside={latestAt && !eventsLoading ? formatLongDay(latestAt) : undefined}
          />
          <div className="min-w-0">
            <p className={SECTION_HEADING}>Telegram</p>
            <div className="mt-1.5 flex items-center gap-2">
              <Switch
                checked={telegramEnabled(trigger)}
                disabled={telegramBusy || !onTelegramChange}
                onCheckedChange={(checked) => onTelegramChange?.(checked)}
                aria-label={
                  telegramEnabled(trigger)
                    ? "Telegram notifications on"
                    : "Telegram notifications off"
                }
              />
              <span className={`${UNDER_HEADING} font-semibold tracking-tight text-black`}>
                {telegramEnabled(trigger) ? "On" : "Off"}
              </span>
            </div>
          </div>
        </div>

        <section className="mt-6">
          <h2 className={SECTION_HEADING}>Configuration</h2>
          <dl className="mt-3 flex flex-wrap gap-x-10 gap-y-4">
            {configuration.fields.map((field) => (
              <div key={field.label} className="min-w-0 max-w-sm">
                <dt className="text-[15px] font-semibold tracking-tight text-black/72">{field.label}</dt>
                <dd className={`mt-0.5 ${UNDER_HEADING} leading-snug break-words text-black`}>
                  {field.value}
                </dd>
              </div>
            ))}
          </dl>
          {configuration.groups.length ? (
            <div className="mt-5 space-y-4">
              {configuration.groups.map((group) => (
                <div key={group.title}>
                  <p className={SECTION_HEADING}>{group.title}</p>
                  <dl className="mt-1.5 space-y-1">
                    {group.lines.map((line, index) => (
                      <div
                        key={`${group.title}-${line.label}-${index}`}
                        className={`flex gap-4 ${UNDER_HEADING} leading-snug`}
                      >
                        <dt className="w-24 shrink-0 text-black/72">{line.label}</dt>
                        <dd className="min-w-0 break-words text-black">{line.value}</dd>
                      </div>
                    ))}
                  </dl>
                </div>
              ))}
            </div>
          ) : null}
        </section>

        <EventsReceivedChart
          window={seriesWindow}
          series={series}
          loading={seriesLoading}
          error={seriesError}
          onWindow={setSeriesWindow}
        />

        <section className="mt-8">
          <div className="flex items-baseline justify-between gap-3">
            <div>
              <h2 className={SECTION_HEADING}>Event activity</h2>
            </div>
            <p className="text-[13px] tabular-nums text-black/55">
              {eventsLoading
                ? "…"
                : `${eventsTotal} ${eventsTotal === 1 ? "event" : "events"}`}
            </p>
          </div>
          <div className="mt-3">
            {eventsLoading ? (
              <p className="text-[13px] text-black/60">Loading events…</p>
            ) : eventsError ? (
              <p className="text-[13px] text-destructive">{eventsError}</p>
            ) : !events.length ? (
              <p className="text-[13px] text-black/60">No events for this trigger yet.</p>
            ) : !shownEvents.length ? (
              <p className="text-[13px] text-black/50">Translating events…</p>
            ) : (
              <ul className="m-0 list-none divide-y divide-[#E5E5E5] p-0">
                {shownEvents.map((event) => {
                  const key = `${event.event_id}:${event.trigger_id}`;
                  return (
                    <TriggerEventRow
                      key={key}
                      event={event}
                      expanded={selectedEventKey === key}
                      onToggle={() =>
                        setSelectedEventKey((current) =>
                          current === key ? null : key,
                        )
                      }
                    />
                  );
                })}
              </ul>
            )}
            {translating && shownEvents.length ? (
              <p className="mt-2 text-[13px] text-black/45">Translating…</p>
            ) : null}
            <EventPager
              page={eventPage}
              pageCount={pageCount}
              busy={eventsLoading || eventsPageLoading}
              onPage={setEventPage}
            />
          </div>
        </section>
      </div>

      {footer ? (
        <div className="mt-10 border-t border-[#E5E5E5] pt-6 pb-4">{footer}</div>
      ) : null}
    </div>
  );
}
