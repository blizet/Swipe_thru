"use client";

import {
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { CircleHelp, MessageSquare, Sparkles } from "lucide-react";
import { apiJsonWhenStored } from "@/lib/api";
import { formatUsd } from "@/lib/format";
import { cn } from "@/lib/utils";
import { polymarketMarketUrl } from "@/lib/markets/polymarketUrl";
import {
  peekMarketCharts,
  peekMarketDetail,
  readMarketCharts,
  readMarketDetail,
  writeMarketCharts,
  writeMarketDetail,
} from "@/lib/markets/marketsCache";
import type { MarketCard } from "@/components/chat/ChatMessage";

/* -------------------------------------------------------------------------- */
/* Types                                                                       */
/* -------------------------------------------------------------------------- */

type ChartPoint = { x: number; y: number };

type MarketDetail = MarketCard & {
  endDate?: string | null;
  volume?: number | null;
  liquidity?: number | null;
  eventSlug?: string;
  event_slug?: string;
  url?: string;
};

type ChartsPayload = {
  error?: string;
  candlesticks?: {
    candlesticks?: Array<{
      end_period_ts?: number;
      price?: { close?: number };
    }>;
  };
};

type OpenInterestPayload = {
  error?: string;
  open_interest_over_time?: Array<{
    timestamp?: number;
    open_interest_usd?: number;
  }>;
};

type DetailPayload = {
  error?: string;
  market?: MarketDetail;
};

type Props = {
  market: MarketCard | null;
  onClose?: () => void;
  /**
   * `viewport` — fixed right overlay over the whole page (default, chat).
   * `contained` — absolute overlay filling the nearest positioned parent
   * (agent details pane); not portaled to document.body.
   * `embedded` — inline in the parent flow (no overlay / close chrome).
   * `docked` — inline column that shares the page (no scrim); the parent
   * shrinks the neighboring content to make room.
   */
  variant?: "viewport" | "contained" | "embedded" | "docked";
  /** Embedded only: rendered after the market summary (prices + meta). */
  afterSummary?: ReactNode;
  /** "Brainstorm this": send the market into Brainstorm (open to guests). */
  onBrainstorm?: (market: MarketCard, url: string) => void;
  /** "Take to chat": put the market in the composer, unsent, any mode. */
  onTakeToChat?: (market: MarketCard, url: string) => void;
  /**
   * A closed position's market never moves again — once the cache already
   * holds detail/charts for it, skip revalidating. Does not affect
   * the first load: cache misses still fetch once regardless of this flag.
   */
  frozen?: boolean;
};

/* Light-theme chart inks (mirror --chart-price / --chart-interest). */
const CHART_COLORS = {
  price: "#0B0B0C",
  openInterest: "#5C5C60",
};

const SECTION_TIPS = {
  price_history: "How this market's implied Yes price has changed over time.",
  open_interest: "Total capital committed to this market over time.",
};

const MONTHS_FULL = [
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
const MONTHS_ABBR = [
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

/* -------------------------------------------------------------------------- */
/* Helpers                                                                     */
/* -------------------------------------------------------------------------- */

function conditionIdOf(market: MarketCard | null | undefined): string {
  return String(market?.conditionId || market?.condition_id || "").trim();
}

function hasOutcomePrices(market: MarketDetail | null | undefined): boolean {
  const names = market?.outcomes || [];
  const prices = market?.outcomePrices || [];
  return (
    names.length > 0 &&
    prices.some((p) => Number.isFinite(Number(p)) && Number(p) > 0)
  );
}

function needsEnrichment(market: MarketDetail | null | undefined): boolean {
  if (!market) return true;
  if (!hasOutcomePrices(market)) return true;
  const volume = Number(market.volume);
  const liquidity = Number(market.liquidity);
  const endDate = String(market.endDate || "").trim();
  if (
    (!Number.isFinite(volume) || volume === 0) &&
    (!Number.isFinite(liquidity) || liquidity === 0)
  ) {
    return true;
  }
  return !endDate;
}

function polymarketUrl(market: MarketDetail | null | undefined): string {
  if (!market) return "";
  return polymarketMarketUrl({
    url: market.url,
    slug: market.slug || market.market_slug,
    eventSlug: market.eventSlug || market.event_slug,
    conditionId: conditionIdOf(market),
  });
}

function formatOutcomeCents(raw: unknown): string {
  const v = Number(raw);
  if (!Number.isFinite(v)) return "—";
  return `${Math.round(v * 100)}¢`;
}

function formatVolumeOrDash(n: unknown): string {
  const v = Number(n);
  if (!Number.isFinite(v) || v === 0) return "—";
  if (v >= 1_000_000) return `$${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `$${(v / 1_000).toFixed(1)}K`;
  return formatUsd(v);
}

function formatMarketDate(value: unknown): string {
  if (!value) return "—";
  const raw = String(value).trim();
  if (!raw) return "—";
  if (/^\d{4}$/.test(raw)) return raw;

  const datePart = raw.split("T")[0];
  const parts = datePart.match(/^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?$/);
  if (parts) {
    const year = parts[1];
    const monthStr = parts[2];
    const dayStr = parts[3];
    const shortYear = `'${String(year).slice(-2)}`;
    if (!monthStr) return year;
    const monthIdx = Number(monthStr) - 1;
    if (monthIdx < 0 || monthIdx > 11) return raw;
    if (!dayStr) return `${MONTHS_ABBR[monthIdx]}${shortYear}`;
    const day = Number(dayStr);
    if (!Number.isFinite(day) || day < 1) {
      return `${MONTHS_ABBR[monthIdx]}${shortYear}`;
    }
    return `${day} ${MONTHS_FULL[monthIdx]}${shortYear}`;
  }

  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return raw;
  return `${d.getUTCDate()} ${MONTHS_FULL[d.getUTCMonth()]}'${String(
    d.getUTCFullYear(),
  ).slice(-2)}`;
}

function priceChipClass(name: string): string {
  const n = String(name || "").trim().toLowerCase();
  if (n === "yes") return "market-detail__price market-detail__price--yes";
  if (n === "no") return "market-detail__price market-detail__price--no";
  return "market-detail__price";
}

/* -------------------------------------------------------------------------- */
/* Small UI pieces                                                             */
/* -------------------------------------------------------------------------- */

function TipButton({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const btnRef = useRef<HTMLButtonElement | null>(null);
  const popRef = useRef<HTMLSpanElement | null>(null);
  const [box, setBox] = useState<{ top: number; left: number } | null>(null);

  useLayoutEffect(() => {
    if (!open) {
      setBox(null);
      return;
    }

    const place = () => {
      const btn = btnRef.current;
      const pop = popRef.current;
      if (!btn || !pop) return;
      const rect = btn.getBoundingClientRect();
      const width = pop.offsetWidth;
      const height = pop.offsetHeight;
      const margin = 8;
      const left = Math.max(
        margin,
        Math.min(rect.right - width, window.innerWidth - width - margin),
      );
      let top = rect.bottom + 6;
      if (top + height > window.innerHeight - margin) {
        top = Math.max(margin, rect.top - height - 6);
      }
      setBox((prev) =>
        prev && prev.top === top && prev.left === left ? prev : { top, left },
      );
    };

    place();

    const onPointer = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (target && btnRef.current?.contains(target)) return;
      setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };

    document.addEventListener("pointerdown", onPointer, true);
    document.addEventListener("keydown", onKey);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      document.removeEventListener("pointerdown", onPointer, true);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [open]);

  return (
    <span
      className={`market-detail__tip-wrap${open ? " market-detail__tip-wrap--open" : ""}`}
    >
      <button
        ref={btnRef}
        type="button"
        className="market-detail__tip-btn"
        aria-label="What does this section show?"
        aria-expanded={open}
        onClick={(e) => {
          e.stopPropagation();
          setOpen((value) => !value);
        }}
      >
        <CircleHelp
          className="market-detail__tip-icon"
          strokeWidth={2.25}
          aria-hidden="true"
        />
      </button>
      {open
        ? createPortal(
            <span
              ref={popRef}
              className="market-detail__tip-popover market-detail__tip-popover--open"
              role="tooltip"
              style={{
                top: box?.top ?? 0,
                left: box?.left ?? 0,
                visibility: box ? "visible" : "hidden",
              }}
            >
              {text}
            </span>,
            document.body,
          )
        : null}
    </span>
  );
}

function SectionHead({
  title,
  tip,
  emphasize = false,
}: {
  title: string;
  tip: string;
  emphasize?: boolean;
}) {
  return (
    <div className="market-detail__section-head">
      <h3
        className={cn(
          "market-detail__chart-title",
          emphasize && "market-detail__chart-title--heading",
        )}
      >
        {title}
      </h3>
      <TipButton text={tip} />
    </div>
  );
}

function LineChart({
  points,
  color,
  valueLabel,
  compact = false,
}: {
  points: ChartPoint[];
  color: string;
  valueLabel: "price" | "volume";
  compact?: boolean;
}) {
  const valid = points.filter(
    (p) => Number.isFinite(p.y) && Number.isFinite(p.x),
  );
  if (!valid.length) {
    return <p className="market-detail__chart-empty">No chart data available.</p>;
  }

  const width = 480;
  const height = compact ? 118 : 140;
  const pad = compact
    ? { top: 8, right: 6, bottom: 8, left: 36 }
    : { top: 6, right: 2, bottom: 10, left: 22 };
  const innerW = width - pad.left - pad.right;
  const innerH = height - pad.top - pad.bottom;
  const xs = valid.map((p) => p.x);
  const ys = valid.map((p) => p.y);
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs);
  const minY = Math.min(...ys);
  const maxY = Math.max(...ys);
  const xRange = maxX - minX;
  const yRange = maxY - minY;
  const isSinglePoint = valid.length === 1;
  const isFlat = yRange === 0;

  const scaleX = (x: number) =>
    isSinglePoint || xRange === 0
      ? pad.left + innerW / 2
      : pad.left + ((x - minX) / xRange) * innerW;
  const scaleY = (y: number) =>
    isFlat
      ? pad.top + innerH / 2
      : pad.top + innerH - ((y - minY) / yRange) * innerH;

  const path = valid
    .map(
      (p, i) =>
        `${i ? "L" : "M"}${scaleX(p.x).toFixed(1)},${scaleY(p.y).toFixed(1)}`,
    )
    .join(" ");
  const area = `${path} L${scaleX(valid[valid.length - 1].x).toFixed(1)},${(
    pad.top + innerH
  ).toFixed(1)} L${scaleX(valid[0].x).toFixed(1)},${(pad.top + innerH).toFixed(1)} Z`;

  // Compact: only top/bottom ticks so the chart feels lighter.
  const yTicks = isFlat
    ? [minY]
    : compact
      ? [minY, maxY]
      : [minY, minY + yRange / 2, maxY];

  return (
    <svg
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="Chart"
      className={compact ? "market-detail__chart-svg--compact" : undefined}
    >
      {yTicks.map((v) => {
        const y = scaleY(v);
        const label =
          valueLabel === "price"
            ? `${Math.round(v * 100)}¢`
            : formatVolumeOrDash(v);
        return (
          <g key={`${v}-${y}`}>
            <line
              x1={pad.left}
              y1={y}
              x2={width - pad.right}
              y2={y}
              stroke="rgba(11, 11, 12,0.08)"
              strokeWidth={1}
            />
            <text
              x={pad.left - 5}
              y={y + 3.5}
              textAnchor="end"
              fontSize={compact ? 11 : 10}
              fill={compact ? "rgba(11, 11, 12,0.85)" : "#5C5C60"}
              fontWeight={compact ? 500 : 400}
            >
              {label}
            </text>
          </g>
        );
      })}
      {!isSinglePoint && !compact ? (
        <path d={area} fill={color} fillOpacity={0.08} />
      ) : null}
      <path
        d={path}
        fill="none"
        stroke={color}
        strokeWidth={compact ? 1.25 : 2}
        strokeLinejoin="round"
        strokeLinecap="round"
        opacity={compact ? 0.85 : 1}
      />
      {isSinglePoint ? (
        <circle
          cx={scaleX(valid[0].x)}
          cy={scaleY(valid[0].y)}
          r={compact ? 2.5 : 3.5}
          fill={color}
        />
      ) : null}
    </svg>
  );
}

/* -------------------------------------------------------------------------- */
/* Modal                                                                       */
/* -------------------------------------------------------------------------- */

export function MarketDetailModal({
  market,
  onClose,
  variant = "viewport",
  afterSummary,
  onBrainstorm,
  onTakeToChat,
  frozen = false,
}: Props) {
  const titleId = useId();
  const open = Boolean(market);
  const contained = variant === "contained";
  const embedded = variant === "embedded";
  const docked = variant === "docked";
  const overlay = !embedded && !docked;
  const [detail, setDetail] = useState<MarketDetail | null>(null);
  const [enriching, setEnriching] = useState(false);
  const [pricePoints, setPricePoints] = useState<ChartPoint[]>([]);
  const [oiPoints, setOiPoints] = useState<ChartPoint[]>([]);
  const [priceStatus, setPriceStatus] = useState<
    "loading" | "ready" | "empty" | "error"
  >("loading");
  const [oiStatus, setOiStatus] = useState<
    "loading" | "ready" | "empty" | "error"
  >("loading");
  const [priceError, setPriceError] = useState("");
  const [oiError, setOiError] = useState("");
  const fetchGen = useRef(0);

  const active = detail || market;

  useEffect(() => {
    if (!market) {
      setDetail(null);
      setPricePoints([]);
      setOiPoints([]);
      return;
    }

    const gen = ++fetchGen.current;
    const seed = market as MarketDetail;
    const cid = conditionIdOf(seed);

    // SWR: paint IndexedDB/memory cache immediately, then revalidate.
    const warmDetail = cid ? peekMarketDetail(cid) : null;
    const warmCharts = cid ? peekMarketCharts(cid) : null;
    const initialDetail = warmDetail
      ? ({ ...seed, ...warmDetail } as MarketDetail)
      : seed;
    setDetail(initialDetail);
    setEnriching(needsEnrichment(initialDetail));

    if (warmCharts?.pricePoints?.length) {
      setPricePoints(warmCharts.pricePoints);
      setPriceStatus("ready");
    } else {
      setPricePoints([]);
      setPriceStatus("loading");
    }
    if (warmCharts?.oiPoints?.length) {
      setOiPoints(warmCharts.oiPoints);
      setOiStatus("ready");
    } else {
      setOiPoints([]);
      setOiStatus("loading");
    }
    setPriceError("");
    setOiError("");

    void (async () => {
      if (cid) {
        const [cachedDetail, cachedCharts] = await Promise.all([
          warmDetail ? Promise.resolve(warmDetail) : readMarketDetail(cid),
          warmCharts ? Promise.resolve(warmCharts) : readMarketCharts(cid),
        ]);
        if (gen !== fetchGen.current) return;
        if (cachedDetail) {
          setDetail((prev) => ({ ...(prev || seed), ...cachedDetail }));
          setEnriching(needsEnrichment({ ...seed, ...cachedDetail }));
        }
        if (cachedCharts?.pricePoints?.length) {
          setPricePoints(cachedCharts.pricePoints);
          setPriceStatus("ready");
        }
        if (cachedCharts?.oiPoints?.length) {
          setOiPoints(cachedCharts.oiPoints);
          setOiStatus("ready");
        }
      }

      // The three panel routes read stored rows. One the control plane is
      // still preparing answers `pending`, so each polls on its own and none
      // holds up the others.
      const isCurrent = () => gen === fetchGen.current;

      if (!(frozen && warmDetail) && needsEnrichment(seed) && cid) {
        const params = new URLSearchParams({ condition_id: cid });
        const slug = seed.slug || seed.market_slug || "";
        const title = seed.question || seed.title || "";
        if (slug) params.set("slug", slug);
        if (title) params.set("title", title);
        void (async () => {
          try {
            const result = await apiJsonWhenStored<DetailPayload>(
              `/api/markets/detail?${params.toString()}`,
              isCurrent,
            );
            if (!isCurrent()) return;
            if (result?.res.ok && result.data?.market) {
              const merged = { ...seed, ...result.data.market };
              setDetail(merged);
              void writeMarketDetail(cid, merged);
            }
          } catch {
            /* keep snapshot / cache */
          } finally {
            if (isCurrent()) setEnriching(false);
          }
        })();
      } else {
        if (cid) void writeMarketDetail(cid, initialDetail);
        setEnriching(false);
      }

      if (!cid) {
        if (gen !== fetchGen.current) return;
        setPriceStatus("empty");
        setOiStatus("empty");
        return;
      }

      // Price and open interest are separate stored rows; each chart polls
      // its own and keeps the other's points when writing the local cache.
      const saveCharts = (part: Partial<Record<"pricePoints" | "oiPoints", ChartPoint[]>>) => {
        const current = peekMarketCharts(cid) || { pricePoints: [], oiPoints: [] };
        void writeMarketCharts(cid, { ...current, ...part });
      };

      void (async () => {
        try {
          if (frozen && warmCharts?.pricePoints?.length) return;
          const params = new URLSearchParams({
            condition_id: cid,
            interval: "1440",
            granularity: "week",
          });
          const result = await apiJsonWhenStored<ChartsPayload>(
            `/api/markets/charts?${params.toString()}`,
            isCurrent,
          );
          if (gen !== fetchGen.current) return;
          if (!result) {
            throw new Error("Price history is still being prepared. Check back shortly.");
          }
          const { res, data } = result;
          if (!res.ok) throw new Error(data?.error || "Could not load price history.");

          const candles = data?.candlesticks?.candlesticks || [];
          const nextPrice = candles
            .map((c) => ({
              x: Number(c.end_period_ts),
              y: Number(c.price?.close),
            }))
            .filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));
          if (nextPrice.length) {
            setPricePoints(nextPrice);
            setPriceStatus("ready");
            setDetail((prev) => {
              if (!prev || hasOutcomePrices(prev)) return prev;
              const yes = nextPrice[nextPrice.length - 1].y;
              if (!Number.isFinite(yes) || yes <= 0) return prev;
              return {
                ...prev,
                outcomes: ["Yes", "No"],
                outcomePrices: [yes, Math.max(0, 1 - yes)],
              };
            });
            saveCharts({ pricePoints: nextPrice });
          } else if (!warmCharts?.pricePoints?.length) {
            setPriceStatus("empty");
          }
        } catch (err) {
          if (gen !== fetchGen.current) return;
          if (warmCharts?.pricePoints?.length) return;
          setPriceStatus("error");
          setPriceError(
            err instanceof Error ? err.message : "Could not load price history.",
          );
        }
      })();

      void (async () => {
        try {
          if (frozen && warmCharts?.oiPoints?.length) return;
          const params = new URLSearchParams({ condition_id: cid });
          const result = await apiJsonWhenStored<OpenInterestPayload>(
            `/api/markets/open-interest?${params.toString()}`,
            isCurrent,
          );
          if (gen !== fetchGen.current) return;
          if (!result) {
            throw new Error("Open interest is unavailable right now.");
          }
          const { res, data } = result;
          if (!res.ok) throw new Error(data?.error || "Could not load open interest.");

          const nextOi = (data?.open_interest_over_time || [])
            .map((p) => ({ x: Number(p.timestamp), y: Number(p.open_interest_usd) }))
            .filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));
          if (nextOi.length) {
            setOiPoints(nextOi);
            setOiStatus("ready");
            saveCharts({ oiPoints: nextOi });
          } else if (!warmCharts?.oiPoints?.length) {
            setOiStatus("empty");
          }
        } catch (err) {
          if (gen !== fetchGen.current) return;
          if (warmCharts?.oiPoints?.length) return;
          setOiStatus("error");
          setOiError(
            err instanceof Error ? err.message : "Could not load open interest.",
          );
        }
      })();


    })();
  }, [market, frozen]);

  useEffect(() => {
    if (!open || embedded || !onClose) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, embedded, onClose]);

  useEffect(() => {
    if (!open || embedded || contained || docked) return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = prev;
    };
  }, [open, embedded, contained, docked]);

  const externalUrl = useMemo(() => polymarketUrl(active), [active]);
  const title = active?.question || active?.title || "Untitled market";
  const names = active?.outcomes || [];
  const prices = active?.outcomePrices || [];
  const showPrices = hasOutcomePrices(active);
  if (!open || !active) return null;

  const compactCharts = contained || embedded;

  const panel = (
      <div
        className={
          embedded
            ? "market-detail market-detail--panel market-detail--embedded"
            : docked
              ? "market-detail market-detail--panel market-detail--docked"
              : contained
                ? "market-detail market-detail--panel market-detail--contained"
                : "market-detail market-detail--panel"
        }
        role={docked ? "dialog" : undefined}
        aria-labelledby={docked ? titleId : undefined}
        style={
          contained
            ? {
                width: "40%",
                minWidth: 260,
                maxWidth: 420,
                height: "100%",
                flex: "0 0 40%",
              }
            : undefined
        }
        tabIndex={-1}
        onClick={overlay ? (e) => e.stopPropagation() : undefined}
      >
        <header
          className="market-detail__head"
          style={
            embedded
              ? {
                  padding: "12px 0",
                  margin: 0,
                  border: "none",
                  borderTop: "1px solid rgba(11, 11, 12, 0.06)",
                  borderBottom: "none",
                  background: "transparent",
                }
              : undefined
          }
        >
          {!embedded || (overlay && onClose) ? (
            <div className="market-detail__actions">
              {!embedded && externalUrl ? (
                <a
                  className="market-detail__polymarket"
                  href={externalUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  aria-label="Open on Polymarket"
                >
                  <svg
                    viewBox="0 0 24 24"
                    width="16"
                    height="16"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" />
                    <polyline points="15 3 21 3 21 9" />
                    <line x1="10" y1="14" x2="21" y2="3" />
                  </svg>
                </a>
              ) : null}
              {(overlay || docked) && onClose ? (
                <button
                  type="button"
                  className="market-detail__close"
                  aria-label="Close market details"
                  onClick={onClose}
                >
                  <svg
                    viewBox="0 0 24 24"
                    width="18"
                    height="18"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2.3"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <line x1="18" y1="6" x2="6" y2="18" />
                    <line x1="6" y1="6" x2="18" y2="18" />
                  </svg>
                </button>
              ) : null}
            </div>
          ) : null}
          {embedded ? (
            <h2 className="sr-only" id={titleId}>
              {title}
            </h2>
          ) : (
            <h2 className="market-detail__title" id={titleId}>
              {title}
            </h2>
          )}
          {!embedded && !docked && (onBrainstorm || onTakeToChat) ? (
            <div className="market-detail__handoff">
              {onBrainstorm ? (
                <button
                  type="button"
                  className="market-detail__handoff-btn market-detail__handoff-btn--primary"
                  onClick={() => onBrainstorm(active, externalUrl)}
                >
                  <Sparkles size={14} strokeWidth={2.2} aria-hidden="true" />
                  Brainstorm this
                </button>
              ) : null}
              {onTakeToChat ? (
                <button
                  type="button"
                  className="market-detail__handoff-btn"
                  onClick={() => onTakeToChat(active, externalUrl)}
                >
                  <MessageSquare size={14} strokeWidth={2.2} aria-hidden="true" />
                  Take to chat
                </button>
              ) : null}
            </div>
          ) : null}
          {embedded ? (
            <div
              className="market-detail__survey-top"
              style={{
                display: "flex",
                flexDirection: "row",
                flexWrap: "nowrap",
                alignItems: "baseline",
                gap: "0 12px",
                margin: 0,
                padding: 0,
                overflowX: "auto",
                whiteSpace: "nowrap",
              }}
            >
              {showPrices
                ? names.slice(0, 4).map((name, i) => (
                    <span
                      key={`${name}-${i}`}
                      className={priceChipClass(name)}
                      style={{ flexShrink: 0 }}
                    >
                      {name}: {formatOutcomeCents(prices[i])}
                    </span>
                  ))
                : (
                    <span
                      className={
                        enriching
                          ? "market-detail__price market-detail__price--loading"
                          : "market-detail__price"
                      }
                      style={{ flexShrink: 0 }}
                    >
                      {enriching ? "Fetching…" : "Price unavailable"}
                    </span>
                  )}
              {(
                [
                  [
                    "End date",
                    enriching && !active.endDate
                      ? "Fetching…"
                      : formatMarketDate(active.endDate),
                  ],
                  [
                    "Volume",
                    enriching && !Number(active.volume)
                      ? "Fetching…"
                      : formatVolumeOrDash(active.volume),
                  ],
                  [
                    "Liquidity",
                    enriching && !Number(active.liquidity)
                      ? "Fetching…"
                      : formatVolumeOrDash(active.liquidity),
                  ],
                ] as const
              ).map(([label, value]) => (
                <span
                  key={label}
                  className="market-detail__meta-item"
                  style={{ flexShrink: 0, display: "inline-flex", gap: 6 }}
                >
                  <span className="market-detail__meta-label">{label}</span>
                  <span
                    className={
                      value === "Fetching…"
                        ? "market-detail__meta-value market-detail__meta-value--loading"
                        : "market-detail__meta-value"
                    }
                  >
                    {value}
                  </span>
                </span>
              ))}
            </div>
          ) : (
            <div className="market-detail__prices">
              {showPrices
                ? names.slice(0, 4).map((name, i) => (
                    <span key={`${name}-${i}`} style={{ display: "contents" }}>
                      {i > 0 ? (
                        <span className="market-detail__price-sep">·</span>
                      ) : null}
                      <span className={priceChipClass(name)}>
                        {name}: {formatOutcomeCents(prices[i])}
                      </span>
                    </span>
                  ))
                : enriching
                  ? (
                      <span className="market-detail__price market-detail__price--loading">
                        Fetching…
                      </span>
                    )
                  : (
                      <span className="market-detail__price">
                        Price unavailable
                      </span>
                    )}
              {docked && onBrainstorm ? (
                <button
                  type="button"
                  className="market-detail__handoff-btn market-detail__brainstorm-icon"
                  aria-label="Brainstorm this market"
                  title="Brainstorm this market"
                  onClick={() => onBrainstorm(active, externalUrl)}
                >
                  <Sparkles size={17} strokeWidth={2.2} aria-hidden="true" />
                </button>
              ) : null}
            </div>
          )}
        </header>

        <div className="market-detail__body">
          {!embedded ? (
            <div className="market-detail__meta">
              {(
                [
                  [
                    "End date",
                    enriching && !active.endDate
                      ? "Fetching…"
                      : formatMarketDate(active.endDate),
                  ],
                  [
                    "Volume",
                    enriching && !Number(active.volume)
                      ? "Fetching…"
                      : formatVolumeOrDash(active.volume),
                  ],
                  [
                    "Liquidity",
                    enriching && !Number(active.liquidity)
                      ? "Fetching…"
                      : formatVolumeOrDash(active.liquidity),
                  ],
                ] as const
              ).map(([label, value], index) => (
                <span key={label} style={{ display: "contents" }}>
                  {index > 0 ? (
                    <span className="market-detail__meta-sep">·</span>
                  ) : null}
                  <span className="market-detail__meta-item">
                    <span className="market-detail__meta-label">{label}</span>
                    <span
                      className={
                        value === "Fetching…"
                          ? "market-detail__meta-value market-detail__meta-value--loading"
                          : "market-detail__meta-value"
                      }
                    >
                      {value}
                    </span>
                  </span>
                </span>
              ))}
            </div>
          ) : null}
          {embedded && afterSummary ? (
            <div
              className="market-detail__after-summary"
              style={{
                marginTop: 0,
                paddingTop: 12,
                borderTop: "none",
              }}
            >
              {afterSummary}
            </div>
          ) : null}
          <div className="market-detail__charts-row">
            <section className="market-detail__chart-section">
              <SectionHead
                title="Price history"
                tip={SECTION_TIPS.price_history}
                emphasize
              />
              <div className="market-detail__chart">
                {priceStatus === "loading" ? (
                  <p className="market-detail__chart-loading">
                    Fetching price history…
                  </p>
                ) : null}
                {priceStatus === "empty" ? (
                  <p className="market-detail__chart-empty">
                    No price history available.
                  </p>
                ) : null}
                {priceStatus === "error" ? (
                  <p className="market-detail__chart-error">{priceError}</p>
                ) : null}
                {priceStatus === "ready" ? (
                  <LineChart
                    points={pricePoints}
                    color={CHART_COLORS.price}
                    valueLabel="price"
                    compact={compactCharts}
                  />
                ) : null}
              </div>
            </section>

            <section className="market-detail__chart-section">
              <SectionHead
                title="Open interest"
                tip={SECTION_TIPS.open_interest}
                emphasize
              />
              <div className="market-detail__chart">
                {oiStatus === "loading" ? (
                  <p className="market-detail__chart-loading">
                    Fetching open interest…
                  </p>
                ) : null}
                {oiStatus === "empty" ? (
                  <p className="market-detail__chart-empty">
                    No open interest data available.
                  </p>
                ) : null}
                {oiStatus === "error" ? (
                  <p className="market-detail__chart-error">{oiError}</p>
                ) : null}
                {oiStatus === "ready" ? (
                  <LineChart
                    points={oiPoints}
                    color={CHART_COLORS.openInterest}
                    valueLabel="volume"
                    compact={compactCharts}
                  />
                ) : null}
              </div>
            </section>
          </div>
        </div>
      </div>
  );

  if (embedded || docked) {
    return (
      <>
        {panel}
      </>
    );
  }

  const node = (
    <>
      <div
        className={
          contained
            ? "market-detail-backdrop market-detail-backdrop--contained"
            : "market-detail-backdrop"
        }
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(e) => {
          if (e.target === e.currentTarget) onClose?.();
        }}
      >
        {panel}
      </div>
    </>
  );

  if (contained) return node;
  if (typeof document === "undefined") return null;
  return createPortal(node, document.body);
}

export default MarketDetailModal;
