import {
  claimPreview,
  formatEvidenceClaim,
  type FormattedClaim,
} from "@/lib/agents/evidenceFormat";

const INPUT_LABELS: Record<string, string> = {
  query: "Query",
  q: "Query",
  limit: "Limit",
  sort: "Sort",
  tags: "Tags",
  condition_id: "Market ID",
  market_id: "Market ID",
  slug: "Market slug",
  title: "Title",
  tweet_id: "Tweet ID",
  wallet: "Wallet",
  address: "Address",
  url: "URL",
  urls: "URLs",
};

const INPUT_PRIORITY = [
  "query",
  "q",
  "limit",
  "sort",
  "tags",
  "condition_id",
  "market_id",
  "slug",
  "title",
  "tweet_id",
  "wallet",
  "address",
  "url",
  "urls",
];

function humanizeKey(key: string): string {
  return key
    .replace(/[_-]+/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

function formatParamValue(value: unknown): string {
  if (value == null) return "(empty)";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "number") return String(value);
  if (typeof value === "string") {
    const text = value.trim();
    if (!text) return "(empty)";
    if (text === "[object Object]") return "(empty)";
    return text;
  }
  if (Array.isArray(value)) {
    if (!value.length) return "(empty list)";
    return value
      .map((item) => formatParamValue(item))
      .filter((item) => item !== "(empty)")
      .join(", ");
  }
  if (typeof value === "object") {
    try {
      return JSON.stringify(value, null, 2);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

/** Every tool argument as a labeled row (known keys first, then the rest). */
export function traderToolInputs(
  args: Record<string, unknown> | null | undefined,
): Array<{ label: string; value: string; key: string }> {
  if (!args || typeof args !== "object") return [];

  const out: Array<{ label: string; value: string; key: string }> = [];
  const seen = new Set<string>();

  const push = (key: string) => {
    if (!(key in args)) return;
    seen.add(key);
    out.push({
      key,
      label: INPUT_LABELS[key] || humanizeKey(key),
      value: formatParamValue(args[key]),
    });
  };

  for (const key of INPUT_PRIORITY) push(key);

  const rest = Object.keys(args).filter((key) => !seen.has(key)).sort();
  for (const key of rest) push(key);

  return out;
}

/** Trader-facing formatted tool output (markets list, news headlines, etc.). */
export function traderToolResult(preview?: string | null): FormattedClaim {
  return formatEvidenceClaim(preview);
}

/** One-line trader preview for trace table rows. */
export function toolResultPreview(preview?: string | null, max = 120): string {
  return claimPreview(traderToolResult(preview), max);
}
