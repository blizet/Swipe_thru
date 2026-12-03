"use client";

import { useParams } from "next/navigation";
import { DesktopAgentWorkspace } from "@/components/desktop/agents/DesktopAgentWorkspace";

export default function AgentDetailPage() {
  const params = useParams<{ id: string }>();
  const id = typeof params.id === "string" ? params.id : "";
  // key remounts chat + workspace state when switching agents in the sidebar
  // so transcripts / selectedGraphId cannot leak across agents.
  return <DesktopAgentWorkspace key={id} agentId={id} />;
}
