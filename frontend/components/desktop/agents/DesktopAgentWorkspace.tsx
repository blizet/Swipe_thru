"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { fetchAgent } from "@/lib/api";
import {
  peekAgent,
  readAgent,
  setAgentsCacheScope,
  writeAgent,
} from "@/lib/agents/agentsCache";
import { useAuth } from "@/lib/auth";
import type { Agent } from "@/lib/types";
import { AgentChatPlaceholder } from "@/components/desktop/agents/AgentChatPlaceholder";
import { ChatWorkspace } from "@/components/desktop/ChatWorkspace";
import {
  AgentTradingPanel,
  type AgentWorkspaceView,
} from "@/components/desktop/agents/AgentTradingPanel";
import { Button } from "@/components/ui/button";

/** Narrower than Desk's 73% default — Overview/Markets need the room. Its own
 *  storage key and floor, or Desk's stored 73–88% leaks in and the panel is
 *  squeezed to a sliver the moment you've dragged Desk's splitter once. */
const AGENT_CHAT_PCT = 38;
const AGENT_MIN_CHAT_PCT = 24;
const AGENT_SPLIT_KEY = "conduence_agent_chat_split_pct_v1";

export function DesktopAgentWorkspace({ agentId }: { agentId: string }) {
  const router = useRouter();
  const { ready, enabled, signedIn, session } = useAuth();
  const cacheScope = session?.user?.id || "anon";
  const [agent, setAgent] = useState<Agent | null>(null);
  const [loadingAgent, setLoadingAgent] = useState(true);
  const [agentError, setAgentError] = useState<string | null>(null);
  const [workspaceView, setWorkspaceView] =
    useState<AgentWorkspaceView>("overview");
  const [overviewExpanded, setOverviewExpanded] = useState(false);

  useEffect(() => {
    if (!ready) return;
    if (enabled && !signedIn) {
      setAgent(null);
      setAgentError("Sign in to view this agent.");
      setLoadingAgent(false);
      return;
    }
    if (!agentId) {
      setAgent(null);
      setAgentError("Agent not found.");
      setLoadingAgent(false);
      return;
    }

    let cancelled = false;
    setAgentError(null);
    setAgentsCacheScope(cacheScope);

    const warm = peekAgent(agentId);
    if (warm) {
      setAgent(warm);
      setLoadingAgent(false);
    } else {
      setLoadingAgent(true);
    }

    (async () => {
      if (!warm) {
        const cached = await readAgent(agentId);
        if (cancelled) return;
        if (cached) {
          setAgent(cached);
          setLoadingAgent(false);
        }
      }
      try {
        const found = await fetchAgent(agentId);
        if (cancelled) return;
        setAgent(found);
        void writeAgent(found);
      } catch (err) {
        if (!cancelled && !peekAgent(agentId)) {
          setAgent(null);
          setAgentError(
            err instanceof Error ? err.message : "Failed to load agent",
          );
        }
      } finally {
        if (!cancelled) setLoadingAgent(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [agentId, ready, enabled, signedIn, cacheScope]);

  if (loadingAgent) {
    return (
      <div className="box-border flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-[var(--bg)] py-0 pr-0 pl-3">
        <section className="flex h-full min-h-0 flex-1 items-center justify-center rounded-l-[2rem] rounded-r-none border border-r-0 border-black/15 bg-white">
          <p className="text-sm text-muted-foreground">Loading agent…</p>
        </section>
      </div>
    );
  }

  if (!agent) {
    return (
      <div className="box-border flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-[var(--bg)] py-0 pr-0 pl-3">
        <section className="flex h-full min-h-0 flex-1 flex-col items-center justify-center gap-3 rounded-l-[2rem] rounded-r-none border border-r-0 border-black/15 bg-white px-6 text-center">
          <p className="text-sm font-medium">
            {agentError || "Agent not found"}
          </p>
          <Button asChild variant="outline" size="sm">
            <Link href="/agents">Back to agents</Link>
          </Button>
        </section>
      </div>
    );
  }

  // Flush top / bottom / right to the viewport; only a left gutter toward
  // the sidebar so the workspace box reads continuous on three sides.
  return (
    <div className="box-border flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-[var(--bg)] py-0 pr-0 pl-3">
      <ChatWorkspace
        rightPanelLabel="Overview, Markets & Editor"
        defaultChatPct={AGENT_CHAT_PCT}
        splitStorageKey={AGENT_SPLIT_KEY}
        minChatPct={AGENT_MIN_CHAT_PCT}
        hideSplitterLine
        agentsChrome
        rightPanelExpanded={overviewExpanded}
        rightPanel={
          <AgentTradingPanel
            agentId={agentId}
            agentTriggers={agent.enabled_triggers || []}
            agentMemory={[
              ...new Set(
                [
                  agent.graph_id,
                  ...(agent.graphs || []).map((graph) => graph.graph_id),
                ].filter((graphId): graphId is string => Boolean(graphId)),
              ),
            ]}
            workspaceView={workspaceView}
            onWorkspaceViewChange={setWorkspaceView}
            panelExpanded={overviewExpanded}
            onTogglePanelExpand={() => setOverviewExpanded((v) => !v)}
            onAgentSaved={(updated) => {
              setAgent(updated);
              void writeAgent(updated);
            }}
            onAgentDeleted={() => {
              router.push("/agents");
            }}
          />
        }
      >
        <AgentChatPlaceholder />
      </ChatWorkspace>
    </div>
  );
}
