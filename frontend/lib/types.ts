export type AuthConfig = {
  enabled: boolean;
  supabase_url?: string;
  supabase_anon_key?: string;
};

export type AppConfig = {
  ready: boolean;
  missing_keys?: string[];
  auth?: AuthConfig;
  billing?: {
    topup_usd?: number;
    topup_cp?: number;
    min_topup_usd?: number;
    max_topup_usd?: number;
    cp_per_usd?: number;
    onboarding_cp?: number;
    access_grant_cp?: number;
    agent_floor_cp?: number;
    price_usd?: number;
    enforced: boolean;
  };
  guest?: {
    limit_cp?: number;
    voice_enabled?: boolean;
  };
  voice_enabled?: boolean;
};

export type AgentGraph = {
  graph_id: string;
  agent_id?: string;
  name?: string;
  description?: string;
  /** Both live in the ZEP_API_KEY project. */
  kind?: "user" | "library";
  zep_user_id?: string;
  thread_id?: string;
  provisioned?: boolean;
  created_at?: number | string;
  updated_at?: number | string;
};

/**
 * Human-facing label for a graph. Never falls back to internal ids
 * (graph_id/zep_user_id) — the UI naming convention is name-only.
 */
export function graphDisplayName(
  graph: { name?: string } | null | undefined,
): string {
  return graph?.name?.trim() || "Untitled memory";
}

/**
 * Trader-configured, preset-based formula for scoring candidate markets
 * (no free-form expressions). "mode" picks which metric plays the pass/fail
 * "score" role; every other field tunes existing gates. Set at agent
 * creation; defaults reproduce the platform's original hardcoded gates.
 */
export type ScoringPolicy = {
  mode: "probability_gap" | "gap_over_price";
  min_score: number;
  min_confidence: number;
  min_conviction: number;
  kelly_fraction: number;
  max_stake_fraction: number;
  /** Paper capital the agent starts with; sizing is a fraction of equity. */
  starting_capital_usd?: number;
  /** Settlement cadence override point; default matches runtime.settlement. */
  mark_freshness_ms?: number;
  /** Fraction of equity one trigger's positions may hold in total. 1.0 = off. */
  max_cluster_exposure_fraction?: number;
  /**
   * Simulated cost of a round trip, in basis points of the staked notional,
   * charged on close. Makes buying and selling back at the same price a loss
   * rather than a wash, as it is in reality. A position held to resolution pays
   * half (one leg). 0 restores frictionless paper trading.
   */
  round_trip_cost_bps?: number;
};

export type Agent = {
  agent_id: string;
  name?: string;
  user_prompt?: string;
  role?: string;
  has_trading_wallet?: boolean;
  trading_paused?: boolean;
  billing_paused?: boolean;
  pause_reason?: string;
  threshold?: number | null;
  status?: string;
  trading_mode?: string;
  scoring_policy?: ScoringPolicy;
  tool_catalog?: string[];
  enabled_triggers?: string[];
  graph_id?: string;
  graphs?: Array<{ graph_id: string; priority: number; zep_user_id?: string }>;
  user_graph_priority?: number | null;
  /** How many cause→effect hops past an event's seeds the agent may trade (1–3). */
  memory_scope_hops?: number;
  /** How far the agent may go beyond memory: low (default), medium or high. */
  memory_temperature?: "low" | "medium" | "high";
  /** "on" watches the agent's reasoning as it streams and steers it back inside its memory. */
  reasoning_guard?: string;
  /** "default" | "low" | "medium" | "high" — Reasoning/Decision effort. */
  reasoning_effort?: string;
  open_markets?: unknown[];
  created_at?: number | string;
  updated_at?: number | string;
  /** Compatibility-only value from agents created before model selection. */
  llm_complexity?: string;
  /** The user-selected deployment used by every loop state. */
  llm_provider?: string;
  model?: string;
  /** Wakes this agent may run at once — its own concurrency, per-agent. */
  max_slots?: number;
  model_binding?: {
    llm_provider?: string;
    model?: string;
  };
};

export type AgentSchemaOption = {
  value: string;
  label: string;
  capability?: string;
  hint?: string;
  description?: string;
  default_tools?: string[];
};

