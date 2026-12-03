"use client";

import Link from "next/link";
import { useCallback, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { BookOpen, Layers3, Search, TrendingUp, Users } from "lucide-react";
import { getMarkets, getSnapshot, getServerSnapshot, subscribe } from "@/lib/mobile/mock/source";
import { getSocialDiscovery, type SocialItem } from "@/lib/mobile/mock/social";
import { SocialReview } from "./SocialReview";
import styles from "./ExploreScreen.module.css";

type Post = { id: string; author: string; title: string; summary: string };
type ExploreScreenProps = { posts: Post[] };
type Category = "All" | "Positions" | "Theses" | "Markets" | "Remixes" | "Challenges" | "Baskets";
type Tile = { id: string; kind: "Thesis" | "Market" | "Basket" | "Position"; title: string; detail: string; href?: string; search: string; chart?: number[]; social?: SocialItem };

const categories: Category[] = ["All", "Positions", "Theses", "Markets", "Remixes", "Challenges", "Baskets"];

export function ExploreScreen({ posts }: ExploreScreenProps) {
  const revision = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState<Category>("All");
  const [selected, setSelected] = useState<{ item: SocialItem; initialStep: "source" | "memory" } | null>(null);
  const swipeStart = useRef<number | null>(null);
  const suppressClickUntil = useRef(0);
  const closeReview = useCallback(() => setSelected(null), []);
  const tiles = useMemo(() => {
    const theses: Tile[] = posts.map((post) => ({ id: "post-" + post.id, kind: "Thesis", title: post.title, detail: "@" + post.author, href: "/mobile/theses/" + post.id, search: post.title + " " + post.author + " " + post.summary }));
    const markets: Tile[] = getMarkets().map((market) => ({ id: market.id, kind: "Market", title: market.title, detail: "YES " + Math.round(market.yesPrice * 100) + "¢ · " + market.category, href: "/mobile/markets/" + market.conditionId, search: market.title + " " + market.category, chart: market.priceHistory.map((point) => point[1]) }));
    const social: Tile[] = getSocialDiscovery().map((item) => item.kind === "position" ? {
      id: item.id, kind: "Position", title: item.title,
      detail: "@" + item.owner + " · " + item.side + " " + Math.round(item.entryPrice * 100) + "¢ → " + Math.round(item.currentPrice * 100) + "¢ · PNL snapshot " + (item.pnlUsd === null ? "not shared" : (item.pnlUsd >= 0 ? "+$" : "−$") + Math.abs(item.pnlUsd)),
      search: item.title + " " + item.owner, social: item,
    } : { id: item.id, kind: "Basket", title: item.title, detail: "@" + item.owner + " · View and analyze", search: item.title + " " + item.owner, social: item });
    const socialPositions = social.filter((tile) => tile.kind === "Position");
    const baskets = social.filter((tile) => tile.kind === "Basket");
    const all = social.flatMap((item, index) => [item, ...(theses[index] ? [theses[index]] : []), ...(markets[index] ? [markets[index]] : [])]).concat(markets.slice(social.length));
    const allowed = category === "All" ? all : category === "Positions" ? socialPositions : category === "Theses" ? theses : category === "Markets" ? markets : category === "Baskets" ? baskets : [];
    const query = search.trim().toLowerCase();
    return allowed.filter((tile) => tile.search.toLowerCase().includes(query));
    // The source revision refreshes visibility and new basket snapshots.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [category, posts, search, revision]);
  function tileContent(tile: Tile) {
    return <><div className={styles.tileHeader}><span className={styles.kind}>{tile.kind} · Mock</span>{tile.kind === "Thesis" ? <BookOpen size={15} aria-hidden="true" /> : tile.kind === "Basket" ? <Layers3 size={15} aria-hidden="true" /> : tile.kind === "Position" ? <Users size={15} aria-hidden="true" /> : <TrendingUp size={15} aria-hidden="true" />}</div><span className={styles.title}>{tile.title}</span>{tile.chart && <svg className={styles.chart} viewBox="0 0 150 40" preserveAspectRatio="none" aria-hidden="true"><polyline points={tile.chart.map((value, index) => (index * 10) + "," + (40 - value * 40)).join(" ")} /></svg>}<div className={styles.tileFooter}><span>{tile.detail}</span><span aria-hidden="true">↗</span></div></>;
  }
  return <section className={styles.page} aria-label="Explore">
    <div className={styles.searchWrap}><label className={styles.search}><Search size={20} aria-hidden="true" /><input type="search" placeholder="Search" aria-label="Search discoveries" value={search} onChange={(event) => setSearch(event.target.value)} /></label></div>
    <div className={styles.filters} aria-label="Filter discoveries">{categories.map((item) => <button className={styles.filter} key={item} aria-pressed={category === item} onClick={() => setCategory(item)}>{item}</button>)}</div>
    {tiles.length ? <div className={styles.grid}>{tiles.map((tile) => tile.social ? <button type="button" className={styles.tile + " " + styles.tileButton} key={tile.id} onClick={() => { if (Date.now() >= suppressClickUntil.current && tile.social) setSelected({ item: tile.social, initialStep: "source" }); }} onPointerDown={(event) => { swipeStart.current = event.clientX; }} onPointerUp={(event) => { if (swipeStart.current !== null && event.clientX - swipeStart.current > 80 && tile.social) { suppressClickUntil.current = Date.now() + 500; setSelected({ item: tile.social, initialStep: "memory" }); } swipeStart.current = null; }} onPointerCancel={() => { swipeStart.current = null; }}>{tileContent(tile)}</button> : <Link className={styles.tile} href={tile.href ?? "/mobile/explore"} key={tile.id}>{tileContent(tile)}</Link>)}</div> : <div className={styles.empty}>{search ? "No results match your search." : "No " + category.toLowerCase() + " to show yet."}</div>}
    {selected && <SocialReview item={selected.item} initialStep={selected.initialStep} onClose={closeReview} />}
  </section>;
}
