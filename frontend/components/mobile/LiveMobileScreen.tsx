"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { apiJson, fetchAgents, fetchAgentState, fetchGraphs, fetchTriggerEvents, pauseAgent, resumeAgent } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { authHref } from "@/lib/auth-routes";
import type { Agent, AgentGraph, GraphNode, OrchestratorState, TriggerRawEvent } from "@/lib/types";
import styles from "./Screen.module.css";

function Title({ children }: { children: string }) {
  return <div className={styles.intro}><span className={styles.eyebrow}>Conduence</span><h1 className={styles.heading}>{children}</h1></div>;
}

function Item({ href, title, detail }: { href: string; title: string; detail?: string }) {
  return <Link href={href} className={`${styles.card} ${styles.row}`} style={{ color: "inherit", textDecoration: "none" }}><span><strong>{title}</strong>{detail && <span className={styles.muted} style={{ display: "block" }}>{detail}</span>}</span><span>→</span></Link>;
}

export function LiveMobileScreen({ path }: { path: string[] }) {
  const auth = useAuth();
  return <LiveMobileContent key={auth.session?.user.id || "anonymous"} path={path} />;
}

function LiveMobileContent({ path }: { path: string[] }) {
  const { ready, enabled, signedIn, session, displayName, email } = useAuth();
  const [agents, setAgents] = useState<Agent[]>([]);
  const [agentId, setAgentId] = useState("");
  const [state, setState] = useState<OrchestratorState | null>(null);
  const [graphs, setGraphs] = useState<AgentGraph[]>([]);
  const [nodeResult, setNodeResult] = useState<{ key: string; items: GraphNode[] } | null>(null);
  const [eventResult, setEventResult] = useState<{ key: string; items: TriggerRawEvent[] } | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [area, id, child] = path;
  const agent = agents.find((item) => item.agent_id === agentId);
  const eventKey = `${agentId}:${area}:${child || ""}`;
  const events = eventResult && eventResult.key === eventKey ? eventResult.items : [];
  const nodes = nodeResult && nodeResult.key === child ? nodeResult.items : [];

  useEffect(() => {
    if (!ready || (enabled && !signedIn)) return;
    let active = true;
    void fetchAgents().then((items) => {
      if (!active) return;
      setAgents(items);
      setAgentId((old) => items.some((item) => item.agent_id === old) ? old : items[0]?.agent_id || "");
      setError("");
      if (!items.length) setLoading(false);
    }).catch((err: unknown) => { if (active) { setError(err instanceof Error ? err.message : "Unable to load agents."); setLoading(false); } });
    return () => { active = false; };
  }, [ready, enabled, signedIn, session?.user.id, refresh]);

  useEffect(() => {
    if (!agentId || (enabled && !signedIn)) return;
    let active = true;
    void fetchAgentState(agentId).then((value) => { if (active) { setState(value); setError(""); setLoading(false); } }).catch((err: unknown) => { if (active) { setState(null); setError(err instanceof Error ? err.message : "Unable to load agent."); setLoading(false); } });
    return () => { active = false; };
  }, [agentId, enabled, signedIn, refresh]);

  useEffect(() => {
    if (!agentId || !(area === "notifications" || (area === "agent" && id === "triggers"))) return;
    let active = true;
    const triggers = (state?.triggers || []).filter((trigger) => !child || trigger.trigger_id === child);
    void Promise.all(triggers.map((trigger) => fetchTriggerEvents(trigger.trigger_id, { limit: 30 }))).then((pages) => {
      if (active) setEventResult({ key: eventKey, items: pages.flatMap((page) => page.events).sort((a, b) => (b.received_at || "").localeCompare(a.received_at || "")) });
    }).catch((err: unknown) => { if (active) setError(err instanceof Error ? err.message : "Unable to load events."); });
    return () => { active = false; };
  }, [area, id, child, agentId, state, eventKey]);

  useEffect(() => {
    if (!agentId || area !== "agent" || id !== "memory") return;
    let active = true;
    void fetchGraphs().then(({ graphs: all }) => {
      if (!active) return;
      const attached = new Set([agent?.graph_id, ...(agent?.graphs || []).map((graph) => graph.graph_id)].filter(Boolean));
      setGraphs(all.filter((graph) => attached.has(graph.graph_id)));
    }).catch((err: unknown) => { if (active) setError(err instanceof Error ? err.message : "Unable to load memories."); });
    return () => { active = false; };
  }, [agentId, agent, area, id]);

  useEffect(() => {
    if (area !== "agent" || id !== "memory" || !child) return;
    let active = true;
    void apiJson<{ nodes?: GraphNode[]; error?: string }>(`/api/graph?graph_id=${encodeURIComponent(child)}`).then(({ res, data }) => {
      if (!active) return;
      if (!res.ok || data?.error) throw new Error(data?.error || "Unable to load memory.");
      setNodeResult({ key: child, items: data?.nodes || [] });
    }).catch((err: unknown) => { if (active) setError(err instanceof Error ? err.message : "Unable to load memory."); });
    return () => { active = false; };
  }, [area, id, child]);

  const toggleAgent = useCallback(async () => {
    if (!agent || busy) return;
    setBusy(true); setError("");
    try {
      if (agent.status === "paused" || agent.trading_paused) await resumeAgent(agent.agent_id);
      else await pauseAgent(agent.agent_id);
      setRefresh((value) => value + 1);
    } catch (err) { setError(err instanceof Error ? err.message : "Unable to update agent."); }
    finally { setBusy(false); }
  }, [agent, busy]);

  if (!ready || (loading && !(enabled && !signedIn))) return <div className={styles.card} role="status">Loading…</div>;
  if (enabled && !signedIn) return <><Title>Sign in</Title><div className={styles.card}><p>Sign in to see your agent, positions and events.</p><Link className={styles.button} href={authHref("signin", `/mobile${path.length ? `/${path.join("/")}` : ""}`)}>Sign in</Link></div></>;
  const errorView = error && <div className={styles.card} role="alert"><p className={styles.error}>{error}</p><button className={styles.secondary} onClick={() => { setError(""); setRefresh((value) => value + 1); }}>Try again</button></div>;
  if (error && !state && !agents.length) return <><Title>Unable to load</Title>{errorView}</>;
  const selector = agents.length > 1 && <label className={styles.field}>Active agent<select value={agentId} onChange={(event) => { setState(null); setLoading(true); setAgentId(event.target.value); }}>{agents.map((item) => <option key={item.agent_id} value={item.agent_id}>{item.name || "Agent"}</option>)}</select></label>;
  if (area === "profile") return <><Title>Profile</Title>{errorView}<div className={styles.card}><h2>{displayName || "Your profile"}</h2><p>{email}</p></div><Item href="/mobile/positions" title="Positions" /><Item href="/mobile/agent" title="Your agent" /><Item href="/settings" title="Account settings" /></>;
  if (area === "explore" || area === "baskets") return <><Title>{area === "explore" ? "Explore" : "Baskets"}</Title><div className={styles.card}><p>{area === "explore" ? "Social discovery is not available yet." : "Vault-backed baskets are not available yet."}</p></div></>;
  if (area === "positions") {
    const positions = [...(state?.positions?.open || []), ...(state?.positions?.closed || [])];
    return <><Title>Positions</Title>{errorView}{selector}<p className={styles.muted}>Agent positions · {agent?.trading_mode || "mode unavailable"}</p>{positions.length ? positions.map((position, index) => <div className={styles.card} key={position.simulation?.position_id || `${position.condition_id}-${index}`}><h2>{position.title || "Market"}</h2><p>{position.simulation?.side || "Side unavailable"} · {position.simulation?.status || "Status unavailable"}</p><p className={styles.muted}>Stake {position.simulation?.stake_usd == null ? "unavailable" : `$${position.simulation.stake_usd.toFixed(2)}`} · Entry {position.simulation?.entry_price == null ? "unavailable" : `${Math.round(position.simulation.entry_price * 100)}¢`}</p></div>) : <div className={styles.card}>No positions to show.</div>}</>;
  }
  if (area === "notifications" || (area === "agent" && id === "triggers" && child)) return <><Title>{area === "notifications" ? "Event notifications" : "Trigger events"}</Title>{errorView}{selector}{!error && eventResult?.key !== eventKey && agentId ? <div className={styles.card} role="status">Loading events…</div> : events.length ? events.map((event) => <div className={styles.card} key={`${event.trigger_id}-${event.event_id}`}><h2>{event.headline || "Event"}</h2><p>{event.summary}</p><p className={styles.muted}>{event.source || ""} {event.received_at ? `· ${new Date(event.received_at).toLocaleString()}` : ""}</p></div>) : !error && <div className={styles.card}>No events to show.</div>}</>;
  if (area === "agent" && id === "triggers") return <><Title>Triggers</Title>{errorView}{selector}{state?.triggers?.length ? state.triggers.map((trigger) => <Item key={trigger.trigger_id} href={`/mobile/agent/triggers/${encodeURIComponent(trigger.trigger_id)}`} title={trigger.name || "Trigger"} detail={`${trigger.source_type || "Event source"} · ${trigger.enabled ? "Active" : "Inactive"}`} />) : <div className={styles.card}>No triggers attached to this agent.</div>}<Item href="/triggers" title="Manage triggers" /></>;
  if (area === "agent" && id === "memory") return <><Title>Agent memory</Title>{errorView}{selector}{child ? (!error && nodeResult?.key !== child ? <div className={styles.card} role="status">Loading memory…</div> : nodes.length ? nodes.map((node) => <div className={styles.card} key={node.id}><h2>{node.name || "Memory"}</h2><p>{node.summary}</p></div>) : !error && <div className={styles.card}>No memory entries to show.</div>) : (graphs.length ? graphs.map((graph) => <Item key={graph.graph_id} href={`/mobile/agent/memory/${encodeURIComponent(graph.graph_id)}`} title={graph.name || "Untitled memory"} detail={graph.description} />) : !error && <div className={styles.card}>No memories attached to this agent.</div>)}<Item href="/desk" title="Manage memories" /></>;
  if (area === "agent") return <><Title>Your agent</Title>{errorView}{selector}{agent ? <div className={styles.card}><div className={styles.row}><h2>{agent.name || "Agent"}</h2><button disabled={busy} className={styles.secondary} onClick={() => void toggleAgent()}>{agent.status === "paused" || agent.trading_paused ? "Resume" : "Pause"}</button></div><p>{agent.status || "Status unavailable"} · {agent.trading_mode || "Mode unavailable"}</p>{state?.thesis && <p>{state.thesis}</p>}</div> : <div className={styles.card}>No agent yet. Create one on the web workspace.</div>}<Item href="/mobile/agent/triggers" title="Triggers" /><Item href="/mobile/agent/memory" title="Memory" /><Item href="/agents" title="Configure agent" /></>;
  if (area) return <><Title>Not available yet</Title><div className={styles.card}>This mobile workflow is not connected yet.</div><Item href="/mobile" title="Home" /></>;
  return <><Title>Home</Title>{errorView}{selector}<div className={styles.card}><h2>Recommendations</h2><p>The mobile recommendation and approval flow is not available yet.</p><p className={styles.muted}>Existing agents can open positions automatically; pausing an agent stops its work.</p></div><Item href="/mobile/agent" title={agent?.name || "Your agent"} detail={state?.thesis || "View configuration and thesis"} /><Item href="/mobile/agent/triggers" title="Triggers" detail="Events received by your agent" /><Item href="/mobile/agent/memory" title="Memory" /><Item href="/mobile/positions" title="Positions" /></>;
}
