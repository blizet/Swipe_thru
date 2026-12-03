"use client";

import { useId, useState, type ReactNode } from "react";
import { ChevronDown } from "lucide-react";
import type { EvidenceDetailSelection } from "@/components/chat/BrainstormEvidenceDetailContext";

export type LiveSourceItem = {
  evidence_id?: string;
  retrieved_at?: string;
  kind?: string;
  title?: string;
  summary?: string;
  text?: string;
  source?: string;
  engine?: string;
  score?: number | string | null;
  grade?: string | null;
  signal?: string | null;
  url?: string;
  link?: string;
  action?: string;
  asset?: string;
  size?: string | number | null;
  price?: string | number | null;
  pnl?: string | number | null;
  side?: string;
  wallet?: string;
  name?: string;
  ticker?: string;
  company?: string;
  token_symbol?: string;
  symbol?: string;
  report_name?: string;
  form_type?: string;
  chain?: string;
  balance?: string | number | null;
  amount?: string | number | null;
  user?: string;
  likes?: number | string | null;
  followers?: number | string | null;
  slice?: string;
  id?: string;
  created_at?: string;
  detail_text?: string;
  total_defi_tvl_usd?: string | number | null;
  tvl_usd?: string | number | null;
  tvl_change_7d_pct?: number | null;
  error?: string;
  question?: string;
  yes_price?: number | null;
  condition_id?: string;
  window?: string;
  net_buyers?: number | null;
  smart_wallet_count?: number | null;
  net_buyers_pct?: number | null;
  net_sellers?: number | null;
};

export type LiveSourceGroup = {
  tool?: string;
  label?: string;
  slice?: string;
  success?: boolean;
  items?: LiveSourceItem[];
  error?: string | null;
  retrieved_at?: string;
};

const LIVE_SOURCE_LABELS: Record<string, string> = {
  opennews: "News",
  opentwitter: "X / Twitter",
  web: "Web",
  markets: "Markets",
  smart_money: "Smart money",
  companies: "Companies",
  holdings: "Holdings",
  wallets: "Wallets",
};

function formatYes(price: unknown): string {
  const n = Number(price);
  if (!Number.isFinite(n)) return "";
  return `${Number((n * 100).toFixed(2))}% yes`;
}

function shortWallet(wallet: string): string {
  if (wallet.length > 14) return `${wallet.slice(0, 8)}…${wallet.slice(-4)}`;
  return wallet;
}

function decodeHtmlEntities(value: string): string {
  if (!value || !/&(?:#\d+|#[xX][0-9a-fA-F]+|[a-zA-Z]+);/.test(value)) {
    return value;
  }
  if (typeof document === "undefined") {
    return value
      .replace(/&lt;/g, "<")
      .replace(/&gt;/g, ">")
      .replace(/&amp;/g, "&")
      .replace(/&quot;/g, '"')
      .replace(/&#39;/g, "'");
  }
  const el = document.createElement("textarea");
  el.innerHTML = value;
  return el.value;
}

function formatCount(value: number | string | null | undefined): string {
  if (value == null || value === "") return "";
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n)) return String(value);
  return n.toLocaleString();
}

function clipText(value: unknown, max = 110): string {
  const text = String(value || "")
    .replace(/\s+/g, " ")
    .trim();
  if (!text) return "";
  if (text.length <= max) return text;
  const cut = text.slice(0, max - 1);
  const at = Math.max(cut.lastIndexOf(" "), cut.lastIndexOf("."));
  const base = at > max * 0.55 ? cut.slice(0, at) : cut;
  return `${base.trimEnd()}…`;
}

function headlineFor(item: LiveSourceItem): string {
  const title = String(item.title || "").trim();
  const summary = String(item.summary || "").trim();
  // Prefer a short sentence when OpenNews stuffed the full post into title.
  if (title.length > 140 && summary && summary.length < title.length) {
    return clipText(summary.split(/[.!?]/)[0] || summary, 110);
  }
  if (title) return clipText(title, 110);
  if (summary) return clipText(summary.split(/[.!?]/)[0] || summary, 110);
  return "Untitled";
}

