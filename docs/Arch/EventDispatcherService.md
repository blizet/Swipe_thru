
A. Executor Flow

The executor handles events through three paths:

1. **Immediate dispatch:** An incoming event is dispatched to a sandbox when the target agent has capacity below its configured maximum slot limit.

2. **Queueing:** If the agent has reached its maximum concurrent-slot limit, the event is placed in that agent’s queue.

3. **Dispatch from queue:** When a sandbox thread completes its work, the dispatcher releases one slot for the agent. If that agent’s queue contains pending events, the next event is moved into the normal dispatch flow and assigned to an available sandbox thread.

B. Event Processing

1. NewsLiquid sends an event through its WebSocket connection.

2. The Event Dispatcher receives the event and uses its in-memory ` provider_strategy_id → set[agent_id]` route map to identify the target agent.

3. The dispatcher checks the agent’s current reserved-slot count against its configured maximum.

4. If capacity is available, it builds an event envelope entirely from in-memory state:

   - Agent configuration
   - Open positions
   - Incoming event

5. The dispatcher selects a sandbox with a free thread, sends it the envelope, records the reservation, and increments the agent’s slot count.

6. If capacity is unavailable, the event is added to that agent’s queue.

No database read occurs on the immediate dispatch path. The Control Plane keeps the dispatcher’s in-memory configuration and open-position state current as agents open or close markets.

C. Completion Flow

After a sandbox thread finishes its wake process and commits:

1. It sends a completion trigger to the Event Dispatcher.

2. The dispatcher releases the associated agent slot.

3. It updates the sandbox’s free-slot mapping.

4. If the agent has queued events, the next event enters the regular dispatch process: the dispatcher prepares an envelope and assigns it to an available sandbox thread.

D. Dispatcher In-Memory State

The dispatcher maintains:

1. `provider_strategy_id → set[agent_id]` — keyed by NewsLiquid's own integer strategy id, the only trigger identity a WSS frame carries. Not the local `trigger_id` UUID, which names the user's trigger record and survives the provider strategy being torn down and re-created across a pause/resume.
2. `agent_id → configuration`
3. `agent_id → open positions`
4. `agent_id → reserved sandbox and wake_id` for in-flight work
5. `sandbox_id → available thread slots` for both worker types
6. Per-agent queue of waiting events
7. Per-agent active slot count

Sandboxes remain deployed in standby mode. When a sandbox receives work, the dispatcher updates its in-memory record of that sandbox’s available slots.

E. Agent Lifecycle and Status Changes

Agents have two states:

1. **Active**
2. **Paused**

The Control Plane notifies the Event Dispatcher whenever an agent’s status changes.

#Pause

When the dispatcher receives a pause notification, it immediately:

1. Removes the agent’s `provider_strategy_id → agent_id` routes.
2. Removes the agent’s open-position state.
3. Clears the agent’s event queue.
4. Removes the agent’s other in-memory dispatch state.

This prevents any further NewsLiquid events from being routed to the paused agent.

#Resume

When the dispatcher receives a resume notification, it restores the following state from the database:

1. Trigger-to-agent routes
2. Agent configuration
3. Open positions

The previous event queue is not restored.

F. Slot Reconciliation

Every five minutes, the dispatcher polls sandboxes for their available thread slots and rewrites the in-memory `sandbox_id → available thread slots` mapping. This reconciles local state with actual worker capacity.

G. Open Item

The bearer-token logic still needs its own description, since the current notes do not specify its ownership, validation flow, or refresh behavior.

