"""Versioned shared DTOs, the pure readers both sides apply to them, and
security primitives.

The single copy of anything the control plane and a service both need: a
shape that crosses a process boundary, or a rule both sides must apply
identically (how a market row is priced, how a stored config value is
normalized). Never application code with I/O, and never an import of app;
see cleanup.md Phase 1 for the boundary rules. Grouped by boundary:

- contracts.base          validation errors
- contracts.agent         agent config normalizers, model profiles,
                          ScoringPolicy
- contracts.markets       Predexon market-row readers, simulate_pnl
- contracts.runtime       AgentSnapshotV1, OrderIntentV1 / OrderResultV1,
                          SimulatedPosition, the run records (RunPayload),
                          TimeCapability
- contracts.events        DispatcherUpsertV1 / DispatcherRemoveV1,
                          WakeEnvelopeV1 / WakeCompletedV1 / UsageReportedV1,
                          NotificationRequestedV1
- contracts.security      capability-token primitives + CapabilityTokenV1
"""