function safeUrl(raw: unknown): string | null {
  const url = String(raw || "").trim();
  if (!url) return null;
  if (/^https?:\/\//i.test(url)) return url;
  if (url.startsWith("www.")) return `https://${url}`;
  return null;
}

export function liveSourceHref(item: LiveSourceItem): string | null {
  const candidates = [item.url, item.link];
  for (const raw of candidates) {
    const direct = safeUrl(raw);
    if (!direct) continue;
    // Never treat invented Google search fallbacks as article links.
    if (/^https?:\/\/(?:www\.)?google\.[^/]+\/search\?/i.test(direct)) {
      continue;
    }
    return direct;
  }
  const blob = `${item.title || ""} ${item.summary || ""} ${item.text || ""}`;
  const matches = blob.match(/https?:\/\/[^\s)\]>"']+/gi) || [];
  let best: string | null = null;
  let bestScore = -1;
  for (const raw of matches) {
    const cleaned = safeUrl(raw.replace(/[.,;:!?)\]}>]+$/g, ""));
    if (!cleaned) continue;
    if (/^https?:\/\/(?:www\.)?google\.[^/]+\/search\?/i.test(cleaned)) continue;
    const host = cleaned.toLowerCase();
    const score =
      /(?:twitter\.com|x\.com|t\.co)\b/i.test(host) ? 1 : 3;
    if (score > bestScore) {
      best = cleaned;
      bestScore = score;
    }
  }
  return best;
}

function Dateline({ parts }: { parts: string[] }) {
  const clean = parts.map((p) => p.trim()).filter(Boolean);
  if (!clean.length) return null;
  return <div className="live-sources__dateline">{clean.join(" · ")}</div>;
}

function CardShell({
  href,
  onSelect,
  className,
  children,
}: {
  href?: string | null;
  onSelect?: () => void;
  className?: string;
  children: ReactNode;
}) {
  const classes = `live-sources__row${className ? ` ${className}` : ""}${
    href || onSelect ? " live-sources__row--link" : ""
  }`;

  // A real article URL wins over the in-app reader. Native <a> navigation
  // also survives mobile popup blockers that swallow window.open.
  if (href) {
    return (
      <a
        className={classes}
        href={href}
        target="_blank"
        rel="noopener noreferrer"
      >
        <span className="live-sources__row-main">{children}</span>
        <span className="live-sources__open-icon" aria-hidden="true">
          ↗
        </span>
      </a>
    );
  }

  if (onSelect) {
    return (
      <button type="button" className={classes} onClick={onSelect}>
        <span className="live-sources__row-main">{children}</span>
        <span className="live-sources__open-icon" aria-hidden="true">
          ›
        </span>
      </button>
    );
  }
  return <div className={classes}>{children}</div>;
}