export type AgentSchemaField = {
  key: string;
  label: string;
  type: string;
  required?: boolean;
  options?: AgentSchemaOption[];
  default?: unknown;
  placeholder?: string;
  hint?: string;
  rows?: number;
  min?: number;
  max?: number;
  step?: number;
  size?: number;
  max_length?: number;
  /** reasoning_effort only: thinking-token budget per level, per model. */
  think_budgets?: Record<string, Record<string, number>>;
  /** reasoning_effort only: false when the model ignores the cap. */
  think_cap_enforced?: Record<string, boolean>;
};

export type AgentDeploySchema = {
  entity_type?: string;
  catalog?: {
    tools?: Array<{
      name: string;
      capability: string;
      description: string;
    }>;
  };
  fields?: AgentSchemaField[];
};

export type AgentTrigger = {
  trigger_id: string;
  user_id?: string;
  agent_id?: string;
  newsliquid_strategy_id?: number | null;
  name?: string;
  source_type?: string;
  enabled?: boolean;
  /** When false, firings are kept but not sent to Telegram. */
  telegram_notify?: boolean;
  lifecycle?: string;
  thesis_text?: string;
  thesis_graph_id?: string;
  entry_confidence_threshold?: number;
  exit_confidence_threshold?: number;
  entry_conviction_threshold?: number;
  exit_conviction_threshold?: number;
  enabled_capabilities?: string[];
  version?: number;
  raw_config?: Record<string, unknown>;
  created_at?: number | string;
  updated_at?: number | string;
  /** Earliest orchestrator run / wake event for this trigger. */
  first_event_at?: number | string;
  valid_from?: string | null;
  invalid_from?: string | null;
  expires_at?: string | null;
};

export type TemporalState = {
  state?: string;
  explanation?: string;
  valid_from?: string | null;
  invalid_from?: string | null;
  expires_at?: string | null;
  created_at?: string | null;
  as_of?: string;
  is_active?: boolean;
};

export type OrchestratorRule = {
  rule_id?: string;
  user_id?: string;
  agent_id?: string;
  trigger_id?: string;
  scope?: string;
  rule_type?: string;
  title?: string;
  description?: string;
  condition_json?: Record<string, unknown>;
  action_json?: Record<string, unknown>;
  target_ref?: string;
  status?: string;
  created_at?: string;
  valid_from?: string | null;
  invalid_from?: string | null;
  expires_at?: string | null;
  graph_node_id?: string;
  version?: number;
  updated_at?: string;
  logical_key?: string;
  supersedes_rule_id?: string;
  governed_action?: string;
  temporal?: TemporalState;
};

export type TriggerState = {
  user_id?: string;
  agent_id?: string;
  trigger_id?: string;
  lifecycle?: string;
  thesis_text?: string;
  conviction?: number | null;
  confidence?: number | null;
  open_positions?: number;
  closed_positions?: number;
  realized_pnl_usd?: number;
  unrealized_pnl_usd?: number;
  wins?: number;
  losses?: number;
  last_run_id?: string;
  last_decision_id?: string;
  last_action?: string;
  capability_health?: Record<string, unknown>;
  updated_at?: string;
};

export type OrchestratorDecision = {
  decision_id?: string;
  run_id?: string;
  user_id?: string;
  agent_id?: string;
  trigger_id?: string;
  action?: string;
  event_id?: string;
  market_ref?: string;
  condition_id?: string;
  slug?: string;
  event_slug?: string;
  market_url?: string | null;
  estimated_prob?: number | null;
  market_implied_prob?: number | null;
  edge?: number | null;
  confidence?: number | null;
  expected_value?: number | null;
  ev_per_dollar?: number | null;
  side?: string;
  stake_usd?: number | null;
  conviction_before?: number | null;
  conviction_after?: number | null;
  active_rule_ids?: string[];
  supporting_evidence_ids?: string[];
  contradicting_evidence_ids?: string[];
  reasoning_summary?: string;
  position_id?: string;
  created_at?: string;
};

export type EvidenceItem = {
  evidence_id?: string;
  user_id?: string;
  agent_id?: string;
  trigger_id?: string;
  run_id?: string;
  event_id?: string;
  polarity?: string;
  source?: string;
  tool_name?: string;
  summary?: string;
  payload?: Record<string, unknown>;
  market_ref?: string;
  entity_ref?: string;
  reliability?: number;
  observed_at?: string;
  graph_projected?: boolean;
  created_at?: string;
};

