"use client";

import {
  memo,
  useCallback,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from "react";
import type { ChatResponse, MemorySearch, MemorySearchNode } from "@/lib/types";
import {
  MemorySearchPanel,
  hasMemorySearch,
} from "@/components/chat/MemorySearchPanel";
import { formatSignedPct, formatUsd } from "@/lib/format";
import {
  WalletLookup,
  type WalletLookupPayload,
} from "@/components/chat/WalletLookup";
import {
  LiveSourcesPanel,
  type LiveSourceGroup,
} from "@/components/chat/LiveSourcesPanel";
import {
  AssistantMessageContent,
  PlainAssistantText,
} from "@/components/chat/AssistantMessageContent";
import { ThinkingIndicator } from "@/components/chat/ThinkingIndicator";
import {
  BrainstormProgress,
  BrainstormTraceSummary,
  type BrainstormTrace,
} from "@/components/chat/BrainstormProgress";
import {
  ConsideredNodesPanel,
  type ConsideredNode,
} from "@/components/chat/ConsideredNodesPanel";
import {
  useBrainstormEvidenceDetail,
  type EvidenceDetailSelection,
} from "@/components/chat/BrainstormEvidenceDetailContext";

/* -------------------------------------------------------------------------- */
/* Types                                                                       */
/* -------------------------------------------------------------------------- */

export type ChatRole = "user" | "assistant" | "system";

export type MarketOutcome = string;

export type MarketCard = {
  question?: string;
  title?: string;
  outcomes?: MarketOutcome[];
  outcomePrices?: Array<number | string | null | undefined>;
  volume24hr?: number | null;
  volume?: number | null;
  liquidity?: number | null;
  endDate?: string | null;
  source?: string | null;
  conditionId?: string;
  condition_id?: string;
  slug?: string;
  market_slug?: string;
  eventSlug?: string;
  event_slug?: string;
  url?: string;
  marketGroup?: boolean;
  subMarkets?: MarketCard[];
  subMarketVolumes?: Array<number | null>;
};

export type MarketClarificationChoice = {
  tags?: string[];
  display_label?: string;
  label?: string;
  search?: string;
  market_count?: number;
};

export type MarketClarificationPayload = {
  choices?: MarketClarificationChoice[];
  entity_search?: string;
  umbrella_tag?: string;
  multi_entity_flow?: boolean;
};

export type ChipSelection = {
  tags: string[];
  display_label: string;
  search?: string;
};

export type ChatMessageData = ChatResponse & {
  markets?: MarketCard[];
  sort_mode?: string;
  wallet?: WalletLookupPayload | null;
  pending_market_selection?: MarketClarificationPayload | null;
  pending_thesis_save?: {
    memory_text?: string;
    thesis?: unknown;
  } | null;
  thesis_draft?: {
    statement?: string;
    direction?: string | null;
    confidence?: number | null;
    time_horizon?: string | null;
    mechanism?: string | null;
    evidence_for?: string[];
    evidence_against?: string[];
    invalidation_condition?: string;
    next_tests?: string[];
    related_markets?: string[];
    status?: "draft" | "confirmed";
  } | null;
  episode_uuid?: string | null;
  memory_text?: string | null;
  memory_capture?: {
    status?: "saved" | "skipped" | "failed" | "recall";
    reason?: string;
    memory_text?: string;
    episode_uuid?: string;
  } | null;
  considered_nodes?: ConsideredNode[] | null;
  considered_edges?: Array<{
    id: string;
    source: string;
    target: string;
    name?: string;
    fact?: string;
  }> | null;
  /** The focused Zep memory search this reply drew on, as it ran. */
  memory_search?: MemorySearch | null;
  live_sources?: unknown;
  market_cards?: MarketCard[] | null;
};

export type ChatMessageModel = {
  id: string;
  role: ChatRole;
  text: string;
  pending?: boolean;
  error?: boolean;
  data?: ChatMessageData | null;
  episodeUuid?: string | null;
  memoryText?: string | null;
  /** Composer mode that produced this turn (e.g. shape). */
  sourceMode?: string | null;
  /** True while reply text is still arriving over SSE. */
  streaming?: boolean;
  /** Live tool/stage trace for a Brainstorm turn that is still running. */
  trace?: BrainstormTrace | null;
};

export type ChatMessageCallbacks = {
  onMarketChip: (
    tags: string[],
    displayLabel: string,
    entitySearch: string,
    selections: ChipSelection[],
  ) => void;
  onFollowupText: (text: string) => void;
  onForgetMemory?: (episodeUuid: string) => void;
  onMarketOpen?: (market: MarketCard) => void;
  onConsideredNodesSelect?: (messageId: string, nodes: ConsideredNode[]) => void;
  onConsideredNodesClear?: () => void;
};

type ChatMessageProps = {
  message: ChatMessageModel;
  callbacks: ChatMessageCallbacks;
  consideredNodesSelected?: boolean;
  /** Hide the "Nodes considered" panel (e.g. Brainstorm mode). */
  hideConsideredNodes?: boolean;
};

/* -------------------------------------------------------------------------- */
/* Helpers                                                                     */
/* -------------------------------------------------------------------------- */

function outcomePriceValue(raw: unknown): number | null {
  if (raw == null || raw === "") return null;
  const v = Number(raw);
  if (!Number.isFinite(v)) return null;
  if (v < 0) return 0;
  if (v > 1) return 1;
  return v;
}

function formatOutcomePercent(raw: unknown): string {
  const v = outcomePriceValue(raw);
  if (v == null) return "—";
  return `${Math.round(v * 100)}%`;
}

function formatOutcomePrice(raw: unknown): string {
  return formatOutcomePercent(raw);
}

function formatVolume(raw: unknown): string {
  const v = Number(raw);
  if (!Number.isFinite(v)) return "";
  if (v >= 1_000_000) return `$${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `$${(v / 1_000).toFixed(1)}K`;
  return formatUsd(v);
}

function marketMetricLabel(sortMode: string, market: MarketCard): string {
  if (sortMode === "NEWEST") return market.source || "Polymarket";
  return `24h vol ${formatVolume(market.volume24hr)}`;
}

function marketConditionId(market: MarketCard): string {
  return String(market.conditionId || market.condition_id || "").trim();
}

/* -------------------------------------------------------------------------- */
/* Structured renderers                                                       */
/* -------------------------------------------------------------------------- */

function GroupedMarketCard({
  market,
  sortMode,
  onMarketOpen,
}: {
  market: MarketCard;
  sortMode: string;
  onMarketOpen?: (market: MarketCard) => void;
}) {
  const subs = Array.isArray(market.subMarkets) ? market.subMarkets : [];
  const labels = market.outcomes || [];
  const prices = market.outcomePrices || [];
  const volumes = market.subMarketVolumes || [];
  return (
    <article className="market-card market-card--grouped" role="listitem">
      <div className="market-card__group-header">
        <h3 className="market-card__title market-card__title--grouped">
          {market.question || market.title || "Related markets"}
        </h3>
        <span className="market-card__group-volume">
          {marketMetricLabel(sortMode, market)}
        </span>
      </div>
      <div className="market-card__submarket-list" role="list">
        <div className="market-card__submarket-head" aria-hidden="true">
          <span className="market-card__submarket-head-label">Outcome</span>
          <span className="market-card__submarket-head-vol">Vol</span>
          <span className="market-card__submarket-head-prob">Yes</span>
        </div>
        {subs.map((sub, i) => {
          const priceValue = prices[i] ?? sub.outcomePrices?.[0];
          const volumeValue = volumes[i] ?? sub.volume24hr ?? null;
          const labelText = labels[i] || sub.question || `Market ${i + 1}`;
          const pct = outcomePriceValue(priceValue);
          return (
            <button
              key={sub.conditionId || sub.condition_id || i}
              type="button"
              className="market-card__submarket-row"
              role="listitem"
              onClick={(e) => {
                e.stopPropagation();
                onMarketOpen?.(sub);
              }}
            >
              <span className="market-card__submarket-label">{labelText}</span>
              <span className="market-card__submarket-volume">
                {formatVolume(volumeValue)}
              </span>
              <span className="market-card__submarket-prob">
                <span className="market-card__submarket-prob-bar" aria-hidden="true">
                  <span
                    className="market-card__submarket-prob-fill"
                    style={pct != null ? { width: `${Math.round(pct * 100)}%` } : undefined}
                  />
                </span>
                <span className="market-card__submarket-prob-text">
                  {formatOutcomePercent(priceValue)}
                </span>
              </span>
            </button>
          );
        })}
      </div>
    </article>
  );
}

function SimpleMarketCard({
  market,
  sortMode,
  onMarketOpen,
}: {
  market: MarketCard;
  sortMode: string;
  onMarketOpen?: (market: MarketCard) => void;
}) {
  const names = market.outcomes || [];
  const prices = market.outcomePrices || [];
  const title = market.question || market.title || "Untitled market";
  const openable = Boolean(onMarketOpen);

  return (
    <article
      className={`market-card${openable ? " market-card--link" : ""}`}
      role="listitem"
      tabIndex={openable ? 0 : undefined}
      onClick={openable ? () => onMarketOpen?.(market) : undefined}
      onKeyDown={
        openable
          ? (e) => {
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                onMarketOpen?.(market);
              }
            }
          : undefined
      }
    >
      <div className="market-card__title">{title}</div>
      <div className="market-card__footer">
        <div className="market-card__outcomes">
          {names.slice(0, 4).map((name, i) => (
            <span key={`${name}-${i}`} className="market-card__outcome-text">
              {name}: {formatOutcomePrice(prices[i])}
            </span>
          ))}
        </div>
        <div className="market-card__meta">
          <span className="market-card__metric">
            {marketMetricLabel(sortMode, market)}
          </span>
        </div>
      </div>
    </article>
  );
}

function MarketCards({
  markets,
  sortMode,
  onMarketOpen,
}: {
  markets: MarketCard[];
  sortMode?: string;
  onMarketOpen?: (market: MarketCard) => void;
}) {
  const mode = sortMode || "TRENDING";
  if (!markets.length) return null;

  return (
    <div className="market-cards-wrap">
      <div className="market-cards" role="list">
        {markets.map((market, i) => {
          const isGrouped =
            market.marketGroup &&
            Array.isArray(market.subMarkets) &&
            market.subMarkets.length > 0;
          const key =
            marketConditionId(market) ||
            market.slug ||
            market.market_slug ||
            String(i);
          return isGrouped ? (
            <GroupedMarketCard
              key={key}
              market={market}
              sortMode={mode}
              onMarketOpen={onMarketOpen}
            />
          ) : (
            <SimpleMarketCard
              key={key}
              market={market}
              sortMode={mode}
              onMarketOpen={onMarketOpen}
            />
          );
        })}
      </div>
    </div>
  );
}

function parseGroupedMarketChoice(choice: MarketClarificationChoice): {
  grouped: boolean;
  label: string;
  topic?: string;
  subtopic?: string;
} {
  const label = String(choice.display_label || choice.label || "Option").trim();
  const sep = " · ";
  const idx = label.indexOf(sep);
  if (idx === -1) return { grouped: false, label };
  return {
    grouped: true,
    label,
    topic: label.slice(0, idx).trim(),
    subtopic: label.slice(idx + sep.length).trim(),
  };
}

function isMarketAllChoice(choice: MarketClarificationChoice): boolean {
  const label = String(choice.display_label || choice.label || "").toLowerCase();
  return label.includes("all of the above");
}

function marketChoiceParts(
  choice: MarketClarificationChoice,
  subtopicLabel?: string,
): { label: string; count: number | null } {
  const count =
    typeof choice.market_count === "number" && Number.isFinite(choice.market_count)
      ? choice.market_count
      : null;
  if (subtopicLabel) {
    return {
      label: subtopicLabel.replace(/\s\(\d[\d,]*\)$/, ""),
      count,
    };
  }
  const raw = String(choice.display_label || choice.label || "Option").trim();
  return {
    label: raw.replace(/\s\(\d[\d,]*\)$/, ""),
    count,
  };
}

/** Horizontal chip row — drag empty space / swipe to scroll; taps still select chips. */
function MarketChipRow({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement | null>(null);
  const drag = useRef<{
    pointerId: number;
    startX: number;
    startScroll: number;
    moved: boolean;
  } | null>(null);

  const onPointerDown = useCallback((e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    const el = ref.current;
    if (!el) return;
    // Do not capture yet — capturing on down swallows chip clicks.
    drag.current = {
      pointerId: e.pointerId,
      startX: e.clientX,
      startScroll: el.scrollLeft,
      moved: false,
    };
  }, []);

  const onPointerMove = useCallback((e: ReactPointerEvent<HTMLDivElement>) => {
    const el = ref.current;
    const state = drag.current;
    if (!el || !state || state.pointerId !== e.pointerId) return;
    const dx = e.clientX - state.startX;
    if (!state.moved && Math.abs(dx) > 6) {
      state.moved = true;
      try {
        el.setPointerCapture(e.pointerId);
      } catch {
        /* ignore */
      }
    }
    if (state.moved) {
      el.scrollLeft = state.startScroll - dx;
      e.preventDefault();
    }
  }, []);

  const endDrag = useCallback((e: ReactPointerEvent<HTMLDivElement>) => {
    const el = ref.current;
    const state = drag.current;
    if (!state || state.pointerId !== e.pointerId) return;
    if (el?.hasPointerCapture(e.pointerId)) {
      el.releasePointerCapture(e.pointerId);
    }
    if (state.moved) {
      el?.setAttribute("data-dragging", "true");
      window.setTimeout(() => el?.removeAttribute("data-dragging"), 0);
    }
    drag.current = null;
  }, []);

  return (
    <div
      ref={ref}
      className="market-action-group__chips"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={endDrag}
      onPointerCancel={endDrag}
      onClickCapture={(e) => {
        if (ref.current?.getAttribute("data-dragging") === "true") {
          e.preventDefault();
          e.stopPropagation();
        }
      }}
    >
      {children}
    </div>
  );
}

function MarketClarification({
  payload,
  onSubmit,
}: {
  payload: MarketClarificationPayload;
  onSubmit: ChatMessageCallbacks["onMarketChip"];
}) {
  const choices = useMemo(
    () => payload.choices || [],
    [payload.choices],
  );
  const [selected, setSelected] = useState<Set<number>>(() => new Set());

  const layout = useMemo(() => {
    const groups: Array<{
      topic: string;
      items: Array<{
        choice: MarketClarificationChoice;
        choiceIdx: number;
        subtopic?: string;
      }>;
    }> = [];
    const groupByTopic = new Map<string, (typeof groups)[number]>();
    const standalone: Array<{
      choice: MarketClarificationChoice;
      choiceIdx: number;
      mode: "flat" | "all";
      label?: string;
    }> = [];

    choices.forEach((choice, choiceIdx) => {
      if (isMarketAllChoice(choice)) {
        standalone.push({ choice, choiceIdx, mode: "all" });
        return;
      }
      const parsed = parseGroupedMarketChoice(choice);
      if (parsed.grouped && parsed.topic) {
        let group = groupByTopic.get(parsed.topic);
        if (!group) {
          group = { topic: parsed.topic, items: [] };
          groupByTopic.set(parsed.topic, group);
          groups.push(group);
        }
        group.items.push({ choice, choiceIdx, subtopic: parsed.subtopic });
        return;
      }
      standalone.push({
        choice,
        choiceIdx,
        mode: "flat",
        label: parsed.label,
      });
    });

    const flatOnly = standalone.filter((item) => item.mode === "flat");
    const topicTag = String(payload.umbrella_tag || "").trim();
    if (
      !groups.length &&
      flatOnly.length >= 2 &&
      topicTag &&
      !payload.multi_entity_flow
    ) {
      groups.push({
        topic: topicTag,
        items: flatOnly.map((item) => ({
          choice: item.choice,
          choiceIdx: item.choiceIdx,
          subtopic: item.label,
        })),
      });
      return {
        groups,
        standalone: standalone.filter((item) => item.mode !== "flat"),
      };
    }
    return { groups, standalone };
  }, [choices, payload.multi_entity_flow, payload.umbrella_tag]);

  const selectableIndexes = useMemo(
    () =>
      choices
        .map((choice, idx) => ({ choice, idx }))
        .filter(({ choice }) => !isMarketAllChoice(choice))
        .map(({ idx }) => idx),
    [choices],
  );

  if (!choices.length) return null;

  function toggleChoice(choiceIdx: number) {
    const choice = choices[choiceIdx];
    if (!choice) return;

    setSelected((prev) => {
      const next = new Set(prev);
      if (isMarketAllChoice(choice)) {
        const allSelected = selectableIndexes.every((i) => next.has(i));
        if (allSelected) {
          next.clear();
        } else {
          selectableIndexes.forEach((i) => next.add(i));
        }
        return next;
      }
      if (next.has(choiceIdx)) next.delete(choiceIdx);
      else next.add(choiceIdx);
      return next;
    });
  }

  function handleSubmit() {
    const selectedIdx = Array.from(selected).sort((a, b) => a - b);
    if (!selectedIdx.length) return;
    const picked = selectedIdx
      .map((i) => choices[i])
      .filter(Boolean) as MarketClarificationChoice[];
    if (!picked.length) return;
    const tags = Array.from(new Set(picked.flatMap((c) => c.tags || [])));
    const label = picked
      .map((c) => c.display_label || c.label)
      .filter(Boolean)
      .join(", ");
    const entitySearch =
      payload.entity_search ||
      picked.map((c) => c.search).find(Boolean) ||
      "";
    const selections: ChipSelection[] = picked.map((c) => {
      const item: ChipSelection = {
        tags: c.tags || [],
        display_label: c.display_label || c.label || "",
      };
      const search = String(c.search || "").trim();
      if (search) item.search = search;
      return item;
    });
    onSubmit(tags, label, entitySearch, selections);
  }

  const selectedCount = selected.size;
  const allSelected =
    selectableIndexes.length > 0 &&
    selectableIndexes.every((i) => selected.has(i));

  const allChoice = layout.standalone.find((item) => item.mode === "all");
  const flatChoices = layout.standalone.filter((item) => item.mode === "flat");

  function renderChip(
    choice: MarketClarificationChoice,
    choiceIdx: number,
    opts: { subtopic?: string; selected: boolean; variant?: "default" | "all" },
  ) {
    const { label, count } = marketChoiceParts(choice, opts.subtopic);
    const variant = opts.variant || "default";
    return (
      <button
        key={choiceIdx}
        type="button"
        className={`market-chip${opts.selected ? " market-chip--selected" : ""}${
          variant === "all" ? " market-chip--all" : ""
        }`}
        aria-pressed={opts.selected}
        onClick={() => toggleChoice(choiceIdx)}
      >
        <span className="market-chip__check" aria-hidden="true">
          {opts.selected ? "✓" : ""}
        </span>
        <span className="market-chip__label">{label}</span>
        {count != null ? (
          <span className="market-chip__count">{count.toLocaleString()}</span>
        ) : null}
      </button>
    );
  }

  return (
    <div className="market-actions-wrap">
      <p className="market-actions__hint">
        Pick topics, then show markets.
      </p>
      <div
        className={`market-actions${
          layout.groups.length ? " market-actions--grouped" : ""
        }`}
      >
        {layout.groups.map((group) => (
          <div key={group.topic} className="market-action-group">
            <div className="market-action-group__topic">{group.topic}</div>
            <MarketChipRow>
              {group.items.map(({ choice, choiceIdx, subtopic }) =>
                renderChip(choice, choiceIdx, {
                  subtopic,
                  selected: selected.has(choiceIdx),
                }),
              )}
            </MarketChipRow>
          </div>
        ))}

        {flatChoices.length ? (
          <div className="market-action-group">
            <MarketChipRow>
              {flatChoices.map(({ choice, choiceIdx }) =>
                renderChip(choice, choiceIdx, {
                  selected: selected.has(choiceIdx),
                }),
              )}
            </MarketChipRow>
          </div>
        ) : null}

        {allChoice
          ? renderChip(allChoice.choice, allChoice.choiceIdx, {
              selected: allSelected,
              variant: "all",
            })
          : null}
      </div>
      <button
        type="button"
        className="market-action-submit"
        disabled={!selectedCount}
        onClick={handleSubmit}
      >
        Show markets
      </button>
    </div>
  );
}

/* ----- confirmation Yes/No ------------------------------------------------ */

function ConfirmActions({
  onYes,
  onNo,
  yesLabel = "Yes, save it",
  noLabel = "No, don't save",
}: {
  onYes: () => void;
  onNo: () => void;
  yesLabel?: string;
  noLabel?: string;
}) {
  return (
    <div className="memory-actions memory-actions--confirm">
      <button
        type="button"
        className="memory-action memory-action--confirm-primary"
        onClick={onYes}
      >
        {yesLabel}
      </button>
      <button
        type="button"
        className="memory-action memory-action--confirm-secondary"
        onClick={onNo}
      >
        {noLabel}
      </button>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* ChatMessage                                                                */
/* -------------------------------------------------------------------------- */

function ForgetButton({
  onClick,
}: {
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      className="msg__forget"
      aria-label="Forget this"
      title="Forget this"
      onClick={onClick}
    >
      <svg
        viewBox="0 0 24 24"
        width="13"
        height="13"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        <path d="M3 10h10a4 4 0 0 1 4 4v0a4 4 0 0 1-4 4H3" />
        <path d="M7 6l-4 4 4 4" />
      </svg>
    </button>
  );
}

function memoryTextOverflows(el: HTMLElement, expanded: boolean): boolean {
  if (!expanded) return el.scrollWidth > el.clientWidth + 1;
  const lineHeight = parseFloat(getComputedStyle(el).lineHeight);
  if (Number.isFinite(lineHeight) && lineHeight > 0) {
    return el.scrollHeight > lineHeight + 1;
  }
  return el.getClientRects().length > 1;
}

function MemoryReceipt({
  memoryText,
  onUndo,
}: {
  memoryText: string;
  onUndo?: () => void;
}) {
  const textRef = useRef<HTMLSpanElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);

  const measure = useCallback(() => {
    const el = textRef.current;
    if (!el) return;
    setOverflows(memoryTextOverflows(el, expanded));
  }, [expanded]);

  useLayoutEffect(() => {
    measure();
    const el = textRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => measure());
    observer.observe(el);
    return () => observer.disconnect();
  }, [measure, memoryText]);

  return (
    <div className="memory-receipt" role="status">
      <span className="memory-receipt__label">Remembered</span>
      <span
        ref={textRef}
        className={
          expanded
            ? "memory-receipt__text"
            : "memory-receipt__text memory-receipt__text--clamp"
        }
      >
        {memoryText}
      </span>
      {overflows ? (
        <button
          type="button"
          className="memory-receipt__more"
          aria-expanded={expanded}
          onClick={() => setExpanded((open) => !open)}
        >
          {expanded ? "Show less" : "Show more"}
        </button>
      ) : null}
      {onUndo ? (
        <button
          type="button"
          className="memory-receipt__undo"
          onClick={onUndo}
          aria-label={`Undo remembering: ${memoryText}`}
        >
          Undo
        </button>
      ) : null}
    </div>
  );
}

function normalizedConfidence(value: unknown): number | null {
  const raw = Number(value);
  if (!Number.isFinite(raw)) return null;
  const fraction = raw > 1 ? raw / 100 : raw;
  return Math.max(0, Math.min(1, fraction));
}

function ConvictionRing({ confidence }: { confidence: number }) {
  const radius = 24;
  const circumference = 2 * Math.PI * radius;
  const dashOffset = circumference * (1 - confidence);
  return (
    <div className="conviction-ring" aria-label={`${Math.round(confidence * 100)}% confidence`}>
      <div className="conviction-ring__dial">
        <svg viewBox="0 0 64 64" width="58" height="58" aria-hidden="true">
          <circle
            cx="32"
            cy="32"
            r={radius}
            fill="none"
            stroke="var(--surface-2)"
            strokeWidth="5"
          />
          <circle
            cx="32"
            cy="32"
            r={radius}
            fill="none"
            stroke="var(--amber)"
            strokeWidth="5"
            strokeLinecap="round"
            strokeDasharray={circumference}
            strokeDashoffset={dashOffset}
            transform="rotate(-90 32 32)"
          />
        </svg>
        <span className="conviction-ring__pct">{Math.round(confidence * 100)}%</span>
      </div>
      <span className="conviction-ring__label">Conviction</span>
    </div>
  );
}

function ThesisEvidence({
  label,
  kind,
  items,
}: {
  label: string;
  kind: "supports" | "contradicts";
  items: string[];
}) {
  if (!items.length) return null;
  return (
    <div className={`thesis-card__col thesis-card__col--${kind}`}>
      <span className="thesis-card__col-label">{label}</span>
      <ul className="thesis-card__list">
        {items.slice(0, 3).map((item, index) => (
          <li key={`${item}-${index}`}>{item}</li>
        ))}
      </ul>
    </div>
  );
}

function ThesisCard({
  thesis,
  callbacks,
}: {
  thesis: NonNullable<ChatMessageData["thesis_draft"]>;
  callbacks: ChatMessageCallbacks;
}) {
  const confidence = normalizedConfidence(thesis.confidence);
  const evidenceFor = Array.isArray(thesis.evidence_for)
    ? thesis.evidence_for.map((item) => String(item || "").trim()).filter(Boolean)
    : [];
  const evidenceAgainst = Array.isArray(thesis.evidence_against)
    ? thesis.evidence_against.map((item) => String(item || "").trim()).filter(Boolean)
    : [];
  const nextTests = Array.isArray(thesis.next_tests)
    ? thesis.next_tests.map((item) => String(item || "").trim()).filter(Boolean)
    : [];
  const relatedMarkets = Array.isArray(thesis.related_markets)
    ? thesis.related_markets.map((item) => String(item || "").trim()).filter(Boolean)
    : [];
  const meta = [
    thesis.direction && { label: "Direction", value: thesis.direction },
    thesis.time_horizon && { label: "Horizon", value: thesis.time_horizon },
  ].filter(Boolean) as Array<{ label: string; value: string }>;

  return (
    <section className="thesis-card" aria-label="Working thesis">
      <header className="thesis-card__header">
        <div className="thesis-card__lead">
          <span className="thesis-card__eyebrow">Working thesis</span>
          <p className="thesis-card__statement">{thesis.statement}</p>
        </div>
        {confidence != null ? <ConvictionRing confidence={confidence} /> : null}
      </header>

      {meta.length ? (
        <dl className="thesis-card__meta">
          {meta.map((item) => (
            <div key={item.label} className="thesis-card__meta-row">
              <dt>{item.label}</dt>
              <dd>{item.value}</dd>
            </div>
          ))}
        </dl>
      ) : null}

      {thesis.mechanism ? (
        <div className="thesis-card__block">
          <span className="thesis-card__block-label">Transmission</span>
          <p>{thesis.mechanism}</p>
        </div>
      ) : null}

      {evidenceFor.length || evidenceAgainst.length ? (
        <div className="thesis-card__evidence">
          <ThesisEvidence label="Supports" kind="supports" items={evidenceFor} />
          <ThesisEvidence
            label="Countercase"
            kind="contradicts"
            items={evidenceAgainst}
          />
        </div>
      ) : null}

      {thesis.invalidation_condition ? (
        <div className="thesis-card__signal thesis-card__signal--invalid">
          <span>Invalid if</span>
          <p>{thesis.invalidation_condition}</p>
        </div>
      ) : null}

      {nextTests.length ? (
        <div className="thesis-card__signal">
          <span>Next test</span>
          <ul>
            {nextTests.slice(0, 3).map((test, index) => (
              <li key={`${test}-${index}`}>{test}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {relatedMarkets.length ? (
        <div className="thesis-card__markets">
          <span className="thesis-card__block-label">Related markets</span>
          <div>
            {relatedMarkets.slice(0, 4).map((market, index) => (
              <span
                key={`${market}-${index}`}
                className="thesis-card__market"
              >
                {market}
              </span>
            ))}
          </div>
        </div>
      ) : null}

      <ConfirmActions
        onYes={() => callbacks.onFollowupText("Save this thesis.")}
        onNo={() => callbacks.onFollowupText("Keep refining this thesis.")}
        yesLabel="Review & save"
        noLabel="Keep refining"
      />
    </section>
  );
}

function AssistantStructured({
  data,
  callbacks,
  onSelectEvidence,
  onShowMemoryOnGraph,
}: {
  data: ChatMessageData;
  callbacks: ChatMessageCallbacks;
  onSelectEvidence?: (selection: EvidenceDetailSelection) => void;
  onShowMemoryOnGraph?: (nodes: MemorySearchNode[]) => void;
}) {
  const action = String(data.action || "");
  return (
    <>
      {data.pending_market_selection ? (
        <MarketClarification
          payload={data.pending_market_selection}
          onSubmit={callbacks.onMarketChip}
        />
      ) : null}

      {data.markets && data.markets.length ? (
        <MarketCards
          markets={data.markets}
          sortMode={data.sort_mode}
          onMarketOpen={callbacks.onMarketOpen}
        />
      ) : null}

      {data.market_cards && data.market_cards.length ? (
        <MarketCards
          markets={data.market_cards}
          onMarketOpen={callbacks.onMarketOpen}
        />
      ) : null}

      {(action === "wallet_lookup" || data.wallet) && data.wallet && !data.wallet.error ? (
        <WalletLookup
          wallet={data.wallet}
          onMarketOpen={callbacks.onMarketOpen}
          onFollowupText={callbacks.onFollowupText}
        />
      ) : null}

      {action === "thesis_save_confirmation" ? (
        <ConfirmActions
          onYes={() => callbacks.onFollowupText("Yes, save it.")}
          onNo={() => callbacks.onFollowupText("No, don't save it.")}
          yesLabel="Save to memory graph"
          noLabel="Don't save"
        />
      ) : null}

      {data.thesis_draft?.statement ? (
        <ThesisCard thesis={data.thesis_draft} callbacks={callbacks} />
      ) : null}

      {action === "memory_save_confirmation" ||
      action === "memory_edit_confirmation" ? (
        <ConfirmActions
          onYes={() => callbacks.onFollowupText("Yes.")}
          onNo={() => callbacks.onFollowupText("No.")}
          yesLabel="Yes"
          noLabel="No"
        />
      ) : null}

      {data.error && !data.reply ? (
        <p className="chat-error-hint">{String(data.error)}</p>
      ) : null}

      {data.live_sources &&
      Array.isArray(data.live_sources) &&
      data.live_sources.length ? (
        <LiveSourcesPanel
          sources={data.live_sources as LiveSourceGroup[]}
          onSelectItem={(selection) => {
            if (selection.tool === "markets" && callbacks.onMarketOpen) {
              const yes = Number(selection.item.yes_price);
              const hasYes = Number.isFinite(yes);
              callbacks.onMarketOpen({
                question: selection.item.question || selection.title,
                title: selection.title,
                conditionId: selection.item.condition_id,
                outcomes: hasYes ? ["Yes", "No"] : undefined,
                outcomePrices: hasYes ? [yes, Math.max(0, 1 - yes)] : undefined,
              });
              return;
            }
            onSelectEvidence?.(selection);
          }}
          variant={
            (data.live_sources as LiveSourceGroup[]).some((s) => s.slice)
              ? "twitter_cards"
              : "evidence"
          }
        />
      ) : null}

      {hasMemorySearch(data.memory_search) ? (
        <MemorySearchPanel
          search={data.memory_search}
          onShowOnGraph={onShowMemoryOnGraph}
        />
      ) : null}
    </>
  );
}

function ChatMessageImpl({
  message,
  callbacks,
  consideredNodesSelected = false,
  hideConsideredNodes = false,
}: ChatMessageProps) {
  const {
    role,
    text,
    pending,
    error,
    data,
    episodeUuid,
    memoryText,
    streaming,
    trace,
  } = message;
  const evidenceDetail = useBrainstormEvidenceDetail();
  /** Shape: plain paragraph — no bordered section cards. */
  const plainAssistantAnswer = message.sourceMode === "shape";

  if (role === "user") {
    const rowClass =
      `msg msg--user` +
      (pending ? " msg--pending" : "") +
      (error ? " msg--error" : "");
    return (
      <div className={rowClass}>
        <div className="msg__bubble-wrap">
          <div className="msg__content">{text}</div>
          {!memoryText && episodeUuid && callbacks.onForgetMemory ? (
            <ForgetButton
              onClick={() => callbacks.onForgetMemory?.(episodeUuid)}
            />
          ) : null}
        </div>
        {memoryText ? (
          <MemoryReceipt
            memoryText={memoryText}
            onUndo={
              episodeUuid && callbacks.onForgetMemory
                ? () => callbacks.onForgetMemory?.(episodeUuid)
                : undefined
            }
          />
        ) : null}
      </div>
    );
  }

  // system messages currently render like assistant but muted.
  const hasWallet =
    Boolean(data?.wallet) &&
    !data?.wallet?.error &&
    (String(data?.action || "") === "wallet_lookup" || Boolean(data?.wallet));
  const hasLiveSources =
    Array.isArray(data?.live_sources) &&
    data.live_sources.length > 0;
  const rowClass =
    `msg msg--${role === "system" ? "assistant" : "assistant"}` +
    (pending ? " msg--pending" : "") +
    (error ? " msg--error" : "") +
    (hasWallet ? " msg--with-wallet" : "") +
    (data?.markets?.length || data?.market_cards?.length ? " msg--with-markets" : "") +
    (hasLiveSources ? " msg--with-live-sources" : "");

  const consideredNodes = Array.isArray(data?.considered_nodes)
    ? data.considered_nodes.filter((n) => String(n?.name || "").trim())
    : [];

  const showConsidered =
    !hideConsideredNodes && !pending && !error && consideredNodes.length > 0;

  return (
    <div className={rowClass}>
      {showConsidered ? (
        <ConsideredNodesPanel
          nodes={consideredNodes}
          selected={consideredNodesSelected}
          onSelect={(nodes) =>
            callbacks.onConsideredNodesSelect?.(message.id, nodes)
          }
          onClear={() => callbacks.onConsideredNodesClear?.()}
        />
      ) : null}
      {/* A streaming turn shows the live trace until the first token lands,
          then the text takes over as its own progress signal. */}
      {trace && !text ? <BrainstormProgress trace={trace} /> : null}
      {text && !pending && !error && trace?.tools?.length ? (
        <BrainstormTraceSummary tools={trace.tools} />
      ) : null}
      {text ? (
        pending ? (
          <ThinkingIndicator
            showTimer={
              message.sourceMode !== "brainstorm" &&
              message.sourceMode !== "shape"
            }
          />
        ) : plainAssistantAnswer ? (
          <PlainAssistantText text={text} />
        ) : (
          <AssistantMessageContent
            text={text}
            liveSources={
              Array.isArray(data?.live_sources)
                ? (data.live_sources as LiveSourceGroup[])
                : []
            }
            streaming={streaming}
          />
        )
      ) : null}
      {/* Structured extras (markets, thesis card, sources) would thrash on
          every delta, so they wait for the text to finish. */}
      {data && !pending && !error && !streaming ? (
        <AssistantStructured
          data={data}
          callbacks={callbacks}
          onSelectEvidence={evidenceDetail?.openEvidence}
          onShowMemoryOnGraph={
            callbacks.onConsideredNodesSelect
              ? (nodes) => callbacks.onConsideredNodesSelect?.(message.id, nodes)
              : undefined
          }
        />
      ) : null}
    </div>
  );
}

/**
 * Streaming appends a delta to the newest message many times a second. Without
 * this every prior turn in the thread would re-render on each one, re-parsing
 * its markdown and rebuilding its evidence map. Only the message being written
 * (and whichever one owns the follow-up chips) actually changes.
 */
export const ChatMessage = memo(ChatMessageImpl);

export default ChatMessage;

/* Formatting helpers re-exported for callers that want to reuse them. */
export {
  formatOutcomePercent,
  formatOutcomePrice,
  formatVolume,
  formatSignedPct,
};
