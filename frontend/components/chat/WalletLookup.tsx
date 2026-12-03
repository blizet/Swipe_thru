"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { apiJson } from "@/lib/api";
import { formatUsd } from "@/lib/format";
import type { MarketCard } from "@/components/chat/ChatMessage";

/* -------------------------------------------------------------------------- */
/* Types                                                                       */
/* -------------------------------------------------------------------------- */

export type WalletIdentity = {
  address?: string;
  display_name?: string;
  pseudonym?: string;
};

export type WalletPosition = {
  title?: string;
  condition_id?: string;
  market_slug?: string;
  side?: string;
  shares?: number;
  avg_entry_price?: number;
  current_price?: number;
  invested_usd?: number;
  value_usd?: number;
  unrealized_usd?: number;
  size?: number;
  current_value?: number;
  market_detail?: MarketCard | null;
};

export type WalletSettlement = {
  title?: string;
  profit_usd?: number | null;
  timestamp?: number;
  outcome?: string;
  amount_usd?: number;
  redeemed_usd?: number;
  side?: string;
  won?: boolean;
  lost?: boolean;
  price?: number;
  market_slug?: string;
  condition_id?: string;
};

export type SimilarWallet = {
  address?: string;
  display_name?: string;
  overlap_pct?: number;
  metrics?: {
    realized_pnl?: number;
    win_rate?: number;
  };
};

export type WalletLookupPayload = {
  error?: string;
  identity?: WalletIdentity;
  open_positions?: WalletPosition[];
  recent_activity?: WalletSettlement[];
  recent_redeems?: WalletSettlement[];
  similar_wallets?: SimilarWallet[];
  similar_sort?: string;
  /**
   * Stored similar wallets per sort, from the control plane. When present the
   * Similar tab reads these and never calls the similar-wallets route.
   */
  similar_by_sort?: Partial<Record<"overlap" | "overlap_profitable", SimilarWallet[]>>;
};

type SectionId = "positions" | "settlements" | "similar";
type SortKey =
  | "size_desc"
  | "size_asc"
  | "pnl_desc"
  | "pnl_asc"
  | "recent"
  | "profit"
  | "overlap"
  | "overlap_profitable";

type Props = {
  wallet: WalletLookupPayload;
  onMarketOpen?: (market: MarketCard) => void;
  onFollowupText?: (text: string) => void;
};

const SETTLEMENTS_LIMIT = 20;

/* -------------------------------------------------------------------------- */
/* Helpers                                                                     */
/* -------------------------------------------------------------------------- */

function formatOutcomeCents(raw: unknown): string {
  const v = Number(raw);
  if (!Number.isFinite(v)) return "—";
  return `${Math.round(v * 100)}¢`;
}

function formatWalletProfit(value: unknown): string {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) {
    return "—";
  }
  const profit = Number(value);
  const sign = profit > 0 ? "+" : "";
  return `${sign}${formatUsd(profit)}`;
}

function formatWinRate(value: unknown): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const pct = n <= 1 && n >= 0 ? n * 100 : n;
  return `${pct.toFixed(0)}%`;
}

function extractWalletAddress(value: unknown): string {
  const match = String(value || "").match(/0x[a-fA-F0-9]{40}/i);
  return match ? match[0] : "";
}

function isAddressLikeName(name: string): boolean {
  const value = String(name || "").trim();
  if (!value) return false;
  if (/^0x[a-fA-F0-9]{40}$/i.test(value)) return true;
  if (/^0x[a-fA-F0-9]{40}-/i.test(value)) return true;
  return /^0x[a-fA-F0-9]{16,}/i.test(value);
}

function shortAddress(address: string): string {
  const addr = extractWalletAddress(address) || String(address || "").trim();
  if (!addr) return "Wallet";
  if (/^0x[a-fA-F0-9]{40}$/i.test(addr)) {
    return `${addr.slice(0, 8)}…${addr.slice(-4)}`;
  }
  return addr.length > 12 ? `${addr.slice(0, 6)}…${addr.slice(-4)}` : addr;
}

function walletRowLabel(item: {
  display_name?: string;
  address?: string;
}): string {
  const name = String(item?.display_name || "").trim();
  if (name && !isAddressLikeName(name)) return name;
  const address =
    extractWalletAddress(item?.address) || extractWalletAddress(name);
  if (address) return shortAddress(address);
  if (name) return shortAddress(name);
  return "Wallet";
}