export type PositionStatistics = {
  open_positions?: number;
  closed_positions?: number;
  realized_pnl_usd?: number;
  unrealized_pnl_usd?: number;
  wins?: number;
  losses?: number;
  /** Closes that booked exactly zero — neither a win nor a loss, and excluded
   * from `win_rate`'s denominator. A round trip at an unchanged price lands
   * here, so a high `flat` against few wins/losses means the book churned. */
  flat?: number;
  /** Null when nothing has closed non-flat; there is no rate to report. */
  win_rate?: number | null;
  /** Median seconds between opening and closing. Null with no closed rows. */
  median_hold_seconds?: number | null;
  /** Judgement closes whose mark never left the band it was bought in. */
  flat_round_trips?: number;
  capital_round_tripped_usd?: number;
};

/**
 * Account-level paper capital for one agent (state endpoint `bankroll`).
 *
 * Deliberately not folded into PositionStatistics: those fields are duplicated
 * per-trigger on TriggerState, and capital has no per-trigger meaning.
 */
export type AgentBankroll = {
  starting_capital_usd?: number;
  realized_pnl_usd?: number;
  unrealized_pnl_usd?: number;
  /** Cost basis of open positions. */
  deployed_capital_usd?: number;
  free_cash_usd?: number;
  /** Capital limit: starting capital less net realized losses. Excludes profit. */
  total_equity_usd?: number;
};

/**
 * One linked reasoning version of a position. v1 is the entry run; each later
 * version is a book-worker revision that changed the thesis, conviction or
 * exit plan. `at` is epoch ms for v1 and an ISO time for revisions.
 */
export type ThesisRevision = {
  version: number;
  run_id?: string;
  at?: number | string | null;
  thesis?: string;
  conviction?: number | null;
  exit_plan?: Simulation["exit_plan"];
  /** Shown instead of "latest" / "revision" (a closed position's exit run). */
  label?: string;
};

/** Paper / open-market simulation payload (API may send nulls). */
export type Simulation = {
  position_id?: string;
  status?: string;
  side?: string;
  stake_usd?: number;
  entry_price?: number | null;
  entry_at?: number | string;
  entry_thesis?: string;
  entry_conditions?: Array<{ type?: string; summary?: string }>;
  exit_plan?: Array<
    { type?: string; threshold?: number; summary?: string } & Record<
      string,
      unknown
    >
  >;
  exit_price?: number | null;
  exit_at?: number | string | null;
  exit_reason?: string;
  exit_criteria_met?: Array<
    { type?: string; summary?: string } & Record<string, unknown>
  >;
  entry_run_id?: string;
  exit_run_id?: string;
  /** Linked reasoning versions, oldest first. Present only once revised. */
  thesis_revisions?: ThesisRevision[];
  /** Side-relative probability the agent estimated at entry. */
  entry_estimated_probability?: number | null;
  realized_pnl_usd?: number | null;
  realized_pnl_pct?: number | null;
  unrealized_pnl_usd?: number | null;
  unrealized_pnl_pct?: number | null;
  /**
   * Live CLOB execution state. Absent on paper positions.
   * submitting | pending | partial | matched | closing | closed | failed |
   * pending_settlement
   */
  live_order_status?: string;
  exchange_order_id?: string;
  token_id?: string;
  /** Confirmed share count on the venue, not the intended size. */
  shares?: number | null;
};

export type PaperPositionSimulation = Simulation;

export type PaperPosition = {
  condition_id?: string;
  title?: string;
  slug?: string;
  market_url?: string | null;
  platform?: string;
  last_price?: number | null;
  last_checked_at?: number | null;
  added_at?: number;
  source_goal?: string;
  simulation?: PaperPositionSimulation;
};

/** One fact (Zep edge) a memory search returned, with Zep's own fields. */
export type MemorySearchEdge = {
  id?: string;
  name?: string;
  fact?: string;
  source?: string;
  target?: string;
  source_name?: string;
  target_name?: string;
  created_at?: string;
  valid_at?: string;
  invalid_at?: string;
  expired_at?: string;
  score?: number;
  relevance?: number;
  attributes?: Record<string, string | number | boolean>;
};

