"use client";

import Link from "next/link";
import Image from "next/image";
import { Bookmark, CircleDollarSign, Globe2, Trophy } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { useFeed } from "@/lib/mobile/hooks";
import { getPositions } from "@/lib/mobile/mock/source";
import { useMobileDataSource } from "@/lib/mobile/provider";
import { MOBILE_FLAGS } from "@/lib/mobile/flags";
import { validateOrder } from "@/lib/mobile/validation";
import type { CardCustomization, MarketRecommendationCard } from "@/lib/mobile/types";
import styles from "./Screen.module.css";
import home from "./HomeScreen.module.css";

function initialOrder(card: MarketRecommendationCard): CardCustomization {
  return { ...card.recommended, stopLoss: card.risk.exitPlan.find((rule) => rule.type === "stop_loss")?.threshold ?? card.yesPrice - 0.1, takeProfit: null };
}
export function HomeScreen() {
  const { data, loading, error, refresh } = useFeed();
  const source = useMobileDataSource();
  const card = data[0];
  const [order, setOrder] = useState<CardCustomization | null>(null);
  const [customize, setCustomize] = useState(false);
  const [message, setMessage] = useState("");
  const [pending, setPending] = useState<{ card: MarketRecommendationCard; order: CardCustomization } | null>(null);
  const [seconds, setSeconds] = useState<number>(MOBILE_FLAGS.undoSeconds);
  const [sheet, setSheet] = useState<"Memory" | "Trigger" | "Reasoning" | "Smart money" | null>(null);
  const startX = useRef<number | null>(null);
  const sheetRef = useRef<HTMLElement | null>(null);
  const [offset, setOffset] = useState(0);
  const activeOrder = order ?? (card ? initialOrder(card) : null);
  const act = useCallback((action: "buy" | "reject" | "save") => {
    if (!card || !activeOrder || pending) return;
    if (action === "buy") {
      void source.getLimits().then((limits) => {
        const result = validateOrder(activeOrder, card, limits, { freeCashUsd: 10000 - limits.spentTodayUsd, eventSpentUsd: getPositions().filter((position) => position.card.eventId === card.eventId).reduce((total, position) => total + position.customization.stakeUsd, 0), heldConditionIds: getPositions().filter((position) => position.status !== "closed").map((position) => position.card.conditionId), currentYesPrice: card.yesPrice });
        if (result.stale) { setMessage("Price moved — review new quote"); refresh(); return; }
        if (result.errors.length) { setMessage(result.errors[0].message); setCustomize(true); return; }
        setMessage("");
        setSeconds(MOBILE_FLAGS.undoSeconds);
        setPending({ card, order: activeOrder });
      });
    } else {
      void source.swipe(card.id, action).then(() => { setOrder(null); setCustomize(false); setMessage(action === "save" ? "Saved to watchlist" : ""); });
    }
  }, [activeOrder, card, pending, refresh, source]);
  useEffect(() => {
    if (!pending) return;
    const startedAt = Date.now();
    const interval = window.setInterval(() => setSeconds(Math.max(0, MOBILE_FLAGS.undoSeconds - Math.floor((Date.now() - startedAt) / 1000))), 250);
    const timer = window.setTimeout(() => {
      if (Date.now() - pending.card.quotedAt > 60_000) { setPending(null); setMessage("Price moved — review new quote"); refresh(); return; }
      void source.swipe(pending.card.id, "buy", pending.order).then(() => { setPending(null); setOrder(null); setCustomize(false); });
    }, MOBILE_FLAGS.undoSeconds * 1000);
    return () => { window.clearTimeout(timer); window.clearInterval(interval); };
  }, [pending, refresh, source]);
  useEffect(() => {
    const key = (event: KeyboardEvent) => {
      if (event.target instanceof HTMLInputElement || event.target instanceof HTMLTextAreaElement || sheet) return;
      if (event.key === "ArrowLeft") act("reject");
      if (event.key === "ArrowRight") act("buy");
      if (event.key.toLowerCase() === "s") act("save");
    };
    window.addEventListener("keydown", key); return () => window.removeEventListener("keydown", key);
  }, [act, sheet]);
  useEffect(() => {
    if (!sheet) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const panel = sheetRef.current;
    const controls = () => Array.from(panel?.querySelectorAll<HTMLElement>("a[href], button:not([disabled])") ?? []);
    controls()[0]?.focus();
    const key = (event: KeyboardEvent) => {
      if (event.key === "Escape") { setSheet(null); return; }
      if (event.key !== "Tab") return;
      const items = controls();
      if (!items.length) { event.preventDefault(); return; }
      if (event.shiftKey && document.activeElement === items[0]) { event.preventDefault(); items[items.length - 1].focus(); }
      else if (!event.shiftKey && document.activeElement === items[items.length - 1]) { event.preventDefault(); items[0].focus(); }
    };
    document.addEventListener("keydown", key);
    return () => { document.removeEventListener("keydown", key); previous?.focus(); };
  }, [sheet]);
  const update = (change: Partial<CardCustomization>) => activeOrder && setOrder({ ...activeOrder, ...change });
  return <>
    {loading ? <div className={styles.card} role="status">Loading recommendations…</div> : error ? <div className={styles.card}><p>{error}</p><button className={styles.secondary} onClick={refresh}>Try again</button></div> : !card || !activeOrder ? <div className={styles.card}><h2>You’re all caught up</h2><p className={styles.muted}>Shape a thesis or explore your saved markets.</p><div className={styles.actions}><Link className={styles.secondary} href="/mobile/agent/memory/shape">Shape thesis</Link><Link className={styles.secondary} href="/mobile/watchlist">Watchlist</Link></div></div> : <article className={`${styles.card} ${styles.feedCard} ${home.marketCard}`} style={{ transform: `translateX(${offset}px) rotate(${offset / 24}deg)`, touchAction: "pan-y" }} onPointerDown={(e) => { if ((e.target as HTMLElement).closest("button, a, input, select")) return; startX.current = e.clientX; e.currentTarget.setPointerCapture(e.pointerId); }} onPointerMove={(e) => { if (startX.current !== null) setOffset(e.clientX - startX.current); }} onPointerUp={() => { if (offset > 80) act("buy"); if (offset < -80) act("reject"); startX.current = null; setOffset(0); }} onPointerCancel={() => { startX.current = null; setOffset(0); }}>
      <div className={home.postHeader}>
        <div className={home.marketHeading}>
          <div className={home.marketImage} aria-hidden="true">{card.image ? <Image src={card.image} alt="" fill sizes="60px" unoptimized /> : card.category === "Sports" ? <Trophy size={25} /> : card.category === "World" || card.category === "Politics" ? <Globe2 size={25} /> : <CircleDollarSign size={25} />}</div>
          <div className={home.headingText}><span className={home.category}>{card.category} · Polymarket</span><h2 className={home.title}>{card.title}</h2></div>
        </div>
        <button className={styles.bookmark} onClick={() => act("save")} aria-label="Save market to watchlist"><Bookmark size={22} strokeWidth={1.8} /></button>
      </div>
      <div className={home.postMedia}>
        <div className={home.quote}><strong>{Math.round(card.yesPrice * 100)}¢</strong><span>YES price</span></div>
        <svg className={styles.chart + " " + home.chart} viewBox="0 0 300 100" preserveAspectRatio="none" role="img" aria-label="Mock price history"><polyline points={card.priceHistory.map(([, price], i) => (i * 20) + "," + (85 - ((price - Math.min(...card.priceHistory.map((point) => point[1]))) / Math.max(.01, Math.max(...card.priceHistory.map((point) => point[1])) - Math.min(...card.priceHistory.map((point) => point[1])))) * 65)).join(" ")} /></svg>
        <div className={home.mediaFooter}><span>NO {Math.round(card.noPrice * 100)}¢</span><span>Volume ${(card.volume24h / 1000).toFixed(0)}k</span></div>
      </div>
      <div className={home.postDetails}><button className={home.smartMoney} onClick={() => setSheet("Smart money")}><strong>Smart money</strong><span>{card.smartMoney.smartWallets} wallets · {card.smartMoney.side} →</span></button><p className={home.resolves}>Resolves {new Date(card.resolvesAt).toLocaleDateString()}</p></div>
      <div className={`${styles.grid} ${home.recommendations}`}><button className={styles.stat} onClick={() => setCustomize(!customize)}>Recommended<strong>{activeOrder.side} · {Math.round(activeOrder.entryPrice * 100)}¢ · ${activeOrder.stakeUsd}</strong></button><button className={styles.stat} onClick={() => setCustomize(!customize)}>Risk management<strong>SL {Math.round(activeOrder.stopLoss * 100)}¢ · {activeOrder.takeProfit === null ? "No TP" : `TP ${Math.round(activeOrder.takeProfit * 100)}¢`}</strong></button></div>
      {customize && <div><label className={styles.field}>Stake · ${activeOrder.stakeUsd}<input type="range" min="1" max="100" value={activeOrder.stakeUsd} onChange={(e) => update({ stakeUsd: Number(e.target.value) })} /></label><label className={styles.field}>Entry · {Math.round(activeOrder.entryPrice * 100)}¢<input type="range" min="1" max="99" value={Math.round(activeOrder.entryPrice * 100)} onChange={(e) => update({ entryPrice: Number(e.target.value) / 100 })} /></label>{activeOrder.entryPrice < (activeOrder.side === "YES" ? card.yesPrice : card.noPrice) && <p className={styles.muted}>Rests as a limit order</p>}<label className={styles.field}>Stop loss · {Math.round(activeOrder.stopLoss * 100)}¢<input type="range" min="0" max="99" value={Math.round(activeOrder.stopLoss * 100)} onChange={(e) => update({ stopLoss: Number(e.target.value) / 100 })} /></label><label className={styles.field}>Take profit<select value={activeOrder.takeProfit === null ? "none" : "set"} onChange={(e) => update({ takeProfit: e.target.value === "none" ? null : Math.min(.99, activeOrder.entryPrice + .1) })}><option value="none">None · hold to resolution</option><option value="set">Set take profit</option></select></label>{activeOrder.takeProfit !== null && <label className={styles.field}>Take profit · {Math.round(activeOrder.takeProfit * 100)}¢<input type="range" min="1" max="100" value={Math.round(activeOrder.takeProfit * 100)} onChange={(e) => update({ takeProfit: Number(e.target.value) / 100 })} /></label>}<label className={styles.field}>Estimated probability · {Math.round(activeOrder.estimatedProbability * 100)}%<input type="range" min="1" max="99" value={Math.round(activeOrder.estimatedProbability * 100)} onChange={(e) => update({ estimatedProbability: Number(e.target.value) / 100 })} /></label><label className={styles.field}>Side<select value={activeOrder.side} onChange={(e) => { const side = e.target.value as "YES" | "NO"; const entryPrice = side === "YES" ? card.yesPrice : card.noPrice; update({ side, entryPrice, stopLoss: Math.max(0, entryPrice - .1), takeProfit: null }); }}><option>YES</option><option>NO</option></select></label>{activeOrder.side !== card.recommended.side && <p className={styles.error}>Against your agent’s recommendation</p>}</div>}
      <p className={styles.muted}>Price can gap past your stop loss. Holding period ends {new Date(card.holdingPeriodEndsAt).toLocaleDateString()}.</p>
    </article>}
    {!loading && !error && card && <div className={styles.floatingControls}><Link className={styles.agentBubble} href="/mobile/agent" aria-label="Open your agent"><Image src="/favicon-dark.png" width={26} height={26} alt="" aria-hidden="true" /></Link><div className={styles.contextPill} aria-label="Card context">{(["Memory", "Trigger", "Reasoning"] as const).map((label) => <button key={label} onClick={() => setSheet(label)}>{label}</button>)}</div></div>}
    {(pending || message) && <div className={styles.toast} role="status" aria-live="polite"><span>{pending ? `Mock order places in ${seconds}s` : message}</span><button onClick={() => { setPending(null); setMessage(""); }}>{pending ? "Undo" : "Dismiss"}</button></div>}
    {sheet && <div className={styles.sheetBackdrop} onClick={() => setSheet(null)}><section ref={sheetRef} className={styles.sheet} role="dialog" aria-modal="true" aria-label={sheet} onClick={(e) => e.stopPropagation()}><div className={styles.row}><h2>{sheet}</h2><button className={styles.secondary} onClick={() => setSheet(null)}>Close</button></div><p className={styles.muted}>{sheet === "Reasoning" ? "The agent estimates an edge over the current market price based on the attached thesis." : sheet === "Smart money" ? "Mock activity indicates net buying by tracked wallets." : sheet === "Trigger" ? "This recommendation was generated by a mock event." : "Your agent uses its attached memories to evaluate this market."}</p><Link className={styles.link} href={sheet === "Memory" ? "/mobile/agent/memory" : sheet === "Trigger" ? "/mobile/agent/triggers" : "/mobile/agent"}>See all →</Link></section></div>}
  </>;
}
