"""Sandbox liveness classification shared by the control plane and ingestion.

Both the control plane (provision / wake / drain) and the Blaxel-hosted
trigger-ingestion service need to answer "is this sandbox gone?" the same way.
Keeping it here — stdlib only, no route store, no route cache, no agent config
— means the control plane never has to import a deployed service package to
classify a wake failure.

There is deliberately no purge registry and no "recently live" grace window.
Route removal is a control-plane decision (pause, delete, capacity cutover),
never inferred from a failed wake or from Blaxel's sandbox listing, so nothing
here needs protecting from a speculative sweeper.
"""
from __future__ import annotations

DEAD_STATUSES = {
    "TERMINATED",
    "TERMINATING",
    "FAILED",
    "DELETED",
    "DELETING",
}


def is_dead_sandbox_error(err: str) -> bool:
    """True when a wake/get failure means the sandbox is gone for good."""
    text = (err or "").lower()
    needles = (
        "not found",
        "workload-not-found",
        "workload_not_found",
        "workload_unavailable",
        "workload unavailable",
        "currently not available",
        "terminated",
        "terminating",
        "http 404",
        "status 404",
        "sandbox not deployed",
        "not deployed",
    )
    return any(n in text for n in needles)
