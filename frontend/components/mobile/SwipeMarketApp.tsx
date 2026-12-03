"use client";
import { useEffect, useRef, useState, type PointerEvent } from "react";
import { Bell, BookOpen, ChevronDown, MessageCircle, Sparkles, UserRound, Zap } from "lucide-react";
import styles from "./SwipeMarketApp.module.css";

type Market = {
  id: string;
  category: string;
  eyebrow: string;
  title: string;
  subtitle: string;
  yes: number;
  no: number;
  volume: string;
  end: string;
  change: string;
  icon: string;
  tone: string;
  points: string;
};

const markets: Market[] = [
  {
    id: "btc-100k",
    category: "Crypto",
    eyebrow: "BITCOIN · PRICE",
    title: "Will Bitcoin close above $100,000 this month?",
    subtitle: "Resolves from the reference price at month end.",
    yes: 68,
    no: 33,
    volume: "$2.4m",
    end: "30 days left",
    change: "+8.2% today",
    icon: "₿",
    tone: "orange",
    points: "0,86 28,80 52,86 78,62 104,70 130,42 156,50 180,28 206,33 232,15 260,19 286,4",
  },
  {
    id: "fed-cut",
    category: "Economics",
    eyebrow: "FEDERAL RESERVE · RATES",
    title: "Will the Fed cut rates before year end?",
    subtitle: "Markets resolve from the FOMC rate decision.",
    yes: 42,
    no: 59,
    volume: "$861k",
    end: "Before year end",
    change: "+2.4% today",
    icon: "↘",
    tone: "blue",
    points: "0,22 28,34 52,26 78,48 104,38 130,68 156,53 180,73 206,58 232,79 260,68 286,86",
  },
  {
    id: "eth-etf",
    category: "Crypto",
    eyebrow: "ETHEREUM · ETF",
    title: "Will spot ETH ETFs see inflows this week?",
    subtitle: "Resolves using the weekly net flow report.",
    yes: 76,
    no: 25,
    volume: "$529k",
    end: "This week",
    change: "+5.1% today",
    icon: "◆",
    tone: "violet",
    points: "0,72 28,65 52,70 78,51 104,59 130,43 156,49 180,34 206,39 232,21 260,25 286,9",
  },
  {
    id: "climate-summit",
    category: "World",
    eyebrow: "WORLD · CLIMATE",
    title: "Will a new climate accord be announced by year end?",
    subtitle: "Resolves after an official agreement is published.",
    yes: 31,
    no: 70,
    volume: "$184k",
    end: "By year end",
    change: "+1.7% today",
    icon: "✳",
    tone: "green",
    points: "0,78 28,74 52,60 78,68 104,47 130,54 156,41 180,56 206,39 232,44 260,27 286,25",
  },
];


