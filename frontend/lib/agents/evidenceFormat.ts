import { toolLabel } from "@/lib/agents/toolLabels";
import type { EvidenceItem } from "@/lib/types";

export type StanceKind = "supports" | "contradicts" | "neutral" | "unavailable";

/** Whether a finding is actionable for trade direction vs lookup-only metadata. */
export type TradeRelevanceKind =
  | "aligned"
  | "no_market"
  | "metadata"
  | "unavailable"
  | "neutral";

const MARKET_LOOKUP_TOOLS = new Set([
  "find_markets",
  "get_market_snapshot",
  "get_smart_money_context",
  "scan_smart_activity",
  "get_event_bundle",
  "get_wallet_overview",
]);

export type FormattedClaim =
  | { kind: "text"; text: string }
  | { kind: "list"; items: string[]; note?: string }
  | { kind: "empty"; text: string };

const SOURCE_LABELS: Record<string, string> = {
  wake_event: "Wake event",
  market_alignment: "Market alignment",
  tool: "Tool",
  research_final: "Reasoning",
  trigger: "Trigger",
  newsliquid: "Trigger",
  newsliquid_trigger: "Trigger",
  newsliquid_strategy: "Trigger",
};

export function stanceFromPolarity(polarity?: string | null): {
  label: string;
  kind: StanceKind;
} {
  const p = (polarity || "").toLowerCase();
  if (p.includes("support") || p === "positive" || p === "bullish") {
    return { label: "Supports", kind: "supports" };
  }
  if (
    p.includes("contradict") ||
    p === "negative" ||
    p === "bearish" ||
    p.includes("against")
  ) {
    return { label: "Contradicts", kind: "contradicts" };
  }
  if (
    p.includes("unavail") ||
    p.includes("error") ||
    p.includes("fail") ||
    p === "missing"
  ) {
    return { label: "Unavailable", kind: "unavailable" };
  }
  return { label: "Neutral", kind: "neutral" };
}