function OpenNewsItem({
  item,
  sourceLabel,
  onSelectItem,
}: {
  item: LiveSourceItem;
  sourceLabel: string;
  onSelectItem?: (selection: EvidenceDetailSelection) => void;
}) {
  const href = liveSourceHref(item);
  const select = (title: string) =>
    onSelectItem
      ? () =>
          onSelectItem({
            tool: "opennews",
            label: sourceLabel,
            item,
            title,
            href,
          })
      : undefined;

  if (item.kind === "whale_trade" || item.action) {
    const side =
      String(item.side || "").toLowerCase() === "sell" ? "sell" : "buy";
    const action = item.action || "Trade";
    const asset = item.asset || "";
    const detailBits: string[] = [];
    if (item.size != null && item.size !== "") detailBits.push(String(item.size));
    if (item.price != null && item.price !== "") {
      detailBits.push(`@ ${item.price}`);
    }
    if (item.pnl != null && item.pnl !== "") {
      detailBits.push(`PNL ${item.pnl}`);
    }
    const title = `${action}${asset ? ` ${asset}` : ""}${
      detailBits.length ? ` — ${detailBits.join(" · ")}` : ""
    }`;
    return (
      <CardShell
        href={href}
        onSelect={select(title)}
        className={`live-sources__row--whale live-sources__row--${side}`}
      >
        <div className="live-sources__headline">
          <span className="live-sources__whale-action">{action}</span>
          {asset ? ` ${asset}` : ""}
          {detailBits.length ? ` — ${detailBits.join(" · ")}` : ""}
        </div>
        <Dateline
          parts={[
            String(item.source || ""),
            String(item.engine || ""),
            item.wallet ? shortWallet(String(item.wallet)) : "",
          ]}
        />
      </CardShell>
    );
  }

  if (item.title || item.summary || item.source) {
    const signal = String(item.signal || "").trim();
    const score =
      item.score != null && item.score !== ""
        ? `Impact ${item.score}${item.grade ? ` ${item.grade}` : ""}`
        : "";
    return (
      <CardShell href={href} onSelect={select(headlineFor(item))}>
        <div className="live-sources__headline">{headlineFor(item)}</div>
        <Dateline
          parts={[
            String(item.source || ""),
            String(item.engine || ""),
            score,
            signal,
          ]}
        />
      </CardShell>
    );
  }

  const label =
    item.name ||
    item.ticker ||
    item.company ||
    item.token_symbol ||
    item.symbol ||
    item.report_name;
  if (label) {
    return (
      <CardShell href={href} onSelect={select(String(label))}>
        <div className="live-sources__headline">{String(label)}</div>
        <Dateline
          parts={[
            item.ticker && String(item.ticker) !== String(label)
              ? String(item.ticker)
              : "",
            String(item.form_type || ""),
            String(item.chain || ""),
            item.balance != null || item.amount != null
              ? String(item.balance ?? item.amount)
              : "",
          ]}
        />
      </CardShell>
    );
  }

  return null;
}

