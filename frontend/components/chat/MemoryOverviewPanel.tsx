"use client";

import { useEffect, useMemo, useState } from "react";
import {
  applyMutatedSessionGraph,
  fetchSessionGraph,
  hydrateSessionGraphFromCache,
  subscribeSessionGraphRefreshed,
  type SessionGraph,
} from "@/lib/chat/sessionGraph";
import type { GraphMutationPayload } from "@/lib/api";
import { MemoryDirectory } from "@/components/chat/MemoryDirectory";

type MemoryOverviewPanelProps = {
  graphId: string;
  onClosePanel?: () => void;
};

export function MemoryOverviewPanel({
  graphId,
  onClosePanel,
}: MemoryOverviewPanelProps) {
  // ChatWorkspace mounts this with `key={activeGraphId}`, so a graph switch
  // always remounts (fresh state) rather than re-running this effect in place.
  const [sessionGraph, setSessionGraph] = useState<SessionGraph | null>(null);
  const [loading, setLoading] = useState(() => Boolean(graphId));

  useEffect(() => {
    if (!graphId) return;
    let cancelled = false;

    (async () => {
      const cached = await hydrateSessionGraphFromCache(graphId);
      if (cancelled) return;
      if (cached) {
        setSessionGraph(cached);
        setLoading(false);
      }
      const fresh = await fetchSessionGraph(graphId);
      if (cancelled || !fresh) {
        if (!cancelled) setLoading(false);
        return;
      }
      setSessionGraph(fresh);
      setLoading(false);
    })();

    return () => {
      cancelled = true;
    };
  }, [graphId]);

  useEffect(() => {
    return subscribeSessionGraphRefreshed((refreshedGraphId) => {
      if (refreshedGraphId && refreshedGraphId !== graphId) return;
      void hydrateSessionGraphFromCache(graphId).then((next) => {
        if (next) setSessionGraph(next);
      });
    });
  }, [graphId]);

  const nodes = useMemo(() => sessionGraph?.nodes || [], [sessionGraph]);
  const edges = useMemo(() => sessionGraph?.edges || [], [sessionGraph]);

  function handleMutated(graph: GraphMutationPayload) {
    setSessionGraph(applyMutatedSessionGraph(graph, graphId));
  }

  if (loading && !sessionGraph) {
    return (
      <div className="flex h-full items-center justify-center px-8 text-center text-sm text-muted-foreground">
        Loading memory…
      </div>
    );
  }

  return (
    <div className="flex h-full min-w-0 min-h-0 flex-col bg-[var(--bg)] p-1.5">
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-2xl border border-black/10 bg-[var(--bg)]">
        <MemoryDirectory
          graphId={graphId}
          nodes={nodes}
          edges={edges}
          onMutated={handleMutated}
          onClosePanel={onClosePanel}
        />
      </div>
    </div>
  );
}

export default MemoryOverviewPanel;