function humanizeSource(source?: string | null): string {
  const key = String(source || "")
    .trim()
    .toLowerCase()
    .replace(/[\s-]+/g, "_");
  if (!key) return "Evidence";
  if (SOURCE_LABELS[key]) return SOURCE_LABELS[key];
  return key
    .replace(/[_]+/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

export type EvidenceEventType =
  | "tool_call"
  | "event"
  | "alignment"
  | "reasoning"
  | "other";

function normalizeEvidenceSource(source?: string | null): string {
  return String(source || "")
    .trim()
    .toLowerCase()
    .replace(/[\s-]+/g, "_");
}

/** True for research synthesis bullets (not MCP tool lookups). */
export function isReasoningEvidence(evidence: EvidenceItem): boolean {
  return normalizeEvidenceSource(evidence.source) === "research_final";
}

/** High-level kind for the Traces Type column. */
export function evidenceEventType(evidence: EvidenceItem): {
  key: EvidenceEventType;
  label: string;
} {
  const source = normalizeEvidenceSource(evidence.source);
  const tool = String(evidence.tool_name || "").trim();

  // Wake rows are Events even when they carry a synthetic `_wake` tool_name
  // or a NewsLiquid source — otherwise Trace drops the only evidence on a
  // commit-only book skip.
  if (
    tool === "_wake" ||
    source === "wake_event" ||
    source === "event" ||
    source === "news" ||
    source === "trigger" ||
    source === "newsliquid" ||
    source.startsWith("newsliquid_")
  ) {
    return { key: "event", label: "Event" };
  }
  if (source === "tool" || (tool && !source)) {
    return { key: "tool_call", label: "Tool call" };
  }
  if (source === "market_alignment" || source.includes("align")) {
    return { key: "alignment", label: "Markets" };
  }
  if (isReasoningEvidence(evidence)) {
    return { key: "reasoning", label: "Reasoning" };
  }
  if (source) {
    return { key: "other", label: humanizeSource(source) };
  }
  return { key: "other", label: "Other" };
}

export function evidenceStepLabel(evidence: EvidenceItem): string {
  const tool = String(evidence.tool_name || "").trim();
  const source = normalizeEvidenceSource(evidence.source);
  if (isReasoningEvidence(evidence)) {
    const stance = stanceFromPolarity(evidence.polarity);
    if (stance.kind === "supports") return "Supporting finding";
    if (stance.kind === "contradicts") return "Contradicting finding";
    return "Finding";
  }
  if (source === "tool" && tool) return toolLabel(tool);
  if (source && source !== "tool") return humanizeSource(source);
  if (tool) return toolLabel(tool);
  return humanizeSource(source || evidence.source);
}

function looksLikeJson(text: string): boolean {
  const t = text.trim();
  return t.startsWith("[") || t.startsWith("{");
}

function unescapeJsonString(raw: string): string {
  return raw
    .replace(/\\"/g, '"')
    .replace(/\\n/g, " ")
    .replace(/\\\\/g, "\\")
    .trim();
}

/** Pull title/question strings from truncated JSON previews. */
function extractLabeledStrings(raw: string, keys: string[]): string[] {
  const out: string[] = [];
  for (const key of keys) {
    const re = new RegExp(`"${key}"\\s*:\\s*"((?:\\\\.|[^"\\\\])*)"`, "g");
    let match: RegExpExecArray | null;
    while ((match = re.exec(raw)) != null) {
      const value = unescapeJsonString(match[1]);
      if (value && !out.includes(value)) out.push(value);
    }
  }
  return out;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function formatYesPrice(value: unknown): string | null {
  const scalar = Array.isArray(value) ? value[0] : value;
  if (scalar == null || scalar === "") return null;
  const n = typeof scalar === "number" ? scalar : Number(scalar);
  if (!Number.isFinite(n)) return null;
  const pct = n <= 1 ? Math.round(n * 100) : Math.round(n);
  return `${pct}¢`;
}

function previewLooksLikeEmptyMarkets(preview?: string | null): boolean {
  const text = String(preview || "").trim();
  if (!text || text === "[]") return true;
  if (/"markets"\s*:\s*\[\s*\]/.test(text)) return true;
  return false;
}

/** Count markets embedded in a find_markets result preview (salient JSON or array). */
export function countMarketsInPreview(preview?: string | null): number {
  const text = String(preview || "").trim();
  if (!text || previewLooksLikeEmptyMarkets(text)) return 0;

  const byConditionId = (text.match(/"condition_id"\s*:/g) || []).length;
  if (byConditionId > 0) return byConditionId;

  if (!looksLikeJson(text)) return 0;
  try {
    return countMarketsInParsedValue(JSON.parse(text));
  } catch {
    return 0;
  }
}

function countMarketsInParsedValue(parsed: unknown): number {
  if (Array.isArray(parsed)) {
    return parsed.filter((row) => row && typeof row === "object").length;
  }
  if (!parsed || typeof parsed !== "object") return 0;
  const record = parsed as Record<string, unknown>;
  for (const key of ["markets", "data", "results", "items"]) {
    const nested = record[key];
    if (Array.isArray(nested)) {
      return nested.filter((row) => row && typeof row === "object").length;
    }
  }
  const events = record.events;
  if (Array.isArray(events)) {
    return events.reduce((count, event) => {
      if (!event || typeof event !== "object") return count;
      const markets = (event as Record<string, unknown>).markets;
      return count + (Array.isArray(markets) ? markets.length : 0);
    }, 0);
  }
  if (record.market && typeof record.market === "object") return 1;
  return 0;
}

/** Classify whether evidence affects trade direction or is lookup-only metadata. */
export function tradeRelevanceFromEvidenceClass(
  evidenceClass?: string | null,
  toolName?: string | null,
  resultPreview?: string | null,
): TradeRelevanceKind {
  const cls = String(evidenceClass || "")
    .trim()
    .toLowerCase();
  const tool = String(toolName || "")
    .trim()
    .toLowerCase();

  if (cls === "unavailable") return "unavailable";
  if (cls === "duplicate_or_echo" || cls === "primary_wake") return "metadata";

  const isMarketLookup =
    cls === "instrument_metadata" || MARKET_LOOKUP_TOOLS.has(tool);
  if (isMarketLookup) {
    if (tool === "find_markets") {
      return countMarketsInPreview(resultPreview) > 0 ? "metadata" : "no_market";
    }
    if (previewLooksLikeEmptyMarkets(resultPreview)) {
      return "no_market";
    }
    return "metadata";
  }

  if (cls === "independent_corroboration") return "aligned";
  return "neutral";
}

export function tradeRelevanceLabel(kind: TradeRelevanceKind): string {
  switch (kind) {
    case "aligned":
      return "Trade-relevant";
    case "no_market":
      return "No market";
    case "metadata":
      return "Lookup only";
    case "unavailable":
      return "Unavailable";
    default:
      return "Neutral";
  }
}

export function tradeRelevanceFromEvidence(evidence: EvidenceItem): TradeRelevanceKind {
  const payload =
    evidence.payload && typeof evidence.payload === "object"
      ? evidence.payload
      : null;
  return tradeRelevanceFromEvidenceClass(
    payload?.evidence_class as string | undefined,
    evidence.tool_name,
    evidence.summary,
  );
}

/** Narrative stance vs trade relevance — metadata rows never read as bullish Supports. */
export function displayStanceForEvidence(evidence: EvidenceItem): {
  label: string;
  kind: StanceKind;
  relevance: TradeRelevanceKind;
  relevanceLabel: string;
} {
  const relevance = tradeRelevanceFromEvidence(evidence);
  const narrative = stanceFromPolarity(evidence.polarity);

  if (relevance === "no_market") {
    return {
      label: "No market",
      kind: "neutral",
      relevance,
      relevanceLabel: tradeRelevanceLabel(relevance),
    };
  }
  if (relevance === "metadata") {
    return {
      label: "Lookup only",
      kind: "neutral",
      relevance,
      relevanceLabel: tradeRelevanceLabel(relevance),
    };
  }
  if (relevance === "unavailable") {
    return {
      label: "Unavailable",
      kind: "unavailable",
      relevance,
      relevanceLabel: tradeRelevanceLabel(relevance),
    };
  }

  return {
    label: narrative.label,
    kind: narrative.kind,
    relevance,
    relevanceLabel: tradeRelevanceLabel(relevance),
  };
}

/** Count only trade-relevant supporting/contradicting evidence (excludes lookups). */
export function evidencePolarityCounts(
  evidence: EvidenceItem[] | undefined,
): { supporting: number; contradicting: number } {
  let supporting = 0;
  let contradicting = 0;
  for (const item of evidence || []) {
    if (tradeRelevanceFromEvidence(item) !== "aligned") continue;
    const p = String(item.polarity || "").toLowerCase();
    if (p.includes("support") || p === "positive" || p === "bullish") {
      supporting += 1;
    } else if (
      p.includes("contradict") ||
      p === "negative" ||
      p === "bearish" ||
      p.includes("against")
    ) {
      contradicting += 1;
    }
  }
  return { supporting, contradicting };
}

/** Turn one market/news/tool row into plain trader-facing prose. */
function formatRowAsProse(row: unknown): string | null {
  if (typeof row === "string") {
    const text = row.trim();
    if (!text) return null;
    if (looksLikeJson(text)) {
      const titles = extractLabeledStrings(text, [
        "question",
        "title",
        "name",
        "summary",
      ]);
      return titles[0] || null;
    }
    return text;
  }
  if (!isPlainObject(row)) return null;

  const nestedMarket = row.market;
  if (isPlainObject(nestedMarket)) {
    const nested = formatRowAsProse(nestedMarket);
    if (nested) return nested;
  }

  const marketTitle =
    typeof row.market === "string" ? String(row.market).trim() : "";
  const title = String(
    row.question ?? row.title ?? row.name ?? marketTitle ?? row.slug ?? "",
  ).trim();
  const source = String(
    row.source ?? row.publisher ?? row.engine ?? row.platform ?? "",
  ).trim();
  const summary = String(row.summary ?? row.description ?? row.claim ?? "").trim();
  const grade = String(row.grade ?? "").trim();
  const signal = String(row.signal ?? row.side ?? "").trim();
  const score =
    row.score != null && Number.isFinite(Number(row.score))
      ? String(row.score)
      : "";
  const yesPrice = formatYesPrice(
    row.yes_price ?? row.yesPrice ?? row.outcomePrices ?? row.lastTradePrice,
  );
  const volume =
    row.volume != null && Number.isFinite(Number(row.volume))
      ? String(row.volume)
      : "";
  const url = String(row.url ?? row.market_url ?? "").trim();

  if (!title && !summary && !source) {
    for (const nestedKey of ["data", "result", "item", "article", "market"]) {
      if (nestedKey in row) {
        const nested = formatRowAsProse(row[nestedKey]);
        if (nested) return nested;
      }
    }
    return null;
  }

  const lines: string[] = [];
  if (title) lines.push(title);

  const meta: string[] = [];
  if (source) meta.push(source);
  if (grade) meta.push(`Grade ${grade}`);
  if (signal) meta.push(signal);
  if (score) meta.push(`score ${score}`);
  if (yesPrice) meta.push(`Yes ${yesPrice}`);
  if (volume) meta.push(`vol ${volume}`);
  if (meta.length) lines.push(meta.join(" · "));
  if (summary && summary !== title) lines.push(summary);
  if (url && !summary) lines.push(url);

  return lines.join("\n") || null;
}

function formatParsedValue(parsed: unknown): FormattedClaim | null {
  if (parsed == null) return { kind: "empty", text: "No results." };

  if (typeof parsed === "string") {
    const text = parsed.trim();
    if (!text) return { kind: "empty", text: "No results." };
    if (looksLikeJson(text)) return formatEvidenceClaim(text);
    return { kind: "text", text };
  }

  if (typeof parsed === "number" || typeof parsed === "boolean") {
    return { kind: "text", text: String(parsed) };
  }

  if (Array.isArray(parsed)) {
    if (!parsed.length) return { kind: "empty", text: "No results." };
    const items = parsed
      .map((row) => formatRowAsProse(row))
      .filter((v): v is string => Boolean(v));
    if (items.length) {
      return {
        kind: "list",
        items,
        note:
          items.length < parsed.length
            ? `${parsed.length} result${parsed.length === 1 ? "" : "s"}`
            : undefined,
      };
    }
    return {
      kind: "text",
      text: `${parsed.length} result${parsed.length === 1 ? "" : "s"}`,
    };
  }

  if (isPlainObject(parsed)) {
    for (const key of [
      "results",
      "data",
      "items",
      "markets",
      "articles",
      "news",
      "market",
      "events",
    ]) {
      if (key in parsed) {
        const nested = formatParsedValue(parsed[key]);
        if (nested && nested.kind !== "empty") return nested;
      }
    }
    const prose = formatRowAsProse(parsed);
    if (prose) return { kind: "text", text: prose };
    const message = String(
      parsed.message ?? parsed.error ?? parsed.detail ?? parsed.reason ?? "",
    ).trim();
    if (message) return { kind: "text", text: message };
    return { kind: "empty", text: "No readable details." };
  }

  return null;
}

/**
 * Format evidence / tool result text for traders.
 * Never returns raw JSON — always plain language or an empty-state message.
 */
export function formatEvidenceClaim(summary?: string | null): FormattedClaim {
  const text = String(summary || "").trim();
  if (!text) return { kind: "empty", text: "No details recorded." };
  if (text === "[]" || text === "{}") {
    return { kind: "empty", text: "No results." };
  }

  if (looksLikeJson(text)) {
    try {
      const parsed: unknown = JSON.parse(text);
      const formatted = formatParsedValue(parsed);
      if (formatted) return formatted;
    } catch {
      // Truncated JSON — pull readable fields by regex.
    }

    const titles = extractLabeledStrings(text, [
      "question",
      "title",
      "name",
      "market",
      "summary",
    ]);
    if (titles.length) {
      return {
        kind: "list",
        items: titles,
        note: "Partial result",
      };
    }
    return { kind: "empty", text: "Couldn't read this result." };
  }

  return { kind: "text", text };
}

export function claimPreview(claim: FormattedClaim, max = 72): string {
  if (claim.kind === "empty") return claim.text;
  if (claim.kind === "list") {
    const head = (claim.items[0] || "Results").split("\n")[0] || "Results";
    const extra =
      claim.items.length > 1 ? ` (+${claim.items.length - 1} more)` : "";
    const text = `${head}${extra}`;
    return text.length > max ? `${text.slice(0, max - 1)}…` : text;
  }
  const oneLine = claim.text.replace(/\s+/g, " ").trim();
  return oneLine.length > max ? `${oneLine.slice(0, max - 1)}…` : oneLine;
}

const URL_IN_TEXT_RE = /https?:\/\/[^\s<>"'`)\]]+/gi;

/** Strip trailing punctuation commonly glued onto pasted URLs. */
function cleanExtractedUrl(raw: string): string {
  return raw.replace(/[.,;:!?)]+$/g, "").trim();
}

export function extractUrlsFromText(text?: string | null): string[] {
  const matches = String(text || "").match(URL_IN_TEXT_RE) || [];
  const out: string[] = [];
  const seen = new Set<string>();
  for (const match of matches) {
    const url = cleanExtractedUrl(match);
    if (!url || seen.has(url)) continue;
    seen.add(url);
    out.push(url);
  }
  return out;
}

export function stripUrlsFromText(text?: string | null): string {
  return String(text || "")
    .replace(URL_IN_TEXT_RE, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function hostnameOf(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./i, "");
  } catch {
    return url.replace(/^https?:\/\//i, "").split("/")[0] || url;
  }
}

export type EvidenceSourceLink = {
  url: string;
  label: string;
};

/**
 * Collect source URLs for a wake/event evidence row from summary text,
 * payload fields, and optional run event_details.raw.link.
 */
export function evidenceSourceLinks(
  evidence: EvidenceItem,
  eventDetails?: {
    raw?: Record<string, unknown> | null;
    source_url?: string | null;
    link?: string | null;
  } | null,
): EvidenceSourceLink[] {
  const urls: string[] = [];
  const push = (value: unknown) => {
    const text = String(value || "").trim();
    if (!text) return;
    if (/^https?:\/\//i.test(text)) {
      const cleaned = cleanExtractedUrl(text);
      if (cleaned) urls.push(cleaned);
      return;
    }
    urls.push(...extractUrlsFromText(text));
  };

  push(evidence.summary);
  push(evidence.market_ref);
  push(evidence.entity_ref);
  const payload = evidence.payload;
  if (payload && typeof payload === "object") {
    push(payload.url);
    push(payload.link);
    push(payload.source_url);
    push(payload.href);
  }
  if (eventDetails) {
    push(eventDetails.source_url);
    push(eventDetails.link);
    const raw = eventDetails.raw;
    if (raw && typeof raw === "object") {
      push(raw.link);
      push(raw.url);
      push(raw.source_url);
    }
  }

  const out: EvidenceSourceLink[] = [];
  const seen = new Set<string>();
  for (const url of urls) {
    if (seen.has(url)) continue;
    seen.add(url);
    out.push({ url, label: hostnameOf(url) });
  }
  return out;
}

function asHttpUrl(value: unknown): string | null {
  const text = String(value || "").trim();
  if (text.startsWith("http://") || text.startsWith("https://")) return text;
  return null;
}

/**
 * Resolve a wake/trigger source URL from event_details and/or evidence payload.
 * Works for new `source_url` fields and older runs that only stored `raw.link`.
 * Also scans free-text (wake summary) for an embedded http(s) URL.
 */
export function extractSourceUrl(
  details?: {
    source_url?: string | null;
    link?: string | null;
    raw?: Record<string, unknown> | null;
  } | null,
  evidencePayload?: Record<string, unknown> | null,
  summaryText?: string | null,
): string | null {
  const raw = details?.raw && typeof details.raw === "object" ? details.raw : null;
  const nested =
    raw && typeof raw.article === "object" && raw.article
      ? (raw.article as Record<string, unknown>)
      : null;
  const candidates = [
    details?.source_url,
    details?.link,
    evidencePayload?.source_url,
    evidencePayload?.url,
    evidencePayload?.link,
    raw?.link,
    raw?.url,
    raw?.source_url,
    raw?.sourceUrl,
    raw?.article_url,
    raw?.permalink,
    nested?.link,
    nested?.url,
  ];
  for (const value of candidates) {
    const url = asHttpUrl(value);
    if (url) return url;
  }
  const fromText = extractUrlsFromText(summaryText);
  return fromText[0] || null;
}

export function sourceHostLabel(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}
