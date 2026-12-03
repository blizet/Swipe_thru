1. There will be 2 types of sandboxes:- researches sandbox which will have all the researches workers and reserved sanbox that will have all the reserved book workers for specific agents.

2. Same sandbox and thread mechanism just for two different worker sandboxes.

3. There are unlimited sandbox, we will start with 10 standby sandbox( 8 for research worker and 2 for reserved worker ). Sandbox name/id are present in the mapping of sandbox name to free slots in the in-memory of the event dispatcher service

4. All agent state lives in the event dispatcher's memory.
   a. `trigger id -> agent id`
   b. `agent id -> config`
   c. `agent id -> open positions`
   d. `agent id -> reserved sandbox && wake_id (if in-flight) for reserved workers`.
   e. sandbox to free slots mapping for both workers.

5. Each agent has an in-flight counter and its own queue, both in dispatcher
   memory. The counter is incremented when a new event envelope is forwarded to the sandbox with free threads and it is decremented when on a wake completion on the commit step by sending the trigger to the event dispatcher service.


7. After a decision commits, order placement goes to the control plane and the
   worker pushes two things to the dispatcher: the completion (which releases
   the slot and drains the queue).

8. Based on the maximum executor thread in the sandbox, the main thread will be taking on the wake processes and the max executor thread capacity will be decided based on the cpu throttling or max cpu usage. The wake process will be equal to the (maximum number of executor threads - 8).

9. LLM calls are serialized within one wake, not globally across the node, separate wakes run concurrently, bounded by the executor thread pool from point 8 and tool calls are http based stateless.


10. An agent's queue and its in-flight counter are in dispatcher memory. If the
    counter is below `max_slots` the event is placed immediately; at `max_slots`
    it parks until a completion frees one of that agent's slots.

11. `max_slots` is per-AGENT. There is one limiter and it lives in
    `DispatcherState.try_admit`; check and increment are one locked operation,
    because nothing downstream catches an over-admit any more.

13. Sandbox reports one complete raw-usage payload when each orchestrator wake ends: tool calls, and states( reasoning, decision, evidence) metadata. LLM tokens are taken from langfuse for the agents.
    
14. when the agent is paused the linked trigger, config and open markets are dropped in the event dispactcher in memory state and trigger is deleted from the newsliquid as well. When resumed by user( CP points should be above 100 ) agent config, trigger and open markets are repushed to the event dispacher and trigger is created in newsliquid as well.


15. 10 min baad maar jata hai

16. reserved agent getting multiple events in flight

17. ping ho rha baar baar