function walletHasDisplayName(item: {
  display_name?: string;
}): boolean {
  const name = String(item?.display_name || "").trim();
  return Boolean(name && !isAddressLikeName(name));
}

function positionInvestedUsd(row: WalletPosition): number | null {
  const direct = Number(row?.invested_usd);
  if (Number.isFinite(direct) && direct > 0) return direct;
  const shares = Number(row?.shares);
  const avgEntry = Number(row?.avg_entry_price);
  if (
    Number.isFinite(shares) &&
    shares > 0 &&
    Number.isFinite(avgEntry) &&
    avgEntry > 0
  ) {
    return shares * avgEntry;
  }
  const value = Number(row?.value_usd);
  const unreal = Number(row?.unrealized_usd);
  if (Number.isFinite(value) && Number.isFinite(unreal)) {
    return Math.max(0, value - unreal);
  }
  return null;
}

function positionSize(row: WalletPosition): number {
  const direct = Number(row?.value_usd);
  if (Number.isFinite(direct) && direct > 0) return direct;
  return positionInvestedUsd(row) ?? 0;
}

function sortPositions(rows: WalletPosition[], sortKey: SortKey): WalletPosition[] {
  const copy = [...rows];
  const pnl = (row: WalletPosition) => Number(row?.unrealized_usd) || 0;
  switch (sortKey) {
    case "pnl_asc":
      return copy.sort((a, b) => pnl(a) - pnl(b));
    case "pnl_desc":
      return copy.sort((a, b) => pnl(b) - pnl(a));
    case "size_asc":
      return copy.sort((a, b) => positionSize(a) - positionSize(b));
    case "size_desc":
    default:
      return copy.sort((a, b) => positionSize(b) - positionSize(a));
  }
}

function sortSettlements(
  events: WalletSettlement[],
  sort: SortKey,
): WalletSettlement[] {
  const rows = [...(events || [])].slice(0, SETTLEMENTS_LIMIT);
  if (sort === "profit") {
    return rows.sort((a, b) => {
      const ap = Number.isFinite(Number(a?.profit_usd))
        ? Number(a.profit_usd)
        : -Infinity;
      const bp = Number.isFinite(Number(b?.profit_usd))
        ? Number(b.profit_usd)
        : -Infinity;
      return bp - ap || Number(b.timestamp || 0) - Number(a.timestamp || 0);
    });
  }
  return rows.sort(
    (a, b) => Number(b.timestamp || 0) - Number(a.timestamp || 0),
  );
}

