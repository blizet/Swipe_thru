export function formatUsd(n: unknown): string {
  const v = Number(n);
  if (!Number.isFinite(v)) return "—";
  const abs = Math.abs(v);
  const digits = abs >= 1000 ? 0 : 2;
  return `${v < 0 ? "-" : ""}$${abs.toLocaleString(undefined, {
    maximumFractionDigits: digits,
    minimumFractionDigits: 0,
  })}`;
}

export function formatSignedUsd(n: unknown): string {
  const v = Number(n);
  if (!Number.isFinite(v)) return "—";
  const sign = v > 0 ? "+" : v < 0 ? "-" : "";
  const abs = Math.abs(v);
  const digits = abs >= 1000 ? 0 : 2;
  return `${sign}$${abs.toLocaleString(undefined, {
    maximumFractionDigits: digits,
    minimumFractionDigits: 0,
  })}`;
}

export function formatPct(n: unknown): string {
  const v = Number(n);
  if (!Number.isFinite(v)) return "";
  return `${Math.round(v * 100)}%`;
}

export function formatSignedPct(n: unknown): string {
  const v = Number(n);
  if (!Number.isFinite(v)) return "";
  const sign = v >= 0 ? "+" : "";
  return `${sign}${(v * 100).toFixed(1)}%`;
}

/** A timestamp that may arrive as seconds, milliseconds, or an ISO string. */
export function toEpochMs(ts: unknown): number {
  if (ts == null || ts === "") return 0;
  if (typeof ts === "string" && Number.isNaN(Number(ts))) {
    const ms = Date.parse(ts);
    return Number.isFinite(ms) ? ms : 0;
  }
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return 0;
  return n < 1e12 ? n * 1000 : n;
}
