"use client";

import Link from "next/link";
import { useState } from "react";
import { ArrowUpRight, Layers3, Plus, Users } from "lucide-react";
import { getBaskets, getCurrentUser } from "@/lib/mobile/mock/source";
import styles from "./BasketsScreen.module.css";

type BasketTab = "Mine" | "Backed";
const tabs: BasketTab[] = ["Mine", "Backed"];

export function BasketsScreen() {
  const [tab, setTab] = useState<BasketTab>("Mine");
  const currentUser = getCurrentUser();
  const baskets = getBaskets().filter((basket) => tab === "Mine" ? basket.creator === currentUser : basket.creator !== currentUser && basket.deposits.some((deposit) => deposit.user === currentUser));
  return <section className={styles.page} aria-label="Baskets">
    <div className={styles.heading}>
      <div><span className={styles.eyebrow}>COLLECTIVE CONVICTION</span><h1>Baskets</h1><p>Manage the baskets you create and back.</p></div>
      <Link className={styles.create} href="/mobile/baskets/new" aria-label="Create a basket"><Plus size={21} aria-hidden="true" /><span>Create</span></Link>
    </div>
    <div className={styles.filters} aria-label="Filter baskets">{tabs.map((item) => <button key={item} className={styles.filter} aria-pressed={tab === item} onClick={() => setTab(item)}>{item}</button>)}</div>
    <div className={styles.sectionTitle}><div><h2>{tab === "Mine" ? "Your baskets" : "Baskets you back"}</h2><p>{"Your mock activity, all in one place"}</p></div><Layers3 size={20} aria-hidden="true" /></div>
    {baskets.length ? <div className={styles.grid}>{baskets.map((basket) => <Link className={styles.card} href={`/mobile/baskets/${basket.id}`} key={basket.id}>
      <div className={styles.cardTop}><span className={styles.status}>{basket.status === "collecting" ? "OPEN FOR DEPOSITS" : basket.status === "trading" ? "TRADING" : "SETTLED"}</span><ArrowUpRight size={18} aria-hidden="true" /></div>
      <div className={styles.cardTitle}><span className={styles.cardKicker}>MOCK BASKET</span><h3>{basket.title}</h3><p>by @{basket.creator}</p></div>
      <div className={styles.cardBottom}><div><span>Total value</span><strong>${basket.tvl.toLocaleString()}</strong></div><div><span>Term · Fee</span><strong>{basket.termDays}d · {basket.feePct}%</strong></div></div>
      <div className={styles.cardFooter}><span><Users size={13} aria-hidden="true" /> {basket.deposits.length} contributors</span><span>Creator ${basket.creatorStake.toLocaleString()}</span></div>
    </Link>)}</div> : <div className={styles.empty}><div className={styles.emptyIcon}><Layers3 size={24} /></div><h3>{tab === "Mine" ? "Your ideas start here" : "Nothing here yet"}</h3><p>{tab === "Mine" ? "Create a basket to bring your thesis to life." : "Baskets you back will appear here."}</p><Link href={tab === "Mine" ? "/mobile/baskets/new" : "/mobile/explore"}>{tab === "Mine" ? "Create a basket" : "Explore baskets"} <ArrowUpRight size={15} /></Link></div>}
  </section>;
}
