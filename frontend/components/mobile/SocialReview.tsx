"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { X } from "lucide-react";
import { analyzeSocialItem, getAttachedSocialMemories, saveReviewedSocialAnalysis, type SocialAnalysis, type SocialItem } from "@/lib/mobile/mock/social";
import styles from "./SocialReview.module.css";

type SocialReviewProps = { item: SocialItem; onClose: () => void; initialStep?: "source" | "memory" };
export function SocialReview({ item, onClose, initialStep = "source" }: SocialReviewProps) {
  const [step, setStep] = useState<"source" | "memory" | "result" | "saved">(initialStep);
  const memories = getAttachedSocialMemories();
  const [memoryId, setMemoryId] = useState(memories.length === 1 ? memories[0].id : "");
  const [result, setResult] = useState<SocialAnalysis | null>(null);
  const [offset, setOffset] = useState(0);
  const startX = useRef<number | null>(null);
  const dialogRef = useRef<HTMLElement | null>(null);
  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const dialog = dialogRef.current;
    const controls = () => Array.from(dialog?.querySelectorAll<HTMLElement>('button:not([disabled]), a[href], select') ?? []);
    controls()[0]?.focus();
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") { onClose(); return; }
      if (event.key === "ArrowRight" && step === "source") { event.preventDefault(); setStep("memory"); return; }
      if (event.key !== "Tab") return;
      const items = controls();
      if (!items.length) { event.preventDefault(); return; }
      if (event.shiftKey && document.activeElement === items[0]) { event.preventDefault(); items[items.length - 1].focus(); }
      else if (!event.shiftKey && document.activeElement === items[items.length - 1]) { event.preventDefault(); items[0].focus(); }
    };
    document.addEventListener("keydown", handleKey);
    return () => { document.removeEventListener("keydown", handleKey); previous?.focus(); };
  }, [onClose, step]);
  function runAnalysis() {
    const next = analyzeSocialItem(item, memoryId);
    if (next) { setResult(next); setStep("result"); }
  }
  return <div className={styles.backdrop} onClick={onClose}><section ref={dialogRef} className={styles.sheet} role="dialog" aria-modal="true" aria-label="Analyze a social idea" onClick={(event) => event.stopPropagation()}>
    <div className={styles.header}><div><span className={styles.eyebrow}>SOCIAL DISCOVERY · MOCK</span><h2>{step === "source" ? "A shared idea" : step === "memory" ? "Choose a memory" : step === "result" ? "Review analysis" : "Saved to memory"}</h2></div><button className={styles.close} onClick={onClose} aria-label="Close"><X size={21} /></button></div>
    {step === "source" && <>
      <div className={styles.source} style={{ transform: "translateX(" + offset + "px)", touchAction: "pan-y" }} onPointerDown={(event) => { startX.current = event.clientX; event.currentTarget.setPointerCapture(event.pointerId); }} onPointerMove={(event) => { if (startX.current !== null) setOffset(event.clientX - startX.current); }} onPointerUp={() => { if (offset > 80) setStep("memory"); startX.current = null; setOffset(0); }} onPointerCancel={() => { startX.current = null; setOffset(0); }}>
        <span className={styles.tag}>{item.kind === "position" ? "PUBLIC POSITION" : "PUBLIC BASKET"} · @{item.owner}</span><h3>{item.title}</h3>
        {item.kind === "position" ? <><p><strong>{item.side}</strong> · Entry {Math.round(item.entryPrice * 100)}¢ → Snapshot {Math.round(item.currentPrice * 100)}¢</p><p>PNL snapshot: {item.pnlUsd === null ? "Not shared" : (item.pnlUsd >= 0 ? "+" : "−") + "$" + Math.abs(item.pnlUsd).toFixed(2)}</p><p className={styles.muted}>Snapshot, not a guarantee of future returns.</p></> : <><p>Visible thesis: {item.thesis ?? "Unavailable"}</p><p className={styles.muted}>{item.positions.length ? item.positions.length + " constituent positions shared" : "Constituent positions are unavailable in this snapshot."}</p></>}
      </div>
      <p className={styles.helper}>Swipe right or use the button to analyze this idea. This does not buy or deposit.</p>
      <button className={styles.primary} onClick={() => setStep("memory")}>Analyze with my agent →</button>
      <Link className={styles.textLink} href={item.kind === "basket" ? "/mobile/baskets/" + item.id : "/mobile/markets/" + item.conditionId}>View {item.kind === "basket" ? "basket" : "market"} details</Link>
    </>}
    {step === "memory" && <><p className={styles.helper}>Choose a memory attached to your agent. The analysis uses your thesis and current mock market information, not the original trader’s reasoning.</p>{memories.length ? <><label className={styles.label}>Agent memory<select value={memoryId} onChange={(event) => setMemoryId(event.target.value)}><option value="">Select a memory</option>{memories.map((memory) => <option key={memory.id} value={memory.id}>{memory.label} · v{memory.version}</option>)}</select></label>{memoryId && <div className={styles.memory}>{memories.find((memory) => memory.id === memoryId)?.text}</div>}<button className={styles.primary} disabled={!memoryId} onClick={runAnalysis}>Analyze idea</button></> : <div className={styles.empty}><p>No thesis memory is attached yet. Build one before analyzing an idea.</p><Link href="/mobile/agent/memory/shape">Build a thesis →</Link></div>}<button className={styles.textButton} onClick={() => setStep("source")}>Back</button></>}
    {step === "result" && result && <><p className={styles.resultLabel}>{result.verdict === "potential-fit" ? "POTENTIALLY RELATED · REVIEW NEEDED" : "FIT OR CONFLICT UNCLEAR"}</p><p>{result.reason}</p><div className={styles.memory}><strong>Your thesis · v{result.thesisVersion}</strong><p>{result.thesisText}</p></div><h3>What to consider</h3><ul>{result.risks.map((risk) => <li key={risk}>{risk}</li>)}</ul><p className={styles.helper}>Mock result: no trade recommendation. Saving links this source as evidence; it does not change your thesis, buy, or deposit.</p><button className={styles.primary} onClick={() => { saveReviewedSocialAnalysis(result); setStep("saved"); }}>Save reviewed evidence</button><button className={styles.textButton} onClick={onClose}>Close without saving</button></>}
    {step === "saved" && <><p>The source and reviewed mock analysis are linked to your selected memory for this session. Your thesis has not changed.</p><Link className={styles.primary} href="/mobile/agent/memory">View memory</Link><button className={styles.textButton} onClick={onClose}>Done</button></>}
  </section></div>;
}
