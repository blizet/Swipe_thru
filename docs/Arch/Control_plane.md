1. opening a positions / closing a position / modifying a open position -> only after submiting the transaction to polymarket using CLOB v2 or verifying it then sending it to the envent dispatcher

2. Control plane is sendign the trigger for updating the dispatcher about the
Trigger if something changes
    1. Agent creation -> sends config and everything about the agent
    2. Config updation -> if user uses the editor option in the frontend to update the config, change slots per agent, or anything related to the agent from the editor.

3. It receives the order detail from the orchestrator agent.

4. It send the transaction to the privy and receives a signature in return that is forwarded to polymarket through clobv2

5. Control plane is the only billing writer: it applies the rate card and atomically updates Supabase wallet and CP ledger after calculation of cp utilization. And when the available cp points reaches 0 cp the agent status is updated to pause. It bills for the part that sandbox gives him and what gets stored in the orchestrator_runs table.
    a. tool calls fixed points
    b. event wake fixed points
    c. llm calls input and output charges from langfuse

6. It is responsible for deleteing the trigger when the agent is paused and recresation of the trigger when the agent is resumed or created.

7. durably owns every order and position update, the dispatcher distributes its latest agent snapshot, and the sandbox only decides from the snapshot carried in its next event envelope.


8. On receiving the market envelop from the sandbox which includes the following:-
    a. Event headline 
    b. opened position
    c. conviction for the same
    

9. We are establishing a WebSocket Secure (WSS) connection to monitor specific markets for each agent. When the WSS detects that the configured stop-loss amount has been reached, it triggers the creation of a sell order through the control plane.

10. We are building a common pool to store and manage tokens across Solana, Hyperliquid, Base, and Polygon. Each blockchain has user-specific liquidation requirements. The shared pool enables users to utilize the equivalent value of their deposited assets across supported blockchains, allowing them to place orders on one blockchain using funds deposited on another, subject to available balances and applicable risk constraints.



