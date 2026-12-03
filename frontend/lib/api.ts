/** API base URL. Empty string = same-origin (Next.js rewrites to FastAPI in dev). */
import {
  invalidateAgent,
  writeAgent,
  writeAgentOpenMarkets,
  writeAgentState,
} from "@/lib/agents/agentsCache";
import type {
  Agent,
  AgentDeploySchema,
  AgentGraph,
  AgentTrigger,
  EvidenceItem,
  GraphEdge,
  GraphNode,
  OpenMarketsByAgent,
  OrchestratorDecision,
  OrchestratorRun,
  OrchestratorState,
  TriggerFormSchema,
  TriggerRawEvent,
  TreasuryPortfolio,
  UserWallet,
} from "@/lib/types";

export function apiBase(): string {
  return (process.env.NEXT_PUBLIC_API_BASE_URL || "").replace(/\/$/, "");
}

export function apiUrl(path: string): string {
  const p = path.startsWith("/") ? path : `/${path}`;
  return `${apiBase()}${p}`;
}

export type TokenGetter = () => string | null | Promise<string | null>;

let tokenGetter: TokenGetter | null = null;

export function setApiTokenGetter(getter: TokenGetter | null) {
  tokenGetter = getter;
}

/** Current auth token, for callers (e.g. the SSE client) that can't go through apiFetch. */
export async function getApiToken(): Promise<string | null> {
  return tokenGetter ? await tokenGetter() : null;
}