export function SwipeMarketApp() {
  const [index, setIndex] = useState(0);
  const [expanded, setExpanded] = useState<"entry" | "risk" | null>("entry");
  const [toolMessage, setToolMessage] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [decisions, setDecisions] = useState<Record<string, { entry: string; side: string; stake: string; estimated: string; takeProfit: string; stopLoss: string }>>({});
  const start = useRef<{ x: number; y: number } | null>(null);
  const market = markets[index];
  const decision = decisions[market.id] ?? { entry: String(market.yes), side: "YES", stake: "10", estimated: String(market.yes), takeProfit: "80", stopLoss: "40" };
  const updateDecision = (field: keyof typeof decision, value: string) => setDecisions((current) => ({ ...current, [market.id]: { ...decision, [field]: value } }));
  useEffect(() => { if ("serviceWorker" in navigator) void navigator.serviceWorker.register("/sw.js").catch(() => undefined); }, []);
  function down(event: PointerEvent<HTMLElement>) { start.current = { x: event.clientX, y: event.clientY }; event.currentTarget.setPointerCapture(event.pointerId); }
  function enterMarket() {
    setConfirmation(`Demo market entered · ${decision.side} · $${decision.stake} at ${decision.entry}¢`);
    setIndex((value) => (value + 1) % markets.length);
  }
  function up(event: PointerEvent<HTMLElement>) {
    if (!start.current) return;
    const dx = event.clientX - start.current.x;
    const dy = event.clientY - start.current.y;
    start.current = null;
    if (Math.abs(dx) < 80 || Math.abs(dx) <= Math.abs(dy)) return;
    if (dx < 0) setIndex((value) => (value + 1) % markets.length);
    else enterMarket();
  }
  return <main className={styles.page}><div className={styles.app}>
    <header className={styles.simpleHeader}>
      <button type="button" className={styles.headerButton} aria-label="Notifications"><Bell size={20}/></button>
      <img src="/images/mobile-wordmark.png" alt="Conduence" className={styles.wordmark}/>
      <button type="button" className={styles.headerButton} aria-label="Profile"><UserRound size={20}/></button>
    </header>
    <section className={styles.cardArea}>
      <article className={styles.marketCard} onPointerDown={down} onPointerUp={up} onPointerCancel={() => { start.current = null; }} aria-label="Swipe right to enter the demo market or left to skip">
              <div className={styles.referenceHeader}>
                <div className={styles.referenceIcon} aria-hidden="true">{market.icon}</div>
                <div><p className={styles.referenceCategory}>{market.category} · {market.eyebrow.split(" · ")[0]}</p><h2>{market.title}</h2></div>
              </div>
              <div className={styles.referenceLegend}><span><i /> Yes {market.yes}%</span><span><i /> No {market.no}%</span></div>
              <div className={styles.referenceChart}>
                <div className={styles.chartGrid}><span>100%</span><span>75%</span><span>50%</span><span>25%</span><span>0%</span></div>
                <svg viewBox="0 0 286 100" preserveAspectRatio="none" role="img" aria-label={`Sample yes price trend, ${market.change}`}>
                  <polyline points={market.points} fill="none" stroke="#278dd0" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" vectorEffect="non-scaling-stroke" />
                  <circle cx="286" cy={market.points.split(" ").slice(-1)[0]?.split(",")[1]} r="2" fill="#278dd0" />
                </svg>
              </div>
              <div className={styles.referenceDates}><span>Earlier</span><span>Now</span></div>
              <div className={styles.referenceFooter}><span><strong>{market.volume}</strong> Vol.</span><span>{market.end}</span><span>{market.change}</span></div>
              <div className={styles.decisionArea} onPointerDown={(event) => event.stopPropagation()} onPointerUp={(event) => event.stopPropagation()}>
                <p className={styles.decisionLabel}>Smart money activity <span>· Sample decision</span></p>
                <div className={styles.decisionBoxes}>
                  <div className={styles.decisionBox}>
                    <button type="button" className={styles.decisionToggle} aria-expanded={expanded === "entry"} aria-controls="entry-fields" onClick={() => setExpanded(expanded === "entry" ? null : "entry")}>
                      <span><strong>Entry details</strong><small>{decision.side} · {decision.entry || "—"}¢ · ${decision.stake || "—"}</small></span><ChevronDown size={18} className={expanded === "entry" ? styles.chevronOpen : ""} />
                    </button>
                  </div>
                  <div className={styles.decisionBox}>
                    <button type="button" className={styles.decisionToggle} aria-expanded={expanded === "risk"} aria-controls="risk-fields" onClick={() => setExpanded(expanded === "risk" ? null : "risk")}>
                      <span><strong>Risk management</strong><small>Take profit {decision.takeProfit || "—"}¢ · Stop loss {decision.stopLoss || "—"}¢</small></span><ChevronDown size={18} className={expanded === "risk" ? styles.chevronOpen : ""} />
                    </button>
                  </div>
                </div>
                {expanded === "entry" && <div className={styles.decisionEditor} id="entry-fields">
                  <p>Customize entry</p><div className={styles.decisionFields}>
                    <label>Entry price <strong>{decision.entry}¢</strong><input type="range" min="1" max="99" step="1" value={decision.entry} onChange={(event) => updateDecision("entry", event.target.value)} /></label>
                    <div className={styles.sideChoice}><span>Side</span><div>{["YES", "NO"].map((side) => <button key={side} type="button" aria-pressed={decision.side === side} onClick={() => updateDecision("side", side)}>{side}</button>)}</div></div>
                    <label>Stake <strong>${decision.stake}</strong><input type="range" min="1" max="100" step="1" value={decision.stake} onChange={(event) => updateDecision("stake", event.target.value)} /></label>
                    <label>Estimated probability <strong>{decision.estimated}%</strong><input type="range" min="0" max="100" step="1" value={decision.estimated} onChange={(event) => updateDecision("estimated", event.target.value)} /></label>
                  </div>
                </div>}
                {expanded === "risk" && <div className={styles.decisionEditor} id="risk-fields">
                  <p>Customize risk</p><div className={styles.decisionFields}>
                    <label>Take profit <strong>{decision.takeProfit}¢</strong><input type="range" min="1" max="99" step="1" value={decision.takeProfit} onChange={(event) => updateDecision("takeProfit", event.target.value)} /></label>
                    <label>Stop loss <strong>{decision.stopLoss}¢</strong><input type="range" min="1" max="99" step="1" value={decision.stopLoss} onChange={(event) => updateDecision("stopLoss", event.target.value)} /></label>
                  </div>
                </div>}
              </div>
      <div className={styles.agentBar} onPointerDown={(event) => event.stopPropagation()} onPointerUp={(event) => event.stopPropagation()}>
        <button type="button" className={styles.agentButton} onClick={() => setToolMessage("Agent conversation will be available when connected.")} aria-label="Talk to agent"><Sparkles size={18}/><span>Agent</span></button>
        <div className={styles.agentTools}>
          <button type="button" onClick={() => setToolMessage("Triggers will be available when connected.")} aria-label="Triggers"><Zap size={17}/></button>
          <button type="button" onClick={() => setToolMessage("Memory will be available when connected.")} aria-label="Memory"><BookOpen size={17}/></button>
          <button type="button" onClick={() => setToolMessage("Traces will be available when connected.")} aria-label="Traces"><MessageCircle size={17}/></button>
        </div>
      </div>
      {toolMessage && <div className={styles.toolMessage} role="status" onClick={() => setToolMessage("")}>{toolMessage} <span>×</span></div>}
      </article>
    </section>
    {confirmation && <div className={styles.entryNotice} role="status">{confirmation}<button type="button" onClick={() => setConfirmation("")} aria-label="Dismiss notification">×</button></div>}
  </div></main>;
}
