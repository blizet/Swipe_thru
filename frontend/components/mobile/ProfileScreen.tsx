"use client";

import Link from "next/link";
import { useState } from "react";
import { Bell, Bookmark, ChevronDown, Grid3X3, Layers3, Settings } from "lucide-react";
import { getBaskets, getMarkets, getMockThesis, getSaved, isFollowing, toggleFollow } from "@/lib/mobile/mock/source";
import styles from "./ProfileScreen.module.css";

type ProfileScreenProps = { handle: string; own: boolean };

export function ProfileScreen({ handle, own }: ProfileScreenProps) {
  const [tab, setTab] = useState<"markets" | "baskets" | "saved">("markets");
  const [notice, setNotice] = useState("");
  const thesis = getMockThesis();
  const baskets = getBaskets().filter((basket) => basket.creator === handle && (own || basket.visibility === "public"));
  const markets = getMarkets().slice(0, 6);
  const saved = getSaved();
  const tabs = [
    { id: "markets" as const, label: "Markets", Icon: Grid3X3 },
    { id: "baskets" as const, label: "Baskets", Icon: Layers3 },
    ...(own ? [{ id: "saved" as const, label: "Saved", Icon: Bookmark }] : []),
  ];
  async function share() {
    const url = window.location.href;
    try {
      if (navigator.share) await navigator.share({ title: `@${handle} on Conduence`, url });
      else { await navigator.clipboard.writeText(url); setNotice("Profile link copied"); }
    } catch { setNotice("Could not share the profile link"); }
  }
  return <div className={styles.profile}>
    <header className={styles.topbar}>
      <Link href={own ? "/mobile/settings" : "/mobile/explore"} aria-label={own ? "Settings" : "Back to explore"}><Settings size={24} /></Link>
      <div className={styles.handle}>{handle}<ChevronDown size={16} aria-hidden="true" /></div>
      <Link href="/mobile/notifications" aria-label="Notifications"><Bell size={23} /></Link>
    </header>
    <div className={styles.body}>
      <div className={styles.identity}>
        <div className={styles.avatar} aria-label={`${handle} avatar`}>{handle.charAt(0).toUpperCase()}</div>
        <div className={styles.stats}>
          <div className={styles.stat}><strong>{own && thesis ? 1 : 0}</strong>theses</div>
          <div className={styles.stat}><strong>0</strong>followers</div>
          <div className={styles.stat}><strong>0</strong>following</div>
        </div>
      </div>
      <div className={styles.bio}><strong>{own ? "Your profile" : handle}</strong><p>{own ? "Exploring markets, one thesis at a time." : "Exploring ideas and prediction markets on Conduence."}</p><Link href={own ? "/mobile/thesis" : "/mobile/explore"}>{own ? "View your thesis →" : "Explore the community →"}</Link></div>
      <div className={styles.actions}>
        {own ? <Link className={styles.action} href="/mobile/settings">Profile settings</Link> : <button className={`${styles.action} ${styles.primary}`} onClick={() => toggleFollow(handle)}>{isFollowing(handle) ? "Following" : "Follow"}</button>}
        <button className={styles.action} onClick={() => void share()}>Share profile</button>
      </div>
      {notice && <p className={styles.notice} role="status">{notice}</p>}
      <div className={styles.summary}><div><strong>$0.00</strong><span>Total PNL · real money only</span></div><Link className={styles.action} href="/mobile/positions">View positions</Link></div>
    </div>
    <div className={styles.tabs} role="tablist" aria-label="Profile content">{tabs.map(({ id, label, Icon }) => <button key={id} className={styles.tab} role="tab" aria-selected={tab === id} aria-label={label} onClick={() => setTab(id)}><Icon size={22} /></button>)}</div>
    {tab === "markets" && <div className={styles.grid}>{markets.map((market) => <Link className={styles.tile} href={`/mobile/markets/${market.conditionId}`} key={market.id}><span className={styles.tileLabel}>{market.category} · Mock</span><span className={styles.tileTitle}>{market.title}</span><span className={styles.tileLabel}>YES {Math.round(market.yesPrice * 100)}¢</span></Link>)}</div>}
    {tab === "baskets" && (baskets.length ? <div className={styles.grid}>{baskets.map((basket) => <Link className={styles.tile} key={basket.id} href={`/mobile/baskets/${basket.id}`}><span className={styles.tileLabel}>Basket · {basket.status}</span><span className={styles.tileTitle}>{basket.title}</span><span className={styles.tileLabel}>${basket.tvl} TVL</span></Link>)}</div> : <div className={styles.empty}>No baskets yet. {own && <Link href="/mobile/baskets/new">Create a basket</Link>}</div>)}
    {tab === "saved" && (saved.length ? <div className={styles.grid}>{saved.map((market) => <Link className={styles.tile} key={market.id} href={`/mobile/markets/${market.conditionId}`}><span className={styles.tileLabel}>Saved · {market.category}</span><span className={styles.tileTitle}>{market.title}</span><span className={styles.tileLabel}>YES {Math.round(market.yesPrice * 100)}¢</span></Link>)}</div> : <div className={styles.empty}>Saved markets will appear here.</div>)}
  </div>;
}
