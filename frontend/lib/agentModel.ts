export const AGENT_MODEL_OPTIONS = [
  {
    value: "grok-4.7",
    label: "Grok 4.7",
    hint: "Used for load context, reasoning, and decision.",
  },
  {
    value: "gpt-6-sol",
    label: "GPT-6 Sol",
    hint: "Used for load context, reasoning, and decision.",
  },
  {
    value: "DeepSeek-V4.1-Flash",
    label: "DeepSeek V4.1 Flash",
    hint: "Used for load context, reasoning, and decision.",
  },
] as const;

export type AgentModel = (typeof AGENT_MODEL_OPTIONS)[number]["value"];

// Retired deployments; agents stored with them run on the replacement
// (packages/contracts/src/contracts/agent/model_profiles.py).
const RETIRED_AGENT_MODELS: Record<string, AgentModel> = {
  "grok-4.6": "grok-4.7",
  "fw-deepseek-v4-pro": "DeepSeek-V4.1-Flash",
};

export function normalizeAgentModel(value: unknown): AgentModel {
  const candidate = String(value || "").trim().toLowerCase();
  const match = AGENT_MODEL_OPTIONS.find(
    (option) => option.value.toLowerCase() === candidate,
  );
  return match?.value || RETIRED_AGENT_MODELS[candidate] || "gpt-6-sol";
}

export function agentModelHint(value: AgentModel): string | undefined {
  return AGENT_MODEL_OPTIONS.find((option) => option.value === value)?.hint;
}

/** Reasoning effort for Reasoning and Decision (contracts/agent/config.py). */
export const AGENT_EFFORT_LEVELS = ["default", "low", "medium", "high"] as const;
export type AgentEffort = (typeof AGENT_EFFORT_LEVELS)[number];

export const AGENT_EFFORT_LABELS: Record<AgentEffort, string> = {
  default: "Default",
  low: "Low",
  medium: "Medium",
  high: "High",
};

export function normalizeAgentEffort(value: unknown): AgentEffort {
  const candidate = String(value || "").trim().toLowerCase();
  return (AGENT_EFFORT_LEVELS as readonly string[]).includes(candidate)
    ? (candidate as AgentEffort)
    : "default";
}

type SchemaLike = {
  fields?: Array<{
    key: string;
    think_budgets?: Record<string, Record<string, number>>;
    think_cap_enforced?: Record<string, boolean>;
  }>;
} | null;

function capEnforced(schema: SchemaLike, model: string): boolean {
  const field = schema?.fields?.find((f) => f.key === "reasoning_effort");
  return field?.think_cap_enforced?.[model] !== false;
}

/**
 * Thinking-token budget per level for one model, from the deploy schema
 * (measured per model in packages/contracts/src/contracts/agent/model_profiles.py).
 * A level with no budget is not offered for that model.
 */
export function effortBudgets(schema: SchemaLike, model: string): Record<string, number> {
  const field = schema?.fields?.find((f) => f.key === "reasoning_effort");
  const budgets = field?.think_budgets?.[model];
  return budgets && typeof budgets === "object" ? budgets : {};
}

/** Levels this model offers. Default is always offered. */
export function offeredEfforts(schema: SchemaLike, model: string): AgentEffort[] {
  const budgets = effortBudgets(schema, model);
  return AGENT_EFFORT_LEVELS.filter(
    (level) => level === "default" || Number(budgets[level]) > 0,
  );
}

/** The level an agent runs at: one the model offers, else Default. */
export function effectiveAgentEffort(
  schema: SchemaLike,
  model: string,
  value: unknown,
): AgentEffort {
  const level = normalizeAgentEffort(value);
  return offeredEfforts(schema, model).includes(level) ? level : "default";
}

function formatTokens(n: number): string {
  return n >= 1000 ? `${Math.round(n / 100) / 10}k` : String(n);
}

export function effortOptionHint(schema: SchemaLike, model: string, level: AgentEffort): string {
  if (level === "default") return "Tuned for this model";
  const budget = Number(effortBudgets(schema, model)[level]);
  if (!(budget > 0)) return "Not offered for this model";
  return capEnforced(schema, model)
    ? `Up to ${formatTokens(budget)} thinking tokens per call`
    : `About ${formatTokens(budget)} thinking tokens per call (not capped by this model)`;
}

export const AGENT_EFFORT_HINT =
  "How hard Reasoning and Decision think, and the most thinking tokens each call may spend on top of its answer. Higher levels make wakes slower and cost more. Default keeps the effort tuned for the model.";