/** One entity (Zep node) a memory search returned. */
export type MemorySearchNode = {
  uuid?: string;
  name: string;
  labels?: string[];
  summary?: string;
  created_at?: string;
  score?: number;
  relevance?: number;
  attributes?: Record<string, string | number | boolean>;
};

/**
 * A focused Zep memory search exactly as it ran: the query sent, each scope
 * searched, and the hits in Zep's rank order. Brainstorm adds `whole_graph`
 * (the graph block the model also had); agent tool calls add the graph label.
 */
export type MemorySearch = {
  query?: string;
  reranker?: string;
  searches?: Array<{ scope: string; limit?: number; returned?: number }>;
  edges?: MemorySearchEdge[];
  nodes?: MemorySearchNode[];
  whole_graph?: {
    nodes_in_context?: number;
    facts_in_context?: number;
    graph_nodes?: number;
    graph_facts?: number;
  };
  graph_id?: string;
  label?: string;
};

/** Nested tool trail on an orchestrator run (from research.tool_trail). */
export type OrchestratorToolCall = {
  tool_call_id?: string;
  run_id?: string;
  user_id?: string;
  agent_id?: string;
  trigger_id?: string;
  tool_name?: string;
  capability?: string;
  arguments?: Record<string, unknown>;
  success?: boolean;
  error?: string;
  latency_ms?: number | null;
  result_preview?: string;
  pass_no?: number;
  round_no?: number;
  launched_pass?: number;
  status?: string;
  skip_reason?: string;
  resource_usage?: ResourceUsage;
  /** Memory tools only: the Zep search as it ran (empty object otherwise). */
  memory_search?: MemorySearch | null;
  created_at?: string;
};

/** Operational timings and CP debit carried with an agent wake or MCP tool call. */
export type ResourceUsage = {
  measurement_scope?: string;
  cpu_user_ms?: number | null;
  cpu_system_ms?: number | null;
  cpu_total_ms?: number | null;
  active_wall_ms?: number | null;
  /** CP charged for this tool call, in thousandths of a CP. */
  cp_millicp?: number | null;
  /** `direct`, `equal_concurrent`, or a stage's `duration_proportional`. */
  allocation_method?: string;
};

export type ResearchAuditCall = {
  tool?: string;
  arguments?: Record<string, unknown>;
  /** Joined from the persisted tool trail for timestamp-based UI grouping. */
  created_at?: string | number | null;
};

export type ResearchAuditSkippedCall = ResearchAuditCall & {
  reason?: string;
};

export type ResearchAuditRound = {
  round?: number;
  calls?: ResearchAuditCall[];
  skipped_calls?: ResearchAuditSkippedCall[];
  failures?: Record<string, string>;
  /** Full planner JSON for this round (notes / reasoning / thesis / calls). */
  assistant_plan_json?: Record<string, unknown>;
};

export type ResearchAuditFinal = {
  thesis?: string;
  reply?: string;
  reasoning?: string;
  evidence_review?: string;
  probability_rationale?: string;
  edge_rationale?: string;
  supporting?: string[];
  contradicting?: string[];
  abstain_reason?: string;
  aligned_market_ids?: string[];
  estimated_probability?: number | null;
  market_implied_probability?: number | null;
  confidence?: number | null;
  decision_action?: "enter_position" | "ignore_event" | string;
  side?: "YES" | "NO" | string;
  stake_usd?: number | null;
  finalized_via?: "voluntary" | "forced" | "failed_closed" | string;
  [key: string]: unknown;
};

export type TwoSidedCandidateAudit = {
  condition_id?: string;
  slug?: string;
  side?: "YES" | "NO" | string;
  estimated_prob_yes?: number | null;
  market_implied_prob_yes?: number | null;
  estimated_prob_side?: number | null;
  market_implied_prob_side?: number | null;
  edge?: number | null;
  ev_per_share?: number | null;
  ev_per_dollar?: number | null;
  score?: number | null;
  conviction?: number | null;
  confidence?: number | null;
  score_threshold?: number | null;
  conviction_threshold?: number | null;
  passed?: boolean;
  reason?: string;
};

