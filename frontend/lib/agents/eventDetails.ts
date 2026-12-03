import type { OrchestratorRun } from "@/lib/types";

/** True once the control plane has patched English display copy. */
export function isEventDetailsFormatted(
  details: OrchestratorRun["event_details"] | null | undefined,
): boolean {
  return Boolean(details && details.formatted === true);
}

/** Trigger Events UI: only show runs with sanitized English event_details. */
export function filterFormattedEventRuns(
  runs: OrchestratorRun[] | null | undefined,
): OrchestratorRun[] {
  return (runs || []).filter((run) => isEventDetailsFormatted(run.event_details));
}

/** Runs that still have event text waiting on background formatting. */
export function hasPendingEventFormatting(
  runs: OrchestratorRun[] | null | undefined,
): boolean {
  return (runs || []).some((run) => {
    if (isEventDetailsFormatted(run.event_details)) return false;
    const d = run.event_details || {};
    const text = String(
      d.source_text || d.summary || d.headline || d.heading || "",
    ).trim();
    return Boolean(text);
  });
}
