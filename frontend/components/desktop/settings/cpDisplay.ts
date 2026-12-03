import type { CpLedgerEntry } from "@/lib/api";

export function formatCp(value: number | undefined): string {
  return Number(value || 0).toLocaleString(undefined, {
    minimumFractionDigits: 0,
    maximumFractionDigits: 2,
  });
}

export function formatUsd(cents: number, currency: string): string {
  const amount = Number(cents || 0) / 100;
  try {
    return new Intl.NumberFormat(undefined, {
      style: "currency",
      currency: (currency || "usd").toUpperCase(),
    }).format(amount);
  } catch {
    return `$${amount.toFixed(2)}`;
  }
}

export function formatWhen(value: string | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

export function meterLabel(key: string | undefined): string {
  switch (key) {
    case "sandbox_time":
      return "Sandbox time";
    case "sandbox_active_compute":
      return "Agent sandbox active compute";
    case "mcp_active_compute":
      return "MCP active compute";
    case "wake":
      return "Accepted wake";
    case "incoming_event":
      return "Incoming event";
    case "trigger_event":
      return "Trigger event";
    case "tokens":
      return "Model tokens";
    case "tool_provider:exa":
      return "Exa search provider";
    case "tool_provider:predexon":
      return "Predexon provider";
    case "tool_provider:6551":
      return "6551 provider (price pending)";
    case "onboarding_grant":
      return "Sign-in grant";
    case "access_grant":
      return "Agent access grant";
    case "topup":
      return "CP top-up";
    case "reversal":
      return "Payment reversal";
    case "lifecycle_pause":
      return "Low-CP pause";
    case "writeoff":
      return "Uncollected write-off";
    case "voice":
      return "Voice";
    case "unpriced_tool":
      return "Unpriced tool";
    default:
      return key || "Usage";
  }
}

export function unitsText(entry: CpLedgerEntry): string {
  const units = entry.units || {};
  const parts: string[] = [];
  if (units.seconds != null) {
    const mb = Number(units.memory_mb || 0);
    const gb = mb > 0 ? `${(mb / 1024).toFixed(mb % 1024 === 0 ? 0 : 1)} GB` : "";
    parts.push(gb ? `${units.seconds}s · ${gb}` : `${units.seconds}s`);
  }
  if (units.gb_seconds != null) parts.push(`${units.gb_seconds} GB-s`);
  if (units.capacity_slots != null) parts.push(`${units.capacity_slots} slots`);
  if (units.input_tokens != null) parts.push(`${units.input_tokens} in`);
  if (units.output_tokens != null) parts.push(`${units.output_tokens} out`);
  if (units.cache_read_tokens != null) parts.push(`${units.cache_read_tokens} cached`);
  if (units.wakes != null) parts.push("1 wake");
  if (units.events != null) parts.push("1 event");
  if (units.calls != null) {
    parts.push(`${units.calls} call${Number(units.calls) === 1 ? "" : "s"}`);
  }
  if (units.billable_units != null) {
    parts.push(`${units.billable_units} ${String(units.unit_type || "units")}`);
  }
  if (units.tool) parts.push(String(units.tool));
  if (units.cp != null) parts.push(`${units.cp} CP`);
  return parts.join(" · ");
}

export function breakdownText(entry: CpLedgerEntry): string {
  const detail = entry.breakdown;
  if (!detail) return "";
  const parts: string[] = [];
  if (detail.provider) parts.push(detail.provider);
  if (detail.stage) parts.push(detail.stage);
  if (detail.pricing_status === "unpriced") {
    parts.push("unpriced — contract rate required");
  } else if (detail.raw_cp != null) {
    parts.push(
      `${Number(detail.raw_cp).toLocaleString(undefined, { maximumFractionDigits: 6 })} raw CP`,
    );
  }
  return parts.join(" · ");
}