export type TwoSidedScoringAudit = {
  selected_side?: "YES" | "NO" | string;
  estimated_prob_yes?: number | null;
  market_implied_prob_yes?: number | null;
  entry_side_price?: number | null;
  score_threshold?: number | null;
  confidence_threshold?: number | null;
  conviction_threshold?: number | null;
  final_action?: string;
  final_reason?: string;
  kelly_stake_usd?: number | null;
};

export type ResearchAudit = {
  rounds?: ResearchAuditRound[];
  research_mode?: string;
  final?: ResearchAuditFinal;
  evidence_class_counts?: Record<string, number>;
  would_enter?: boolean;
  decide_reason?: string;
  scored_candidates?: TwoSidedCandidateAudit[];
  two_sided_scoring?: TwoSidedScoringAudit;
};

export type StageTraceRound = {
  round?: number;
  plan?: {
    action?: string;
    calls?: ResearchAuditCall[];
    forced?: boolean;
  };
  reasoning?: string;
  evidence_review?: string | null;
  finalized_via?: string | null;
  planned_tools?: ResearchAuditCall[];
  results?: Array<{
    tool?: string;
    success?: boolean;
    latency_ms?: number | null;
    error?: string;
    result_preview?: string;
    skip_reason?: string;
  }>;
  skipped_calls?: ResearchAuditSkippedCall[];
  failures?: Record<string, string>;
};

export type StageTraceEntry = {
  stage?: string;
  status?: "ok" | "skipped" | "error" | string;
  started_at?: string;
  completed_at?: string;
  duration_ms?: number | null;
  considered?: Record<string, unknown>;
  reasoning?: string;
  planned_tools?: ResearchAuditCall[];
  results?: Record<string, unknown>;
  error?: string;
  rounds?: StageTraceRound[];
  resource_usage?: ResourceUsage;
};

export type RunContextSnapshot = Record<string, unknown> & {
  aligned_markets?: ExploredMarket[];
  research_audit?: ResearchAudit;
  research_mode?: string;
  stage_trace?: StageTraceEntry[];
  graph_bindings_manifest?: Array<Record<string, unknown>>;
};

export type TriggerRawEvent = {
  event_id: string;
  trigger_id: string;
  agent_id?: string;
  user_id?: string;
  provider_strategy_id?: string;
  headline?: string | null;
  summary?: string | null;
  source_url?: string | null;
  /** Source name when the event has no URL. */
  source?: string | null;
  triggered_at?: string | null;
  received_at: string;
  /** True once the stored headline and summary are the English rewrite. */
  formatted?: boolean;
  payload?: Record<string, unknown>;
};

export type OrchestratorRun = {
  execution_outcome?: {
    status?: "processed" | "rejected" | "partially_rejected";
    error?: string;
    rejections?: Array<{ operation_id: string; kind: string; error: string }>;
  };
  run_id?: string;
  user_id?: string;
  agent_id?: string;
  trigger_id?: string;
  event_id?: string;
  utc_now?: string;
  kind?: string;
  source?: string;
  status?: string;
  thesis_snapshot?: string;
  /** DB column `action` — also exposed as final_action by some serializers. */
  action?: string;
  final_action?: string;
  market_ref?: string;
  condition_id?: string;
  market_id?: string;
  slug?: string;
  event_slug?: string;
  market_url?: string | null;
  estimated_prob?: number | null;
  market_implied_prob?: number | null;
  edge?: number | null;
  confidence?: number | null;
  expected_value?: number | null;
  ev_per_dollar?: number | null;
  side?: string;
  stake_usd?: number | null;
  active_rule_ids?: string[];
  rule_refs?: string[];
  capability_health?: Record<string, unknown>;
  context_snapshot?: RunContextSnapshot;
  evidence?: Array<Record<string, unknown> | EvidenceItem>;
  tool_calls?: OrchestratorToolCall[];
  /** Wake event content mapped to this run's trigger_id. */
  event_details?: {
    headline?: string;
    summary?: string;
    heading?: string;
    source_text?: string;
    /** Article / tweet URL from the wake provider when present. */
    source_url?: string;
    provider_strategy_id?: number;
    /** NewsLiquid event charge, in thousandths of a CP. */
    cp_millicp?: number | null;
    source?: string;
    /** Set true after control-plane English formatting patch. */
    formatted?: boolean;
    raw_headline?: string;
    raw_summary?: string;
    raw?: Record<string, unknown>;
  };
  reasoning_summary?: string;
  error?: string;
  conviction_before?: number | null;
  conviction_after?: number | null;
  created_at?: string;
  completed_at?: string | null;
  wake_duration_ms?: number | null;
  resource_usage?: ResourceUsage;
};