function LiveSourceItemRow({
  tool,
  sourceLabel,
  item,
  onSelectItem,
}: {
  tool: string;
  sourceLabel: string;
  item: LiveSourceItem;
  onSelectItem?: (selection: EvidenceDetailSelection) => void;
}): ReactNode {
  const select = (title: string, href: string | null) =>
    onSelectItem
      ? () =>
          onSelectItem({
            tool,
            label: sourceLabel,
            item,
            title,
            href,
          })
      : undefined;
  if (tool === "opennews") {
    return (
      <OpenNewsItem
        item={item}
        sourceLabel={sourceLabel}
        onSelectItem={onSelectItem}
      />
    );
  }

  if (tool === "opentwitter") {
    const user = item.user
      ? `@${String(item.user).replace(/^@/, "")}`
      : "@unknown";
    const href = liveSourceHref(item);
    const headline =
      decodeHtmlEntities(clipText(item.text || "", 140)) ||
      decodeHtmlEntities(clipText(item.summary || "", 140)) ||
      decodeHtmlEntities(String(item.name || "").trim()) ||
      "Post";
    return (
      <CardShell href={href} onSelect={select(headline, href)}>
        <div className="live-sources__headline">{headline}</div>
        <Dateline
          parts={[
            user,
            item.likes != null && Number(item.likes) > 0
              ? `${formatCount(item.likes)} likes`
              : "",
            item.followers != null ? `${formatCount(item.followers)} followers` : "",
          ]}
        />
      </CardShell>
    );
  }

  if (tool === "web") {
    const href = liveSourceHref(item);
    const headline =
      decodeHtmlEntities(clipText(item.title || "", 140)) ||
      decodeHtmlEntities(clipText(item.summary || "", 140)) ||
      "Web result";
    return (
      <CardShell href={href} onSelect={select(headline, href)}>
        <div className="live-sources__headline">{headline}</div>
        <Dateline
          parts={[
            item.source ? String(item.source) : "",
            item.score != null ? `score ${item.score}` : "",
          ]}
        />
      </CardShell>
    );
  }

  if (tool === "markets") {
    const odds = formatYes(item.yes_price);
    return (
      <CardShell
        onSelect={select(clipText(item.question || "Market", 110), null)}
      >
        <div className="live-sources__headline">
          {clipText(item.question || "Market", 110)}
        </div>
        <Dateline
          parts={[
            odds,
            item.condition_id
              ? `${String(item.condition_id).slice(0, 10)}…`
              : "",
          ]}
        />
      </CardShell>
    );
  }

  if (tool === "smart_money") {
    // A scanned market carries its own title; a positioning read only has a window.
    const title = item.title
      ? clipText(String(item.title), 110)
      : item.window
        ? String(item.window)
        : "Smart money";
    return (
      <CardShell onSelect={select(title, null)}>
        <div className="live-sources__headline">
          {title}
        </div>
        <Dateline
          parts={[
            item.smart_wallet_count != null
              ? `${formatCount(item.smart_wallet_count)} smart wallets`
              : "",
            item.net_buyers_pct != null
              ? `${Math.round(Number(item.net_buyers_pct) * 100)}% net buyers`
              : "",
            item.net_buyers != null ? `${item.net_buyers} buyers` : "",
            item.net_sellers != null ? `${item.net_sellers} sellers` : "",
          ]}
        />
      </CardShell>
    );
  }

  // Companies, holdings, wallets, and any other registry tool: the backend
  // trims each row to a title and a short field summary.
  const genericTitle = clipText(String(item.title || item.name || ""), 110);
  const href = liveSourceHref(item);
  return (
    <CardShell
      href={href}
      onSelect={select(genericTitle || "Source detail", href)}
    >
      <div className="live-sources__headline">
        {genericTitle || clipText(item.summary || JSON.stringify(item), 110)}
      </div>
      {genericTitle && item.summary ? (
        <Dateline parts={[clipText(String(item.summary), 120)]} />
      ) : null}
    </CardShell>
  );
}

type Props = {
  sources: LiveSourceGroup[];
  /** Polymarket-style cards for Markets Twitter desk (no Evidence chrome). */
  variant?: "evidence" | "twitter_cards";
  onSelectItem?: (selection: EvidenceDetailSelection) => void;
};

function TwitterCard({
  item,
  sourceLabel,
  onSelectItem,
}: {
  item: LiveSourceItem;
  sourceLabel: string;
  onSelectItem?: (selection: EvidenceDetailSelection) => void;
}) {
  const user = item.user
    ? `@${String(item.user).replace(/^@/, "")}`
    : "";
  const href = liveSourceHref(item);
  const title =
    decodeHtmlEntities(clipText(item.text || "", 180)) ||
    decodeHtmlEntities(clipText(item.summary || "", 180)) ||
    decodeHtmlEntities(String(item.name || "").trim()) ||
    "Post";
  const likes =
    item.likes != null && Number(item.likes) > 0
      ? `${formatCount(item.likes)} likes`
      : "";
  const followers =
    item.followers != null ? `${formatCount(item.followers)} followers` : "";
  const when = item.created_at ? String(item.created_at).slice(0, 16) : "";
  const meta = [user, likes || followers, when].filter(Boolean).join(" · ");

  const body = (
    <>
      <div className="market-card__title">{title}</div>
      {meta ? (
        <div className="market-card__footer">
          <div className="market-card__meta">
            <span className="market-card__metric">{meta}</span>
          </div>
        </div>
      ) : null}
    </>
  );

  if (href) {
    return (
      <a
        className="market-card market-card--link"
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        role="listitem"
      >
        {body}
      </a>
    );
  }

  if (onSelectItem) {
    return (
      <button
        type="button"
        className="market-card market-card--link"
        role="listitem"
        onClick={() =>
          onSelectItem({
            tool: "opentwitter",
            label: sourceLabel,
            item,
            title,
            href,
          })
        }
      >
        {body}
      </button>
    );
  }
  return (
    <article className="market-card" role="listitem">
      {body}
    </article>
  );
}

