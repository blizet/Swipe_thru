/**
 * Links to one Polymarket market.
 *
 * Polymarket has no query parameter that opens a market: `/?marketSlug=<slug>`
 * renders the homepage. The forms that land on the market itself are
 * `/event/<event-slug>/<market-slug>` and `/market/<market-slug>`, which
 * redirects to the first. Positions usually carry only the market slug, so the
 * `/market/` form is the one most links take.
 */

const ORIGIN = "https://polymarket.com";

export type PolymarketIdentity = {
  url?: string | null;
  slug?: string | null;
  eventSlug?: string | null;
  conditionId?: string | null;
};

function clean(value: string | null | undefined): string {
  return String(value ?? "").trim();
}

/**
 * Repair a stored polymarket.com link built in the old `?marketSlug=` form.
 * Any other URL is returned unchanged.
 */
export function repairPolymarketUrl(url: string): string {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return url;
  }
  if (!parsed.hostname.toLowerCase().endsWith("polymarket.com")) return url;
  const slug = clean(parsed.searchParams.get("marketSlug"));
  if (!slug) return url;
  return `${ORIGIN}/market/${encodeURIComponent(slug)}`;
}

/** The best link to one market, or "" when nothing identifies it. */
export function polymarketMarketUrl(market: PolymarketIdentity): string {
  const direct = clean(market.url);
  if (/^https?:\/\//i.test(direct)) return repairPolymarketUrl(direct);

  const eventSlug = clean(market.eventSlug);
  const slug = clean(market.slug);
  if (eventSlug && slug && eventSlug !== slug) {
    return `${ORIGIN}/event/${encodeURIComponent(eventSlug)}/${encodeURIComponent(slug)}`;
  }
  if (slug) return `${ORIGIN}/market/${encodeURIComponent(slug)}`;
  if (eventSlug) {
    const base = `${ORIGIN}/event/${encodeURIComponent(eventSlug)}`;
    const cid = clean(market.conditionId);
    return cid ? `${base}?tid=${encodeURIComponent(cid)}` : base;
  }
  return "";
}