export type OrchestratorState = {
  agent?: Agent;
  utc_now?: string;
  thesis?: string;
  conviction?: number | null;
  triggers?: AgentTrigger[];
  trigger_states?: TriggerState[];
  rules?: OrchestratorRule[];
  positions?: {
    open?: PaperPosition[];
    closed?: PaperPosition[];
  };
  statistics?: PositionStatistics;
  bankroll?: AgentBankroll;
  decisions?: OrchestratorDecision[];
  runs?: OrchestratorRun[];
  evidence?: EvidenceItem[];
};

export type TriggerFormOption = { value: string; label: string };

export type TriggerFormSchema = {
  source_types?: TriggerFormOption[];
  news_sources?: TriggerFormOption[];
  major_coins?: TriggerFormOption[];
  market_cex?: TriggerFormOption[];
  market_metrics?: TriggerFormOption[];
  wallet_platforms?: TriggerFormOption[];
  twitter_event_types?: TriggerFormOption[];
  match_types?: TriggerFormOption[];
  windows?: TriggerFormOption[];
  operators?: string[];
  defaults?: Record<string, unknown>;
  notes?: Record<string, string>;
};

/** Live Predexon overlay on open-markets API responses (display-only, not persisted). */
export type OpenMarketLive = {
  mark?: number | null;
  volume_24h_usd?: number | null;
  liquidity_usd?: number | null;
  status?: string;
  end_date?: string;
  as_of?: number;
};

export type OpenMarket = {
  condition_id?: string;
  title?: string;
  question?: string;
  slug?: string;
  market_url?: string | null;
  platform?: string;
  last_price?: number | null;
  last_checked_at?: number | null;
  added_at?: number;
  source_goal?: string;
  simulation?: Simulation;
  /** Read-time Predexon quote; never written back to agent_markets. */
  live?: OpenMarketLive;
};

export type ClosedTrade = {
  condition_id?: string;
  title?: string;
  question?: string;
  slug?: string;
  market_url?: string | null;
  platform?: string;
  last_price?: number | null;
  source_goal?: string;
  simulation?: Simulation;
  /** Sent by to_market_panel_dict for closed rows too. Same optionality as
   *  OpenMarket so a ClosedTrade stays assignable to it. */
  added_at?: number;
  last_checked_at?: number | null;
  /** Same optionality as OpenMarket; closed rows rarely carry a live overlay. */
  live?: OpenMarketLive;
};

export type RejectedEvidence = {
  polarity?: string;
  source?: string;
  tool_name?: string;
  summary?: string;
  reliability?: number;
  market_ref?: string;
  entity_ref?: string;
  payload?: Record<string, unknown>;
};

/** Markets explored during a skipped wake event (aligned candidates). */
export type ExploredMarket = {
  title?: string;
  question?: string;
  market_ref?: string;
  condition_id?: string;
  slug?: string;
  event_slug?: string;
  market_url?: string | null;
  platform?: string;
};

