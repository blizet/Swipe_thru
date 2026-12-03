export type MemoryTemperature = "low" | "medium" | "high";

/** Same rule as the backend: an unknown or missing value is "low", never looser. */
export function normalizeMemoryTemperature(value: unknown): MemoryTemperature {
  const level = String(value ?? "").trim().toLowerCase();
  return level === "medium" || level === "high" ? level : "low";
}

export const MEMORY_TEMPERATURE_HINT =
  "How far this agent may go beyond your memory. Low skips events your memory does not cover, and at least 80% of a trade's claims must cite memory. Medium needs 40% when memory covers the event, and still researches events memory does not cover (those trades are marked outside memory). High reasons freely and memory never blocks a trade. Every trade is marked as inside or outside your memory.";