function formatSettlementWhen(ts: unknown): string {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "";
  const ms = n < 1e12 ? n * 1000 : n;
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

function settlementResultLabel(event: WalletSettlement): string {
  if (event.won) return "Won";
  if (event.lost) return "Lost";
  const outcome = String(event.outcome || "").trim();
  if (outcome) return outcome;
  const price = Number(event.price);
  if (Number.isFinite(price)) {
    if (price >= 0.99) return "Won";
    if (price <= 0.01) return "Lost";
  }
  return "";
}

function settlementRedeemedUsd(event: WalletSettlement): number | null {
  const direct = Number(event.redeemed_usd ?? event.amount_usd);
  if (Number.isFinite(direct) && direct > 0) return direct;
  return null;
}

const SIMILAR_SORTS = new Set<SortKey>(["overlap", "overlap_profitable"]);

function positionToMarket(row: WalletPosition): MarketCard {
  const detail = (row.market_detail || {}) as MarketCard;
  return {
    ...detail,
    question: detail.question || row.title,
    title: detail.title || row.title,
    conditionId: detail.conditionId || row.condition_id,
    condition_id: detail.condition_id || row.condition_id,
    slug: detail.slug || row.market_slug,
    market_slug: detail.market_slug || row.market_slug,
  };
}

/* -------------------------------------------------------------------------- */
/* Sort menu                                                                   */
/* -------------------------------------------------------------------------- */

function SortMenu({
  value,
  options,
  onChange,
}: {
  value: string;
  options: Array<{ value: string; label: string }>;
  onChange: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const current = options.find((o) => o.value === value)?.label || "Sort";

  useEffect(() => {
    if (!open) return;
    const onDoc = (e: MouseEvent) => {
      if (rootRef.current?.contains(e.target as Node)) return;
      setOpen(false);
    };
    document.addEventListener("click", onDoc);
    return () => document.removeEventListener("click", onDoc);
  }, [open]);

  return (
    <div className="wallet-inline__sort" ref={rootRef}>
      <button
        type="button"
        className="wallet-inline__sort-btn"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label="Sort list"
        onClick={(e) => {
          e.stopPropagation();
          setOpen((v) => !v);
        }}
      >
        <svg
          viewBox="0 0 24 24"
          width="14"
          height="14"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <path d="M4 6h10" />
          <path d="M4 12h7" />
          <path d="M4 18h4" />
          <path d="M15 9l3-3 3 3" />
          <path d="M18 6v12" />
        </svg>
        <span className="wallet-inline__sort-label">{current}</span>
      </button>
      {open ? (
        <div className="wallet-inline__sort-menu" role="listbox">
          {options.map((option) => {
            const selected = option.value === value;
            return (
              <button
                key={option.value}
                type="button"
                className={`wallet-inline__sort-option${
                  selected ? " wallet-inline__sort-option--selected" : ""
                }`}
                role="option"
                aria-selected={selected}
                onClick={(e) => {
                  e.stopPropagation();
                  onChange(option.value);
                  setOpen(false);
                }}
              >
                {option.label}
              </button>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Panel                                                                       */
/* -------------------------------------------------------------------------- */

export function WalletLookup({ wallet, onMarketOpen, onFollowupText }: Props) {
  const identity = wallet.identity || {};
  const address = String(identity.address || "").trim();
  const positions = wallet.open_positions || [];
  const settlements = useMemo(
    () =>
      (wallet.recent_activity || wallet.recent_redeems || []).slice(
        0,
        SETTLEMENTS_LIMIT,
      ),
    [wallet.recent_activity, wallet.recent_redeems],
  );

  const [section, setSection] = useState<SectionId>("positions");
  const [sortKey, setSortKey] = useState<SortKey>("size_desc");
  const [similar, setSimilar] = useState<SimilarWallet[]>(
    () => wallet.similar_wallets || [],
  );
  const [similarLoading, setSimilarLoading] = useState(false);
  const [similarError, setSimilarError] = useState("");
  const similarCountRef = useRef(similar.length);
  similarCountRef.current = similar.length;

  const sectionOptions = useMemo(
    () => [
      { value: "positions" as const, label: "Open", count: positions.length },
      {
        value: "settlements" as const,
        label: "Settled",
        count: settlements.length,
      },
      { value: "similar" as const, label: "Similar", count: null as number | null },
    ],
    [positions.length, settlements.length],
  );

  const sortOptions = useMemo(() => {
    if (section === "positions") {
      return [
        { value: "size_desc", label: "Largest" },
        { value: "size_asc", label: "Smallest" },
        { value: "pnl_desc", label: "Highest PnL" },
        { value: "pnl_asc", label: "Lowest PnL" },
      ];
    }
    if (section === "settlements") {
      return [
        { value: "recent", label: "Most recent" },
        { value: "profit", label: "Most profitable" },
      ];
    }
    return [
      { value: "overlap", label: "Similarity" },
      { value: "overlap_profitable", label: "Similarity + profit" },
    ];
  }, [section]);

  useEffect(() => {
    if (section === "positions") setSortKey("size_desc");
    else if (section === "settlements") setSortKey("recent");
    else setSortKey("overlap");
  }, [section]);

  useEffect(() => {
    const seeded = wallet.similar_wallets || [];
    if (seeded.length) {
      setSimilar(seeded);
      setSimilarError("");
      setSimilarLoading(false);
    }
  }, [wallet.similar_wallets]);

  useEffect(() => {
    if (section !== "similar" || !address) return;
    // Wait until section-change sort reset lands on a similar-valid key.
    if (!SIMILAR_SORTS.has(sortKey)) return;

    const stored = wallet.similar_by_sort;
    if (stored) {
      const rows = stored[sortKey as "overlap" | "overlap_profitable"];
      setSimilar(rows || []);
      setSimilarError(rows ? "" : "Similar wallets for this sort are still being prepared.");
      setSimilarLoading(false);
      return;
    }

    const seeded = wallet.similar_wallets || [];
    if (sortKey === "overlap" && seeded.length) {
      setSimilar(seeded);
      setSimilarError("");
      setSimilarLoading(false);
      return;
    }

    // Keep existing rows visible while refetching a different sort.
    const hasRows = similarCountRef.current > 0;
    let cancelled = false;
    if (!hasRows) setSimilarLoading(true);
    setSimilarError("");
    void (async () => {
      try {
        const { res, data } = await apiJson<{
          error?: string;
          wallets?: SimilarWallet[];
        }>(
          `/api/wallets/${encodeURIComponent(address)}/similar?sort=${encodeURIComponent(sortKey)}&limit=5`,
        );
        if (cancelled) return;
        if (!res.ok || data?.error) {
          throw new Error(data?.error || "Could not load similar wallets.");
        }
        setSimilar(data?.wallets || []);
      } catch (err) {
        if (cancelled) return;
        if (!hasRows) setSimilar([]);
        setSimilarError(
          err instanceof Error ? err.message : "Could not load similar wallets.",
        );
      } finally {
        if (!cancelled) setSimilarLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [section, sortKey, address, wallet.similar_wallets, wallet.similar_by_sort]);

  if (wallet.error) return null;

  const sortedPositions = sortPositions(positions, sortKey);
  const sortedSettlements = sortSettlements(settlements, sortKey);

  return (
    <div className="wallet-inline">
      <div className="wallet-inline__toolbar">
        <div className="wallet-inline__tabs" role="tablist" aria-label="Wallet sections">
          {sectionOptions.map((tab) => {
            const active = section === tab.value;
            return (
              <button
                key={tab.value}
                type="button"
                role="tab"
                aria-selected={active}
                className={`wallet-inline__tab${active ? " wallet-inline__tab--active" : ""}`}
                onClick={() => setSection(tab.value)}
              >
                <span className="wallet-inline__tab-label">{tab.label}</span>
                {tab.count != null ? (
                  <span className="wallet-inline__tab-count">{tab.count}</span>
                ) : null}
              </button>
            );
          })}
        </div>
        <div className="wallet-inline__toolbar-meta">
          <span className="wallet-inline__toolbar-meta-label">Sort by</span>
          <SortMenu
            value={sortKey}
            options={sortOptions}
            onChange={(v) => setSortKey(v as SortKey)}
          />
        </div>
      </div>

      <div className="wallet-inline__panels">
        {section === "positions" ? (
          <section className="wallet-inline__section" data-section="positions">
            <div className="wallet-inline__list wallet-inline__positions">
              {sortedPositions.length ? (
                <div className="wallet-inline__pnl-heading" title="Profit and loss">
                  PNL
                </div>
              ) : null}
              {!sortedPositions.length ? (
                <p className="wallet-inline__empty">No open markets.</p>
              ) : (
                sortedPositions.map((row, i) => {
                  const unreal = Number(row.unrealized_usd) || 0;
                  const invested = positionInvestedUsd(row);
                  const openable = Boolean(
                    row.condition_id || row.title || row.market_slug,
                  );
                  const key = [
                    row.condition_id || "",
                    row.side || "",
                    row.title || "",
                    String(i),
                  ].join(":");
                  return (
                    <article
                      key={key}
                      className={`wallet-inline__position${
                        openable ? " wallet-inline__position--clickable" : ""
                      }`}
                      role={openable ? "button" : undefined}
                      tabIndex={openable ? 0 : undefined}
                      title={openable ? "View market details" : undefined}
                      onClick={
                        openable
                          ? () => onMarketOpen?.(positionToMarket(row))
                          : undefined
                      }
                      onKeyDown={
                        openable
                          ? (e) => {
                              if (e.key === "Enter" || e.key === " ") {
                                e.preventDefault();
                                onMarketOpen?.(positionToMarket(row));
                              }
                            }
                          : undefined
                      }
                    >
                      <div className="wallet-inline__row-title">
                        {row.title || "Untitled market"}
                      </div>
                      <div className="wallet-inline__row-footer wallet-inline__row-meta">
                        <span>{row.side || "—"}</span>
                        {invested != null && invested > 0 ? (
                          <span>In {formatUsd(invested)}</span>
                        ) : null}
                        <span>Entry {formatOutcomeCents(row.avg_entry_price)}</span>
                        <span>Now {formatOutcomeCents(row.current_price)}</span>
                        <span
                          className={`pnl-value ${unreal >= 0 ? "pos" : "neg"}`}
                          aria-label={`PNL ${formatUsd(unreal)}`}
                        >
                          {formatUsd(unreal)}
                        </span>
                      </div>
                    </article>
                  );
                })
              )}
            </div>
          </section>
        ) : null}

        {section === "settlements" ? (
          <section className="wallet-inline__section" data-section="settlements">
            <div className="wallet-inline__list wallet-inline__activity">
              {!sortedSettlements.length ? (
                <p className="wallet-inline__empty">No recent settlements.</p>
              ) : (
                sortedSettlements.map((event, i) => {
                  const known = Number.isFinite(Number(event.profit_usd));
                  const profit = Number(event.profit_usd);
                  const when = formatSettlementWhen(event.timestamp);
                  const result = settlementResultLabel(event);
                  const redeemed = settlementRedeemedUsd(event);
                  const outcome = String(event.outcome || "").trim();
                  return (
                    <article
                      key={`${event.title || "settlement"}:${event.timestamp || 0}:${i}`}
                      className="wallet-inline__activity-row wallet-inline__activity-row--settlement"
                    >
                      <div className="wallet-inline__settlement-main">
                        <div className="wallet-inline__row-title">
                          {event.title || "Untitled market"}
                        </div>
                        <div
                          className={`wallet-inline__profit pnl-value ${
                            known ? (profit >= 0 ? "pos" : "neg") : ""
                          }`}
                        >
                          {formatWalletProfit(event.profit_usd)}
                        </div>
                      </div>
                      <div className="wallet-inline__row-meta wallet-inline__settlement-meta">
                        {result ? (
                          <span
                            className={`wallet-inline__settlement-result${
                              event.won
                                ? " wallet-inline__settlement-result--won"
                                : event.lost
                                  ? " wallet-inline__settlement-result--lost"
                                  : ""
                            }`}
                          >
                            {result}
                          </span>
                        ) : null}
                        {outcome && outcome !== result ? (
                          <span>{outcome}</span>
                        ) : null}
                        {redeemed != null ? (
                          <span>Redeemed {formatUsd(redeemed)}</span>
                        ) : null}
                        {when ? <span>{when}</span> : null}
                      </div>
                    </article>
                  );
                })
              )}
            </div>
          </section>
        ) : null}

        {section === "similar" ? (
          <section className="wallet-inline__section" data-section="similar">
            <div className="wallet-inline__list wallet-inline__similar-list">
              {similarLoading && !similar.length ? (
                <p className="wallet-inline__loading">Loading similar wallets…</p>
              ) : null}
              {!similarLoading && similarError && !similar.length ? (
                <p className="wallet-inline__empty">{similarError}</p>
              ) : null}
              {!similarLoading && !similarError && !similar.length ? (
                <p className="wallet-inline__empty">No similar wallets found.</p>
              ) : null}
              {similarError && similar.length ? (
                <p className="wallet-inline__empty wallet-inline__empty--inline">
                  {similarError}
                </p>
              ) : null}
              {similar.slice(0, 5).map((item, i) => {
                    const pnl = Number(item.metrics?.realized_pnl) || 0;
                    return (
                      <article
                        key={`${item.address || "wallet"}:${i}`}
                        className="wallet-inline__similar-row"
                        role={item.address ? "button" : undefined}
                        tabIndex={item.address ? 0 : undefined}
                        onClick={
                          item.address && onFollowupText
                            ? () =>
                                onFollowupText(
                                  `Tell everything about this wallet address, ${item.address}`,
                                )
                            : undefined
                        }
                        onKeyDown={
                          item.address && onFollowupText
                            ? (e) => {
                                if (e.key === "Enter" || e.key === " ") {
                                  e.preventDefault();
                                  onFollowupText(
                                    `Tell everything about this wallet address, ${item.address}`,
                                  );
                                }
                              }
                            : undefined
                        }
                      >
                        <div className="wallet-inline__similar-main">
                          <div className="wallet-inline__similar-name">
                            {walletRowLabel(item)}
                          </div>
                          {item.address && walletHasDisplayName(item) ? (
                            <div className="wallet-inline__similar-address">
                              {shortAddress(item.address)}
                            </div>
                          ) : null}
                        </div>
                        <div className="wallet-inline__similar-metrics">
                          <span>
                            Similarity {formatWinRate(item.overlap_pct)}
                          </span>
                          <span>
                            PnL{" "}
                            <span
                              className={`pnl-value ${pnl >= 0 ? "pos" : "neg"}`}
                            >
                              {formatUsd(pnl)}
                            </span>
                          </span>
                          <span>
                            Win {formatWinRate(item.metrics?.win_rate)}
                          </span>
                        </div>
                      </article>
                    );
                  })}
            </div>
          </section>
        ) : null}
      </div>
    </div>
  );
}

export default WalletLookup;
