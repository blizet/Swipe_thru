/** Normalize conviction to 0–100 percentage */
export function toConvictionPct(
  value: number | null | undefined,
): number | null {
  if (value == null || Number.isNaN(value)) return null;
  return value <= 1 ? Math.round(value * 100) : Math.round(value);
}