export function TwitterResultCards({
  sources,
  onSelectItem,
}: {
  sources: LiveSourceGroup[];
  onSelectItem?: (selection: EvidenceDetailSelection) => void;
}) {
  if (!sources?.length) return null;
  return (
    <div className="market-cards-wrap twitter-cards-wrap">
      {sources.map((source, idx) => {
        const items = Array.isArray(source.items) ? source.items : [];
        if (!items.length) return null;
        const label =
          source.label ||
          (source.slice
            ? source.slice.replace(/_/g, " ")
            : LIVE_SOURCE_LABELS[source.tool || ""] || "X / Twitter");
        return (
          <section
            key={`${source.slice || source.tool || "tw"}:${idx}`}
            className="twitter-cards__section"
          >
            <div className="twitter-cards__label">{label}</div>
            <div className="market-cards" role="list">
              {items.slice(0, 12).map((item, i) => (
                <TwitterCard
                  key={`${source.slice || "tw"}:${i}:${item.id || item.user || i}`}
                  item={item || {}}
                  sourceLabel={label}
                  onSelectItem={onSelectItem}
                />
              ))}
            </div>
          </section>
        );
      })}
    </div>
  );
}

/** Families the Evidence panel leaves out; replies may still cite them. */
const HIDDEN_EVIDENCE_TOOLS = new Set(["smart_money"]);

export function LiveSourcesPanel({
  sources: allSources,
  variant = "evidence",
  onSelectItem,
}: Props) {
  const listId = useId();
  const [expanded, setExpanded] = useState(false);

  if (!allSources?.length) return null;

  if (variant === "twitter_cards") {
    return (
      <TwitterResultCards sources={allSources} onSelectItem={onSelectItem} />
    );
  }

  const sources = allSources.filter(
    (source) => !HIDDEN_EVIDENCE_TOOLS.has(source.tool || ""),
  );
  if (!sources.length) return null;

  return (
    <div className="live-sources-wrap">
      <button
        type="button"
        className="live-sources__header"
        aria-expanded={expanded}
        aria-controls={listId}
        onClick={() => setExpanded((open) => !open)}
        aria-label={expanded ? "Hide evidence sources" : "Show evidence sources"}
        title={expanded ? "Hide sources" : "Show sources"}
      >
        <span className="live-sources__title">Evidence</span>
        <ChevronDown className="live-sources__chevron" aria-hidden="true" />
      </button>
      {expanded ? (
        <div id={listId}>
          {sources.map((source, idx) => {
        const tool = source.tool || "source";
        const items = Array.isArray(source.items) ? source.items : [];
        const isWhale =
          tool === "opennews" &&
          items.some((it) => it && (it.kind === "whale_trade" || it.action));
        const label = isWhale
          ? "On-chain"
          : source.label || LIVE_SOURCE_LABELS[tool] || tool;
        return (
          <section
            key={`${tool}:${idx}`}
            className="live-sources__section"
            data-tool={tool}
          >
            <div className="live-sources__label">{label}</div>
            {!source.success ? (
              <div className="live-sources__unavailable">
                Unavailable: {source.error || "failed"}
              </div>
            ) : !items.length ? (
              <div className="live-sources__unavailable">No results returned.</div>
            ) : (
              <div className="live-sources__list">
                {items.slice(0, 6).map((item, i) => (
                  <LiveSourceItemRow
                    key={`${tool}:${i}:${item.title || item.action || i}`}
                    tool={tool}
                    sourceLabel={label}
                    item={item || {}}
                    onSelectItem={onSelectItem}
                  />
                ))}
              </div>
            )}
          </section>
        );
          })}
        </div>
      ) : null}
    </div>
  );
}

export default LiveSourcesPanel;