export type RejectedMarket = {
  run_id?: string;
  event_id?: string;
  action?: string;
  status?: string;
  kind?: string;
  source?: string;
  condition_id?: string;
  market_id?: string;
  title?: string;
  question?: string;
  market_ref?: string;
  slug?: string;
  market_url?: string | null;
  platform?: string;
  /** Slim markets explored for this event/run (from context_snapshot). */
  aligned_markets?: ExploredMarket[];
  rejected_at?: string | number;
  /** Run start (ISO); used with completed_at for wall-clock duration. */
  started_at?: string | number;
  completed_at?: string | number | null;
  rejection_reason?: string;
  error?: string;
  thesis_snapshot?: string;
  decision_id?: string;
  trigger_id?: string;
  estimated_prob?: number | null;
  market_implied_prob?: number | null;
  edge?: number | null;
  confidence?: number | null;
  expected_value?: number | null;
  ev_per_dollar?: number | null;
  stake_usd?: number | null;
  conviction_before?: number | null;
  conviction_after?: number | null;
  active_rule_ids?: string[];
  rule_refs?: string[];
  evidence?: Array<RejectedEvidence | EvidenceItem>;
  tool_calls?: OrchestratorToolCall[];
  research_audit?: ResearchAudit;
  research_mode?: string;
  stage_trace?: StageTraceEntry[];
  resource_usage?: ResourceUsage;
  context_snapshot?: RunContextSnapshot;
  event_details?: OrchestratorRun["event_details"];
  source_goal?: string;
  simulation?: Simulation;
};

export type OpenMarketsByAgent = {
  agent?: Pick<Agent, "agent_id" | "name" | "role">;
  markets?: OpenMarket[];
  closed_trades?: ClosedTrade[];
  rejected_markets?: RejectedMarket[];
};

export type ChatMessage = {
  role: "user" | "assistant" | "system";
  content: string;
  meta?: Record<string, unknown>;
};

export type ChatResponse = {
  reply?: string;
  action?: string;
  error?: string;
  [key: string]: unknown;
};

export type GraphNode = {
  id: string;
  uuid?: string;
  name?: string;
  labels?: string[];
  summary?: string;
  attributes?: Record<string, unknown>;
  x?: number;
  y?: number;
};

export type GraphEdge = {
  id: string;
  uuid?: string;
  source?: string;
  target?: string;
  name?: string;
  fact?: string;
  attributes?: Record<string, unknown>;
};

/**
 * The owner's single trading wallet. One per user, shared by every agent they
 * run — each agent is bounded by its own scoring_policy.starting_capital_usd,
 * so `allocated_usd` is the sum of those for live agents. When it exceeds
 * `pusd_balance` the wallet cannot back them all, which is worth saying before
 * the venue says it.
 */
export type UserWallet = {
  wallet_address: string;
  withdraw_to: string;
  provisioned: boolean;
  allocated_usd: number;
  live_agents: number;
  pusd_balance: string | null;
  unallocated_usd?: number;
  /** Cost of shares held by open live positions. The pUSD that bought them
   * has left the wallet, so `pusd_balance` alone undercounts what the owner
   * has. Absent when positions could not be read. */
  deployed_usd?: number;
  balance_error?: string;
  collateral: {
    symbol: string;
    chain: string;
    chain_id: number;
    decimals: number;
    contract?: string;
  };
};

/**
 * The user's Polymarket account (the Deposit Wallet on Polygon) as the
 * treasury ledger sees it. Amounts are exact six-decimal dollar strings:
 * `available_usd` is balance minus holds (money reserved for a withdrawal or
 * an order in flight).
 */
export type TreasuryAccount = {
  venue: "polymarket";
  label: string;
  chain: "polygon";
  asset: string;
  address: string;
  provisioned: boolean;
  balance_usd: string;
  held_usd: string;
  available_usd: string;
  /** What the chain held at the last sync; null before the first one. */
  chain_balance_usd: string | null;
  synced_at: string | null;
  /** Paused by reconciliation: nothing moves until a human reviews it. */
  blocked: boolean;
  withdraw_to: string;
  positions: { open: number; live: number; paper: number; stake_usd: number };
};

export type TreasuryMovement = {
  id: string;
  kind: "withdrawal";
  venue: "polymarket";
  status: "pending" | "signed" | "submitted" | "confirmed" | "failed" | "needs_review";
  amount_usd: string | null;
  destination: string;
  tx_id: string;
  explorer_url: string;
  error: string;
  created_at: string;
};

export type TreasuryPortfolio = {
  provisioned: boolean;
  /** Whether this server signs withdrawals. */
  movements_enabled: boolean;
  accounts: TreasuryAccount[];
  totals: { balance_usd: string; held_usd: string; available_usd: string };
  movements: TreasuryMovement[];
  /** Why the account could not be provisioned, from Add Funds. */
  errors?: { polymarket?: string };
};