export async function apiFetch(
  path: string,
  init: RequestInit = {},
): Promise<Response> {
  const headers = new Headers(init.headers || {});
  const token = tokenGetter ? await tokenGetter() : null;
  if (token && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  if (
    init.body &&
    !headers.has("Content-Type") &&
    !(init.body instanceof FormData)
  ) {
    headers.set("Content-Type", "application/json");
  }
  const res = await fetch(apiUrl(path), {
    ...init,
    headers,
    // Agent/library catalogs must not stick in the HTTP cache across refreshes.
    cache: init.cache ?? "no-store",
  });
  return res;
}

export async function readJson<T = unknown>(res: Response): Promise<T | null> {
  try {
    return (await res.json()) as T;
  } catch {
    return null;
  }
}

export async function apiJson<T = unknown>(
  path: string,
  init: RequestInit = {},
): Promise<{ res: Response; data: T | null }> {
  const res = await apiFetch(path, init);
  const data = await readJson<T>(res);
  return { res, data };
}

/** Waits between polls while the control plane prepares a stored market row. */
const STORED_ROW_DELAYS_MS = [1500, 2500, 4000, 6000, 8000, 10000, 12000];

/**
 * GET a route that serves stored market data. While it answers
 * `202 {"pending": true}` the control plane is still fetching that row, so wait
 * and ask again. `null` when it is still pending after the last wait, or when
 * `isCurrent` says the caller no longer wants the answer.
 */
export async function apiJsonWhenStored<T = unknown>(
  path: string,
  isCurrent: () => boolean = () => true,
): Promise<{ res: Response; data: T | null } | null> {
  for (let attempt = 0; ; attempt += 1) {
    const result = await apiJson<T & { pending?: boolean }>(path);
    if (!isCurrent()) return null;
    if (!result.data?.pending) return result;
    const delay = STORED_ROW_DELAYS_MS[attempt];
    if (delay == null) return null;
    await new Promise((resolve) => setTimeout(resolve, delay));
    if (!isCurrent()) return null;
  }
}

export type CpWalletStatus = {
  available_cp: number;
  available_millicp: number;
  reserved_millicp: number;
  lifetime_granted_cp: number;
  lifetime_granted_millicp: number;
  lifetime_spent_cp: number;
  lifetime_spent_millicp: number;
  floor_cp: number;
  warning: string;
  estimated_active_seconds_remaining: number;
  enforced: boolean;
  topup_usd: number;
  topup_cp: number;
  min_topup_usd?: number;
  max_topup_usd?: number;
  cp_per_usd?: number;
  onboarding_cp: number;
  paused_low_cp_agents: number;
  active_agents: number;
  rate_card_version: string;
  cp_needed_for_floor?: number;
};

export type BillingStatus = CpWalletStatus;

export type CpLedgerEntry = {
  entry_id?: string;
  created_at?: string;
  agent_id?: string;
  surface?: string;
  meter_key?: string;
  direction?: string;
  units?: Record<string, unknown>;
  cp: number;
  millicp: number;
  balance_after_cp: number;
  rate_card_version?: string;
  breakdown?: {
    category?: string;
    provider?: string;
    run_id?: string;
    pass_no?: number;
    stage?: string;
    tool_call_id?: string;
    tool_name?: string;
    pricing_status?: string;
    price_source?: string;
    raw_usd?: number;
    raw_cp?: number;
    microcp?: number;
    measurement_scope?: string;
    allocation_method?: string;
  };
};

/** Server-side spend bucket. Exhaustive, so the segments sum to the total. */
export type CpUsageService =
  "tokens" | "tools" | "events" | "sandbox" | "other";

export type CpUsageSummary = {
  services: { service: CpUsageService; cp: number; millicp: number }[];
  total_cp: number;
  total_millicp: number;
  /** All-time count of CP movements, not the loaded page. */
  entry_count: number;
  rate_card_version?: string;
};

export type CpPayment = {
  payment_id?: string;
  status?: string;
  created_at?: string;
  amount_cents: number;
  currency: string;
  cp: number;
  millicp: number;
  reference?: string;
  receipt_url?: string;
  label?: string;
};

export async function fetchBillingStatus(): Promise<CpWalletStatus> {
  const { res, data } = await apiJson<CpWalletStatus & { error?: string }>(
    "/api/billing/status",
  );
  if (!res.ok || !data) {
    throw new Error(
      data?.error || `Failed to load billing status (${res.status})`,
    );
  }
  return data;
}

export async function fetchCpUsage(params?: {
  limit?: number;
  offset?: number;
}): Promise<{ entries: CpLedgerEntry[]; limit: number; offset: number }> {
  const search = new URLSearchParams();
  if (params?.limit != null) search.set("limit", String(params.limit));
  if (params?.offset != null) search.set("offset", String(params.offset));
  const suffix = search.toString() ? `?${search.toString()}` : "";
  const { res, data } = await apiJson<{
    entries?: CpLedgerEntry[];
    limit?: number;
    offset?: number;
    error?: string;
  }>(`/api/billing/usage${suffix}`);
  if (!res.ok || !data) {
    throw new Error(data?.error || `Failed to load CP usage (${res.status})`);
  }
  return {
    entries: data.entries || [],
    limit: data.limit ?? 50,
    offset: data.offset ?? 0,
  };
}

/** All-time CP per service. Unpaginated: the donut needs totals, not a page. */
export async function fetchCpUsageSummary(): Promise<CpUsageSummary> {
  const { res, data } = await apiJson<CpUsageSummary & { error?: string }>(
    "/api/billing/usage/summary",
  );
  if (!res.ok || !data) {
    throw new Error(
      data?.error || `Failed to load CP usage summary (${res.status})`,
    );
  }
  return {
    services: data.services || [],
    total_cp: data.total_cp ?? 0,
    total_millicp: data.total_millicp ?? 0,
    entry_count: data.entry_count ?? 0,
    rate_card_version: data.rate_card_version,
  };
}

export async function fetchCpPayments(params?: {
  limit?: number;
  offset?: number;
}): Promise<{ payments: CpPayment[]; limit: number; offset: number }> {
  const search = new URLSearchParams();
  if (params?.limit != null) search.set("limit", String(params.limit));
  if (params?.offset != null) search.set("offset", String(params.offset));
  const suffix = search.toString() ? `?${search.toString()}` : "";
  const { res, data } = await apiJson<{
    payments?: CpPayment[];
    limit?: number;
    offset?: number;
    error?: string;
  }>(`/api/billing/payments${suffix}`);
  if (!res.ok || !data) {
    throw new Error(
      data?.error || `Failed to load payment history (${res.status})`,
    );
  }
  return {
    payments: data.payments || [],
    limit: data.limit ?? 50,
    offset: data.offset ?? 0,
  };
}

export async function startCheckout(params?: {
  amountUsd?: number;
}): Promise<void> {
  const amountUsd = params?.amountUsd;
  const { res, data } = await apiJson<{
    checkout_url?: string;
    error?: string;
  }>("/api/billing/checkout-session", {
    method: "POST",
    body: JSON.stringify(amountUsd != null ? { amount_usd: amountUsd } : {}),
  });
  if (!res.ok || !data?.checkout_url) {
    throw new Error(data?.error || `Failed to start checkout (${res.status})`);
  }
  window.location.href = data.checkout_url;
}

export const startTopupCheckout = startCheckout;

export async function fetchAgents(): Promise<Agent[]> {
  const { res, data } = await apiJson<{ agents?: Agent[]; error?: string }>(
    "/api/agents",
  );
  if (!res.ok) {
    throw new Error(data?.error || `Failed to load agents (${res.status})`);
  }
  return Array.isArray(data?.agents) ? data.agents : [];
}

export async function fetchAgentSchema(): Promise<AgentDeploySchema> {
  const { res, data } = await apiJson<AgentDeploySchema & { error?: string }>(
    "/api/agents/schema",
  );
  if (!res.ok) {
    throw new Error(
      (data as { error?: string } | null)?.error ||
        `Failed to load agent schema (${res.status})`,
    );
  }
  return data || { fields: [], catalog: { tools: [] } };
}

export async function createAgent(
  payload: Record<string, unknown>,
): Promise<{ agent: Agent; reply?: string; action?: string }> {
  const { res, data } = await apiJson<{
    agent?: Agent;
    reply?: string;
    error?: string;
    action?: string;
    wallet?: WalletFundingSnapshot;
  }>("/api/agents", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (
    res.status === 402 &&
    (data?.action === "cp_topup_required" ||
      data?.action === "subscription_required")
  ) {
    throw new CpTopupRequiredError(
      data.error || "At least 10 CP is required to create agents.",
    );
  }
  throwWalletFundingError(data);
  if (!res.ok) {
    const detail =
      data?.error ||
      (data?.action === "agent_provisioning_failed"
        ? "Agent saved but sandbox provisioning failed"
        : `Failed to create agent (${res.status})`);
    throw new Error(detail);
  }
  if (!data?.agent) {
    throw new Error(data?.error || `Failed to create agent (${res.status})`);
  }
  void writeAgent(data.agent);
  return { agent: data.agent, reply: data.reply, action: data.action };
}

/** Thrown when account CP is below the agent floor. */
export class CpTopupRequiredError extends Error {
  action = "cp_topup_required" as const;

  constructor(message: string) {
    super(message);
    this.name = "CpTopupRequiredError";
  }
}

/** @deprecated Use CpTopupRequiredError */
export class SubscriptionRequiredError extends CpTopupRequiredError {
  constructor(message: string) {
    super(message);
    this.name = "SubscriptionRequiredError";
  }
}

/** Wallet numbers the server attached to a top-up refusal. */
export type WalletFundingSnapshot = {
  pusd_balance: string;
  allocated_usd: number;
  live_agents: number;
  unallocated_usd: number;
  requested_usd: number;
};

/** Thrown when a live boundary is crossed with no trading wallet yet. */
export class WalletRequiredError extends Error {
  action = "wallet_required" as const;

  constructor(message: string) {
    super(message);
    this.name = "WalletRequiredError";
  }
}

/** Thrown when the wallet's free money is smaller than the requested allocation. */
export class WalletTopupRequiredError extends Error {
  action = "wallet_topup_required" as const;
  wallet?: WalletFundingSnapshot;

  constructor(message: string, wallet?: WalletFundingSnapshot) {
    super(message);
    this.name = "WalletTopupRequiredError";
    this.wallet = wallet;
  }
}

/** Thrown when the on-chain balance could not be verified (fail closed). */
export class WalletBalanceUnverifiedError extends Error {
  action = "wallet_balance_unverified" as const;

  constructor(message: string) {
    super(message);
    this.name = "WalletBalanceUnverifiedError";
  }
}

/**
 * Map the wallet action codes onto typed errors; leaves any other response
 * untouched. Lives at every live boundary (create and mode-switch PATCH).
 */
function throwWalletFundingError(
  data: {
    error?: string;
    action?: string;
    wallet?: WalletFundingSnapshot;
  } | null,
): void {
  switch (data?.action) {
    case "wallet_required":
      throw new WalletRequiredError(
        data.error || "Create your trading wallet before going live.",
      );
    case "wallet_topup_required":
      throw new WalletTopupRequiredError(
        data.error || "Top up your trading wallet before going live.",
        data.wallet,
      );
    case "wallet_balance_unverified":
      throw new WalletBalanceUnverifiedError(
        data.error ||
          "Could not verify your wallet balance. Retry in a moment.",
      );
    default:
      break;
  }
}

export async function fetchAgent(agentId: string): Promise<Agent> {
  const { res, data } = await apiJson<{ agent?: Agent; error?: string }>(
    `/api/agents/${encodeURIComponent(agentId)}`,
  );
  if (!res.ok || !data?.agent) {
    throw new Error(data?.error || `Failed to load agent (${res.status})`);
  }
  void writeAgent(data.agent);
  return data.agent;
}

export class TradingModeConfirmError extends Error {
  action = "agent_trading_mode_confirm" as const;
  reply: string;
  agent?: Agent;

  constructor(reply: string, agent?: Agent) {
    super(reply || "Confirm switching this agent to live trading.");
    this.name = "TradingModeConfirmError";
    this.reply = reply || "Confirm switching this agent to live trading.";
    this.agent = agent;
  }
}

export async function updateAgent(
  agentId: string,
  payload: Record<string, unknown>,
): Promise<Agent> {
  const { res, data } = await apiJson<{
    agent?: Agent;
    agents?: Agent[];
    error?: string;
    action?: string;
    reply?: string;
  }>(`/api/agents/${encodeURIComponent(agentId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
  if (res.status === 409 && data?.action === "agent_trading_mode_confirm") {
    const agent =
      data.agent || (Array.isArray(data.agents) ? data.agents[0] : undefined);
    throw new TradingModeConfirmError(
      data.reply || "Confirm switching this agent to live trading.",
      agent,
    );
  }
  if (!res.ok || !data?.agent) {
    throw new Error(
      data?.error || data?.reply || `Failed to update agent (${res.status})`,
    );
  }
  void writeAgent(data.agent);
  return data.agent;
}

async function setAgentLifecycle(
  agentId: string,
  action: "pause" | "resume",
): Promise<Agent> {
  const { res, data } = await apiJson<{ agent?: Agent; error?: string }>(
    `/api/agents/${encodeURIComponent(agentId)}/${action}`,
    { method: "POST" },
  );
  if (!res.ok || !data?.agent) {
    throw new Error(data?.error || `Failed to ${action} agent (${res.status})`);
  }
  void writeAgent(data.agent);
  return data.agent;
}

export function pauseAgent(agentId: string): Promise<Agent> {
  return setAgentLifecycle(agentId, "pause");
}

export function resumeAgent(agentId: string): Promise<Agent> {
  return setAgentLifecycle(agentId, "resume");
}

export async function deleteAgent(agentId: string): Promise<void> {
  const { res, data } = await apiJson<{ error?: string }>(
    `/api/agents/${encodeURIComponent(agentId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) {
    throw new Error(data?.error || `Failed to delete agent (${res.status})`);
  }
  void invalidateAgent(agentId);
}

export async function redeployAgent(agentId: string): Promise<Agent> {
  const { res, data } = await apiJson<{ agent?: Agent; error?: string }>(
    `/api/agents/${encodeURIComponent(agentId)}/redeploy`,
    { method: "POST" },
  );
  if (!res.ok || !data?.agent) {
    throw new Error(data?.error || `Failed to redeploy agent (${res.status})`);
  }
  void writeAgent(data.agent);
  return data.agent;
}

export async function patchAgentTradingMode(
  agentId: string,
  tradingMode: string,
  confirmed = true,
  extras?: { tradingPaused?: boolean },
): Promise<Agent[]> {
  const { res, data } = await apiJson<{
    agents?: Agent[];
    agent?: Agent;
    error?: string;
    action?: string;
    reply?: string;
    wallet?: WalletFundingSnapshot;
  }>(`/api/agents/${encodeURIComponent(agentId)}`, {
    method: "PATCH",
    body: JSON.stringify({
      trading_mode: tradingMode,
      confirmed,
      ...(extras?.tradingPaused !== undefined
        ? { trading_paused: extras.tradingPaused }
        : {}),
    }),
  });
  if (res.status === 409 && data?.action === "agent_trading_mode_confirm") {
    const agent =
      data.agent || (Array.isArray(data.agents) ? data.agents[0] : undefined);
    throw new TradingModeConfirmError(
      data.reply || "Confirm switching this agent to live trading.",
      agent,
    );
  }
  throwWalletFundingError(data);
  if (!res.ok) {
    throw new Error(
      data?.error || data?.reply || `Failed to update agent (${res.status})`,
    );
  }
  const agents =
    Array.isArray(data?.agents) && data.agents.length
      ? data.agents
      : data?.agent
        ? [data.agent]
        : [];
  for (const agent of agents) {
    void writeAgent(agent);
  }
  return agents;
}

export async function fetchTriggers(): Promise<AgentTrigger[]> {
  const { res, data } = await apiJson<{
    triggers?: AgentTrigger[];
    error?: string;
  }>("/api/triggers");
  if (!res.ok) {
    throw new Error(data?.error || `Failed to load triggers (${res.status})`);
  }
  return Array.isArray(data?.triggers) ? data.triggers : [];
}

export async function fetchGraphs(): Promise<{
  graphs: AgentGraph[];
  activeGraphId: string | null;
}> {
  const { res, data } = await apiJson<{
    graphs?: AgentGraph[];
    active_graph_id?: string | null;
    error?: string;
  }>("/api/graphs");
  if (!res.ok) {
    throw new Error(data?.error || `Failed to load graphs (${res.status})`);
  }
  return {
    graphs: Array.isArray(data?.graphs) ? data.graphs : [],
    activeGraphId: data?.active_graph_id ? String(data.active_graph_id) : null,
  };
}

export async function createGraph(payload: {
  name: string;
  description?: string;
}): Promise<{ graph: AgentGraph }> {
  const { res, data } = await apiJson<{
    graph?: AgentGraph;
    error?: string;
  }>("/api/graphs", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (!res.ok || !data?.graph) {
    throw new Error(data?.error || `Failed to create graph (${res.status})`);
  }
  return { graph: data.graph };
}

export async function setActiveGraph(
  graphId: string,
): Promise<{ graph: AgentGraph; activeGraphId: string }> {
  const { res, data } = await apiJson<{
    graph?: AgentGraph;
    active_graph_id?: string;
    error?: string;
  }>("/api/graphs/active", {
    method: "PUT",
    body: JSON.stringify({ graph_id: graphId }),
  });
  if (!res.ok || !data?.graph) {
    throw new Error(
      data?.error || `Failed to set active graph (${res.status})`,
    );
  }
  return {
    graph: data.graph,
    activeGraphId: String(data.active_graph_id || data.graph.graph_id),
  };
}

export async function fetchGraph(graphId: string): Promise<AgentGraph> {
  const { res, data } = await apiJson<{
    graph?: AgentGraph;
    error?: string;
  }>(`/api/graphs/${encodeURIComponent(graphId)}`);
  if (!res.ok || !data?.graph) {
    throw new Error(data?.error || `Failed to load graph (${res.status})`);
  }
  return data.graph;
}

export async function fetchTriggerSchema(): Promise<TriggerFormSchema> {
  const { res, data } = await apiJson<TriggerFormSchema & { error?: string }>(
    "/api/triggers/schema",
  );
  if (!res.ok) {
    throw new Error(
      (data as { error?: string } | null)?.error ||
        `Failed to load trigger schema (${res.status})`,
    );
  }
  return data || {};
}

export async function createTrigger(
  payload: Record<string, unknown>,
): Promise<{ trigger: AgentTrigger; reply?: string }> {
  const { res, data } = await apiJson<{
    trigger?: AgentTrigger;
    reply?: string;
    error?: string;
  }>("/api/triggers", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (!res.ok || !data?.trigger) {
    throw new Error(data?.error || `Failed to create trigger (${res.status})`);
  }
  return { trigger: data.trigger, reply: data.reply };
}

export async function updateTrigger(
  triggerId: string,
  payload: Record<string, unknown>,
): Promise<{ trigger: AgentTrigger }> {
  const { res, data } = await apiJson<{
    trigger?: AgentTrigger;
    error?: string;
  }>(`/api/triggers/${encodeURIComponent(triggerId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
  if (!res.ok || !data?.trigger) {
    throw new Error(data?.error || `Failed to update trigger (${res.status})`);
  }
  return { trigger: data.trigger };
}

export async function deleteTrigger(triggerId: string): Promise<void> {
  const { res, data } = await apiJson<{ error?: string }>(
    `/api/triggers/${encodeURIComponent(triggerId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) {
    throw new Error(data?.error || `Failed to delete trigger (${res.status})`);
  }
}

export async function fetchAgentState(
  agentId: string,
): Promise<OrchestratorState> {
  const { res, data } = await apiJson<OrchestratorState & { error?: string }>(
    `/api/agents/${encodeURIComponent(agentId)}/state`,
  );
  if (!res.ok) {
    throw new Error(
      data?.error || `Failed to load agent state (${res.status})`,
    );
  }
  const state = data || {};
  void writeAgentState(agentId, state);
  // Warm Trading → Open from positions without wiping Skip/closed caches.
  const open = Array.isArray(state.positions?.open) ? state.positions.open : [];
  const closed = Array.isArray(state.positions?.closed)
    ? state.positions.closed
    : [];
  // Not `if (open.length)`: once an agent's last position closes there are no
  // open rows, and the Closed tab would stop being cached entirely.
  if (open.length || closed.length) {
    void writeAgentOpenMarkets(
      agentId,
      {
        agent: { agent_id: agentId },
        markets: open.map((row) => ({
          condition_id: row.condition_id,
          title: row.title,
          slug: row.slug,
          market_url: row.market_url ?? null,
          platform: row.platform,
          last_price:
            row.last_price == null ? undefined : Number(row.last_price),
          last_checked_at:
            row.last_checked_at == null
              ? undefined
              : Number(row.last_checked_at),
          added_at: row.added_at,
          source_goal: row.source_goal,
          simulation: row.simulation,
        })),
        closed_trades: closed.length ? closed : undefined,
      },
      { merge: true },
    );
  }
  return state;
}

/** The run is not stored (404). Any other failure is a request that did not work. */
export class AgentRunNotFoundError extends Error {}

/** Full persisted trace for one run selected in an agent's Markets view. */
export async function fetchAgentRun(
  agentId: string,
  runId: string,
): Promise<OrchestratorRun> {
  const { res, data } = await apiJson<{
    run?: OrchestratorRun;
    error?: string;
  }>(
    `/api/agents/${encodeURIComponent(agentId)}/runs/${encodeURIComponent(runId)}`,
  );
  if (res.status === 404) {
    throw new AgentRunNotFoundError(data?.error || "run not found");
  }
  if (!res.ok || !data?.run) {
    throw new Error(data?.error || `Failed to load agent run (${res.status})`);
  }
  return data.run;
}

/** Watchlist + paper positions for one agent (from agent_markets). */
export async function fetchAgentOpenMarkets(
  agentId: string,
): Promise<OpenMarketsByAgent> {
  const { res, data } = await apiJson<{
    open_markets_by_agent?: OpenMarketsByAgent[];
    error?: string;
  }>("/api/agents/open-markets");
  if (!res.ok) {
    throw new Error(
      data?.error || `Failed to load agent markets (${res.status})`,
    );
  }
  const rows = Array.isArray(data?.open_markets_by_agent)
    ? data.open_markets_by_agent
    : [];
  const match = rows.find(
    (row) => String(row?.agent?.agent_id || "") === agentId,
  );
  const payload = match || {
    agent: { agent_id: agentId },
    markets: [],
    closed_trades: [],
    rejected_markets: [],
  };
  // merge: true — fetchAgentState writes the same key from the same
  // Promise.all, and a full overwrite here races it.
  void writeAgentOpenMarkets(agentId, payload, { merge: true });
  return payload;
}

export type ClosePositionResult = {
  status: "closed" | "closing" | "deferred" | "refused" | "not_found";
  position_id?: string;
  reason?: string;
  exit_price?: number | null;
  realized_pnl_usd?: number | null;
  exit_order_id?: string;
};

/** Owner-commanded market close of one open live position (control plane). */
export async function closeAgentPosition(
  agentId: string,
  positionId: string,
): Promise<ClosePositionResult> {
  const { res, data } = await apiJson<ClosePositionResult & { error?: string }>(
    `/api/agents/${encodeURIComponent(agentId)}/positions/${encodeURIComponent(
      positionId,
    )}/close`,
    { method: "POST" },
  );
  if (!res.ok) {
    throw new Error(
      data?.reason || data?.error || `Failed to close position (${res.status})`,
    );
  }
  return (data as ClosePositionResult) || { status: "closed" };
}

export async function fetchAgentDecisions(
  agentId: string,
  opts?: { triggerId?: string; limit?: number },
): Promise<OrchestratorDecision[]> {
  const params = new URLSearchParams();
  if (opts?.triggerId) params.set("trigger_id", opts.triggerId);
  if (opts?.limit != null) params.set("limit", String(opts.limit));
  const qs = params.toString();
  const path = `/api/agents/${encodeURIComponent(agentId)}/decisions${
    qs ? `?${qs}` : ""
  }`;
  const { res, data } = await apiJson<{
    decisions?: OrchestratorDecision[];
    error?: string;
  }>(path);
  if (!res.ok) {
    throw new Error(
      data?.error || `Failed to load agent decisions (${res.status})`,
    );
  }
  return Array.isArray(data?.decisions) ? data.decisions : [];
}

export async function fetchTriggerEvidence(
  triggerId: string,
  limit?: number,
): Promise<EvidenceItem[]> {
  const params = new URLSearchParams();
  if (limit != null) params.set("limit", String(limit));
  const qs = params.toString();
  const path = `/api/triggers/${encodeURIComponent(triggerId)}/evidence${
    qs ? `?${qs}` : ""
  }`;
  const { res, data } = await apiJson<{
    evidence?: EvidenceItem[];
    error?: string;
  }>(path);
  if (!res.ok) {
    throw new Error(
      data?.error || `Failed to load trigger evidence (${res.status})`,
    );
  }
  return Array.isArray(data?.evidence) ? data.evidence : [];
}

export type TriggerRunsPage = {
  runs: OrchestratorRun[];
  hasMore: boolean;
  limit: number | null;
  offset: number;
};

export async function fetchTriggerEvents(
  triggerId: string,
  opts?: { limit?: number; offset?: number },
): Promise<{
  events: TriggerRawEvent[];
  hasMore: boolean;
  formatting: boolean;
  total: number;
}> {
  const params = new URLSearchParams();
  if (opts?.limit != null) params.set("limit", String(opts.limit));
  if (opts?.offset != null) params.set("offset", String(opts.offset));
  const qs = params.toString();
  const path = `/api/triggers/${encodeURIComponent(triggerId)}/events${
    qs ? `?${qs}` : ""
  }`;
  const { res, data } = await apiJson<{
    events?: TriggerRawEvent[];
    has_more?: boolean;
    formatting?: boolean;
    total?: number;
    error?: string;
  }>(path);
  if (!res.ok) {
    throw new Error(
      data?.error || `Failed to load trigger events (${res.status})`,
    );
  }
  const events = Array.isArray(data?.events) ? data.events : [];
  const total =
    typeof data?.total === "number" && Number.isFinite(data.total)
      ? data.total
      : events.length;
  return {
    events,
    hasMore: Boolean(data?.has_more),
    formatting: Boolean(data?.formatting),
    total,
  };
}

export type TriggerEventSeriesWindow = "15m" | "1h" | "7d";

export type TriggerEventSeries = {
  window: TriggerEventSeriesWindow;
  total: number;
  buckets: { start: string; count: number }[];
};

export async function fetchTriggerEventSeries(
  triggerId: string,
  window: TriggerEventSeriesWindow,
  tzOffsetMin: number,
): Promise<TriggerEventSeries> {
  const params = new URLSearchParams({
    window,
    tz_offset_min: String(tzOffsetMin),
  });
  const { res, data } = await apiJson<{
    window?: TriggerEventSeriesWindow;
    total?: number;
    buckets?: { start?: string; count?: number }[];
    error?: string;
  }>(
    `/api/triggers/${encodeURIComponent(triggerId)}/events/series?${params.toString()}`,
  );
  if (!res.ok) {
    throw new Error(data?.error || `Failed to load event series (${res.status})`);
  }
  const buckets = Array.isArray(data?.buckets)
    ? data.buckets.map((bar) => ({
        start: String(bar?.start || ""),
        count: typeof bar?.count === "number" ? bar.count : 0,
      }))
    : [];
  return {
    window: data?.window || window,
    total: typeof data?.total === "number" ? data.total : 0,
    buckets,
  };
}

export async function fetchTriggerRuns(
  triggerId: string,
  opts?: { limit?: number; offset?: number },
): Promise<TriggerRunsPage> {
  const params = new URLSearchParams();
  if (opts?.limit != null) params.set("limit", String(opts.limit));
  if (opts?.offset != null) params.set("offset", String(opts.offset));
  const qs = params.toString();
  const path = `/api/triggers/${encodeURIComponent(triggerId)}/runs${
    qs ? `?${qs}` : ""
  }`;
  const { res, data } = await apiJson<{
    runs?: OrchestratorRun[];
    has_more?: boolean;
    limit?: number | null;
    offset?: number;
    error?: string;
  }>(path);
  if (!res.ok) {
    throw new Error(
      data?.error || `Failed to load trigger runs (${res.status})`,
    );
  }
  const runs = Array.isArray(data?.runs) ? data.runs : [];
  return {
    runs,
    hasMore: Boolean(data?.has_more),
    limit: data?.limit ?? opts?.limit ?? null,
    offset: Number(data?.offset ?? opts?.offset ?? 0) || 0,
  };
}

export async function patchTriggerLifecycle(
  triggerId: string,
  lifecycle: string,
): Promise<AgentTrigger> {
  const { res, data } = await apiJson<{
    trigger?: AgentTrigger;
    error?: string;
  }>(`/api/triggers/${encodeURIComponent(triggerId)}/lifecycle`, {
    method: "PATCH",
    body: JSON.stringify({ lifecycle }),
  });
  if (!res.ok || !data?.trigger) {
    throw new Error(
      data?.error || `Failed to update trigger lifecycle (${res.status})`,
    );
  }
  return data.trigger;
}

/* -------------------- graph editing (Desk memory directory) ----------- */

/**
 * The backend sometimes forwards Zep's raw error object as a string (e.g.
 * `"{'status_code': 400, 'message': '...'}"`). Normalize it so the Memory
 * directory shows a friendly message instead of a Python dict dump.
 */
function formatGraphApiError(raw: unknown, fallback: string): string {
  if (raw == null) return fallback;
  if (typeof raw === "string") {
    const match = raw.match(/'message':\s*'([^']+)'/);
    if (match?.[1]) return match[1];
    if (raw.includes("status_code") && raw.length > 180) return fallback;
    return raw;
  }
  if (typeof raw === "object" && "message" in raw) {
    return String((raw as { message?: unknown }).message ?? fallback);
  }
  return String(raw);
}

export type GraphSchema = { entity_types: string[]; edge_types: string[] };

export async function fetchGraphSchema(): Promise<GraphSchema> {
  const { res, data } = await apiJson<GraphSchema & { error?: string }>(
    "/api/graph/schema",
  );
  if (!res.ok) {
    throw new Error(
      formatGraphApiError(
        data?.error,
        `Failed to load graph schema (${res.status})`,
      ),
    );
  }
  return {
    entity_types: Array.isArray(data?.entity_types) ? data.entity_types : [],
    edge_types: Array.isArray(data?.edge_types) ? data.edge_types : [],
  };
}

/** Shape of `graph` echoed back by every /api/graph/* mutation route. */
export type GraphMutationPayload = {
  has_graph?: boolean;
  node_count?: number;
  edge_count?: number;
  nodes: GraphNode[];
  edges: GraphEdge[];
  graph_id?: string;
};

function graphScopeBody(graphId?: string | null): Record<string, string> {
  const id = String(graphId || "").trim();
  return id ? { graph_id: id } : {};
}

function graphScopeQuery(graphId?: string | null): string {
  const id = String(graphId || "").trim();
  return id ? `?graph_id=${encodeURIComponent(id)}` : "";
}

/** `null` attribute values delete that key server-side (Zep semantics). */
export type AttributePatch = Record<string, string | number | boolean | null>;

export async function updateGraphNode(
  nodeId: string,
  patch: { name?: string; summary?: string; attributes?: AttributePatch },
  graphId?: string | null,
): Promise<{ node: GraphNode; graph: GraphMutationPayload }> {
  const { res, data } = await apiJson<{
    node?: GraphNode;
    graph?: GraphMutationPayload;
    error?: string;
  }>(`/api/graph/nodes/${encodeURIComponent(nodeId)}`, {
    method: "PATCH",
    body: JSON.stringify({ ...patch, ...graphScopeBody(graphId) }),
  });
  if (!res.ok || !data?.node || !data.graph) {
    throw new Error(
      formatGraphApiError(
        data?.error,
        `Failed to update entity (${res.status})`,
      ),
    );
  }
  return { node: data.node, graph: data.graph };
}

export async function deleteGraphNode(
  nodeId: string,
  graphId?: string | null,
): Promise<GraphMutationPayload> {
  const { res, data } = await apiJson<{
    graph?: GraphMutationPayload;
    error?: string;
  }>(
    `/api/graph/nodes/${encodeURIComponent(nodeId)}${graphScopeQuery(graphId)}`,
    { method: "DELETE" },
  );
  if (!res.ok || !data?.graph) {
    throw new Error(
      formatGraphApiError(
        data?.error,
        `Failed to delete entity (${res.status})`,
      ),
    );
  }
  return data.graph;
}

export async function updateGraphEdge(
  edgeId: string,
  patch: { name?: string; fact?: string; attributes?: AttributePatch },
  graphId?: string | null,
): Promise<{ edge: GraphEdge; graph: GraphMutationPayload }> {
  const { res, data } = await apiJson<{
    edge?: GraphEdge;
    graph?: GraphMutationPayload;
    error?: string;
  }>(`/api/graph/edges/${encodeURIComponent(edgeId)}`, {
    method: "PATCH",
    body: JSON.stringify({ ...patch, ...graphScopeBody(graphId) }),
  });
  if (!res.ok || !data?.edge || !data.graph) {
    throw new Error(
      formatGraphApiError(
        data?.error,
        `Failed to update relationship (${res.status})`,
      ),
    );
  }
  return { edge: data.edge, graph: data.graph };
}

export async function deleteGraphEdge(
  edgeId: string,
  graphId?: string | null,
): Promise<GraphMutationPayload> {
  const { res, data } = await apiJson<{
    graph?: GraphMutationPayload;
    error?: string;
  }>(
    `/api/graph/edges/${encodeURIComponent(edgeId)}${graphScopeQuery(graphId)}`,
    { method: "DELETE" },
  );
  if (!res.ok || !data?.graph) {
    throw new Error(
      formatGraphApiError(
        data?.error,
        `Failed to delete relationship (${res.status})`,
      ),
    );
  }
  return data.graph;
}

export type CreateGraphTripleInput = {
  fact: string;
  fact_name: string;
  source_node_uuid?: string;
  source_node_name?: string;
  source_label?: string;
  target_node_uuid?: string;
  target_node_name?: string;
  target_label?: string;
  attributes?: AttributePatch;
};

export async function createGraphTriple(
  input: CreateGraphTripleInput,
  graphId?: string | null,
): Promise<{ edgeId: string | null; graph: GraphMutationPayload }> {
  const { res, data } = await apiJson<{
    triple?: { edge_uuid?: string };
    graph?: GraphMutationPayload;
    error?: string;
  }>("/api/graph/triples", {
    method: "POST",
    body: JSON.stringify({ ...input, ...graphScopeBody(graphId) }),
  });
  if (!res.ok || !data?.graph) {
    throw new Error(
      formatGraphApiError(
        data?.error,
        `Failed to add relationship (${res.status})`,
      ),
    );
  }
  return { edgeId: data.triple?.edge_uuid || null, graph: data.graph };
}

/* ── Trading wallet ─────────────────────────────────────────────────────────
 * One wallet per owner, custodied by Privy. There is no key-export call: the
 * signing key never leaves Privy's TEE, so withdrawing is the only exit.
 */

export async function fetchUserWallet(): Promise<UserWallet> {
  const { res, data } = await apiJson<UserWallet & { error?: string }>(
    "/api/user/wallet",
  );
  if (!res.ok || !data) {
    throw new Error(
      data?.error || `Failed to load your wallet (${res.status})`,
    );
  }
  return data;
}

/**
 * Create this user's one trading wallet on demand. Idempotent — an existing
 * wallet is simply returned with its current state — so the UI can offer a
 * single "Top up wallet" click whether or not the wallet exists yet.
 */
export async function createUserWallet(): Promise<UserWallet> {
  const { res, data } = await apiJson<UserWallet & { error?: string }>(
    "/api/user/wallet",
    { method: "POST" },
  );
  if (!res.ok || !data) {
    throw new Error(
      data?.error || `Failed to create your wallet (${res.status})`,
    );
  }
  return data;
}

/**
 * Bind the one address withdrawals may go to. Write-once by design: the control
 * exists so that a stolen session cannot redirect funds, so the server refuses
 * to change it here.
 */
export async function bindWithdrawAddress(address: string): Promise<string> {
  const { res, data } = await apiJson<{ withdraw_to?: string; error?: string }>(
    "/api/user/wallet/withdraw-address",
    { method: "POST", body: JSON.stringify({ address }) },
  );
  if (!res.ok || !data?.withdraw_to) {
    throw new Error(
      data?.error || `Failed to bind the address (${res.status})`,
    );
  }
  return data.withdraw_to;
}

/**
 * @deprecated The server route is retired (410). Withdraw through
 * `/api/treasury/withdraw`. Only the commented-out TradingWalletPanel still
 * imports this.
 */
export async function withdrawFromWallet(
  toAddress: string,
  amount: string,
): Promise<{ transaction_hash: string; amount: string }> {
  const { res, data } = await apiJson<{
    transaction_hash?: string;
    amount?: string;
    error?: string;
  }>("/api/user/wallet/withdraw", {
    method: "POST",
    body: JSON.stringify({ to_address: toAddress, amount }),
  });
  if (!res.ok || !data?.transaction_hash) {
    throw new Error(data?.error || `Withdrawal failed (${res.status})`);
  }
  return {
    transaction_hash: data.transaction_hash,
    amount: data.amount || amount,
  };
}

/* ── Treasury ────────────────────────────────────────────────────────────────
 * The user's Polymarket account on Polygon. Deposits land in their Deposit
 * Wallet and are credited by a server-side balance sync; nothing here reports
 * a deposit, it only asks the server to look now.
 */

async function treasuryCall(
  path: string,
  init: RequestInit | undefined,
  failure: string,
): Promise<TreasuryPortfolio> {
  const { res, data } = await apiJson<TreasuryPortfolio & { error?: string }>(
    path,
    init,
  );
  if (!data || (!res.ok && !data.accounts)) {
    throw new Error(data?.error || `${failure} (${res.status})`);
  }
  return data;
}

export function fetchTreasuryPortfolio(): Promise<TreasuryPortfolio> {
  return treasuryCall(
    "/api/treasury/portfolio",
    undefined,
    "Failed to load your portfolio",
  );
}

/** Create the deposit address this user can fund. Idempotent. */
export function openTreasuryAccounts(): Promise<TreasuryPortfolio> {
  return treasuryCall(
    "/api/treasury/accounts",
    { method: "POST" },
    "Failed to create your deposit address",
  );
}

/** Read balances now and credit anything that arrived. */
export function syncTreasury(): Promise<TreasuryPortfolio> {
  return treasuryCall(
    "/api/treasury/sync",
    { method: "POST" },
    "Failed to refresh your balances",
  );
}

/**
 * Withdraw from the Polymarket account to its bound address, on Polygon.
 * `idempotencyKey` is minted once per form submission, so a retry returns the
 * first withdrawal instead of starting a second one.
 */
export async function withdrawFromTreasury(
  amount: string,
  idempotencyKey: string,
): Promise<{ id: string; status: string }> {
  const { res, data } = await apiJson<{
    id?: string;
    status?: string;
    error?: string;
  }>("/api/treasury/withdraw", {
    method: "POST",
    body: JSON.stringify({
      venue: "polymarket",
      amount,
      idempotency_key: idempotencyKey,
    }),
  });
  if (!res.ok || !data?.id) {
    throw new Error(data?.error || `Withdrawal failed (${res.status})`);
  }
  return { id: data.id, status: data.status || "pending" };
}

// --- Telegram notifications -------------------------------------------------
// The bot pushes position opens/closes/adjustments and answers queries in
// Telegram. Linking is a deep-link handshake: the backend mints a single-use
// code, the owner taps t.me/<bot>?start=<code>, and the bot binds the chat —
// nobody ever types a chat id.

export type TelegramLinkStatus = {
  connected: boolean;
  chat_id_masked?: string;
  linked_at?: string;
  bot_username?: string;
  enabled?: boolean;
};

export type TelegramLinkChallenge = {
  code: string;
  deeplink: string;
  bot_username: string;
  expires_in: number;
};

export async function fetchTelegramStatus(): Promise<TelegramLinkStatus> {
  const { res, data } = await apiJson<TelegramLinkStatus & { error?: string }>(
    "/api/telegram/status",
  );
  if (!res.ok) {
    throw new Error(
      data?.error || `Failed to load Telegram status (${res.status})`,
    );
  }
  return {
    connected: Boolean(data?.connected),
    chat_id_masked: data?.chat_id_masked || "",
    linked_at: data?.linked_at || "",
    bot_username: data?.bot_username || "",
    enabled: Boolean(data?.enabled),
  };
}

export async function createTelegramLink(): Promise<TelegramLinkChallenge> {
  const { res, data } = await apiJson<
    Partial<TelegramLinkChallenge> & { error?: string }
  >("/api/telegram/link", { method: "POST" });
  if (!res.ok || !data?.deeplink || !data?.code) {
    throw new Error(
      data?.error || `Failed to create a Telegram link (${res.status})`,
    );
  }
  return {
    code: data.code,
    deeplink: data.deeplink,
    bot_username: data.bot_username || "",
    expires_in: data.expires_in || 600,
  };
}

export async function disconnectTelegram(): Promise<boolean> {
  const { res, data } = await apiJson<{ unlinked?: boolean; error?: string }>(
    "/api/telegram/link",
    { method: "DELETE" },
  );
  if (!res.ok) {
    throw new Error(
      data?.error || `Failed to disconnect Telegram (${res.status})`,
    );
  }
  return Boolean(data?.unlinked);
}
