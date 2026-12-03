"use client";

import { useCallback, useEffect, useState, useSyncExternalStore } from "react";
import { subscribe, getSnapshot, getServerSnapshot } from "./mock/source";
import { useMobileDataSource } from "./provider";
import type { MarketRecommendationCard } from "./types";

/** Load the feed and refresh it after session mutations. */
export function useFeed() {
  const revision = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  const source = useMobileDataSource();
  const [data, setData] = useState<MarketRecommendationCard[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refreshCount, setRefreshCount] = useState(0);
  const refresh = useCallback(() => setRefreshCount((value) => value + 1), []);
  useEffect(() => {
    let active = true;
    const scenario = new URLSearchParams(window.location.search).get("mock");
    const timer = window.setTimeout(() => {
      if (!active) return;
      if (scenario === "error") { setError("Unable to load your feed."); setLoading(false); return; }
      if (scenario === "empty") { setData([]); setError(null); setLoading(false); return; }
      void source.getFeed().then((cards) => {
        if (active) { setData(cards); setError(null); setLoading(false); }
      }).catch(() => { if (active) { setError("Unable to load your feed."); setLoading(false); } });
    }, scenario === "slow" ? 5000 : 0);
    return () => { active = false; window.clearTimeout(timer); };
  }, [revision, refreshCount, source]);
  return { data, loading, error, refresh };
}
