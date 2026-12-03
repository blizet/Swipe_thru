# Conduence

Conduence is an AI workspace for prediction-market traders. It connects your beliefs and market theses with live research, market data, and event-driven trading agents.

This repository contains the Next.js web app, FastAPI control plane, shared Python packages, and Blaxel services. Local development uses hosted services for authentication, memory, model inference, and market data.

[Get started](#get-started) · [Architecture](#architecture) · [Development](#development) · [Deployment](#deployment) · [Help](#help)

## What you can do

- **Shape your memory.** Teach the assistant your beliefs, preferences, and causal views in Shape mode. Durable teachings are saved to a Zep knowledge graph that you can inspect and manage in the Library.
- **Research a thesis.** Use Brainstorm to reason with your selected memory and live market, news, X, company, and web research. Review supporting sources and market cards, then explicitly save a thesis when you want to keep it.
- **Inspect prediction markets.** Open a market from chat or an agent to see prices, liquidity, and open interest. Market data comes from Polymarket.
- **Run agents on events.** Attach news, market, X, or wallet triggers to an agent's rules and memory. Research workers evaluate entries; book workers review open positions. Runs retain evidence, decisions, and usage records.
- **Manage capital and usage.** A Privy-backed Polymarket Deposit Wallet supports funding and transfers. Agent capital allocations are separate from Conduence Points (CP), the usage credits purchased through Stripe.
- **Talk and receive alerts.** Voice uses Pipecat, Deepgram speech recognition, and Cartesia speech synthesis with Deepgram fallback. Optional Telegram notifications deliver trigger and trading updates.

Agents support paper and live execution. Live trading requires explicit server arming, an agent configured for live trading, and the appropriate funded wallet and venue credentials. Access to the Agents section requires account approval.

## Get started

### 1. Prerequisites

- **Python 3.12**, matching [`.python-version`](.python-version).
- **Node.js 22 and npm**, matching the frontend CI and Amplify build configuration.
- A **Supabase** development project with Auth and the repository's database schema.
- A **Zep Cloud** API key and an **Azure AI Foundry** resource with the model deployments used by the app.
- Provider credentials for the live-data features you plan to use; see configuration below.

The commands below use bash or zsh. You can run the web app and control plane locally before configuring the Blaxel agent fleet.

### 2. Install dependencies

```bash
git clone https://github.com/ConduenceAi/Conduence.git
cd Conduence

python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt "pytest>=9.1,<10" "pytest-asyncio>=1.4,<2" "hypothesis>=6.100"

cp .env.example .env
```

If you already have a checkout and `.env`, keep your existing configuration and compare it with [`.env.example`](.env.example).

### 3. Prepare the database and authentication

For a fresh development project, review and apply the SQL files in [`supabase/migrations/`](supabase/migrations/) in filename order, using the Supabase SQL editor or your migration workflow. The checked-in Supabase configuration targets PostgreSQL 17.

> **Destructive migration:** `00000000000000_initial_migration.sql` drops and recreates the entire `public` schema. Apply it only to an empty or disposable development database. Existing databases need a reviewed upgrade path; do not replay this initial migration over their data.

Configure Supabase Auth's site URL and redirect allowlist for `http://localhost:3000`, including the pages used to return from Google OAuth if you enable it.

### 4. Configure the app

Edit the root `.env` copied from the template:

- **Memory and models:** set `ZEP_API_KEY`, `AZURE_AI_FOUNDRY_API_KEY`, `AZURE_AI_FOUNDRY_ENDPOINT`, and `AI_MODEL`. The Foundry endpoint uses the `/openai/v1` base URL. Choose a deployed model supported by [`app/core/model_catalog.py`](app/core/model_catalog.py); the input guardrail also uses a deployment named `gpt-6-luna`.
- **Authentication and storage:** set `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_JWT_SECRET`, and `SUPABASE_SERVICE_ROLE_KEY`. The browser receives the public auth settings from `/api/config`; service-role credentials stay on the server. Authenticated features require these settings. `AUTH_DISABLED=1` does not enable a shared-user login bypass.
- **Research and markets:** set `PREDEXON_API_KEY` for Polymarket data, `SIX551_TOKEN` for news and X tools, and `EXA_API_KEY` for web research. Set `NEWSLIQUID_APP_TOKEN` when creating or managing triggers. The control plane calls research providers directly; it needs its own provider keys.

For the initial local setup, use these values in the same `.env`:

```dotenv
CONDUENCE_ENV=local
CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000
FRONTEND_URL=http://localhost:3000
TRIGGER_EVENTS_WSS_ENABLED=0
TRADING_ENV=paper
TRADING_KILL_SWITCH=true
```

This keeps the trigger receipt listener off until you configure NewsLiquid. A named environment such as `local` enables the market-panel demand worker by default; set `MARKET_DATA_REFRESH_ENABLED=0` to disable its upstream fetches during development.

Additional features have separate configuration:

- **Voice:** set `DEEPGRAM_API_KEY`. For Cartesia, also set `CARTESIA_API_KEY` and `CARTESIA_VOICE_ID`; remove the template's Cartesia placeholders to use Deepgram alone. Provision the model named by `VOICE_AI_MODEL`, which has its own setting separate from text chat.
- **Agents:** configure `EVENT_DISPATCHER_URL`, its auth token, `UNIFIED_MCP_URL`, capability-signing secrets, Blaxel access, and `CONTROL_PLANE_URL`. Provision the worker pool through the [operator tooling](.agents/ops/README.md).
- **Billing, wallets, and notifications:** configure Stripe, Privy, venue credentials, Telegram, and Resend only for the features you enable. The template documents the relevant variable groups.

Keep `.env` and all provider and signing secrets out of git and browser-facing `NEXT_PUBLIC_*` variables.

### 5. Start the API and frontend

From the repository root, with the Python environment active:

```bash
python -m uvicorn server:app --app-dir app --host 127.0.0.1 --port 5000 --reload
```

In a second terminal, also starting from the repository root:

```bash
cd frontend
npm ci
npm run dev
```

Open [http://localhost:3000/desk](http://localhost:3000/desk).

The frontend proxies `/api/*`, `/ws/*`, and `/images/*` to `http://127.0.0.1:5000` by default. To use a different backend, set `API_PROXY_TARGET` in `frontend/.env.local` and restart Next.js. Leave `NEXT_PUBLIC_API_BASE_URL` unset for same-origin proxying. The frontend obtains Supabase's public configuration from the API, so it does not need a copy of the backend `.env`.

### 6. Check configuration and try a workflow

```bash
curl http://127.0.0.1:5000/api/config
curl http://localhost:3000/api/config
```

After configuration, both responses should report `ready: true`, an empty `missing_keys` list, and `auth.enabled: true`. These fields report basic model/memory configuration and public auth settings; verify provider access through the features you use.

1. Sign in and create or select a memory in the **Library**.
2. Open the **Desk**, choose **Shape**, and teach a preference such as “I prefer markets with explicit resolution criteria.” Inspect the resulting memory after graph processing completes.
3. Switch to **Brainstorm** and ask a research question, such as “Find prediction markets related to central-bank decisions.” Review the sources and market cards returned.
4. Open market cards in **Desk** chats for price and open-interest charts. Once agent access and the Blaxel services are configured, attach a trigger to a paper agent and inspect its runs, evidence, and decisions.

## Architecture

```mermaid
flowchart LR
    UI[Next.js web app] --> CP[FastAPI control plane]
    CP --> DB[Supabase Auth and operational ledger]
    CP --> ZEP[Zep memory graphs]
    CP --> VENDORS[Research and market providers]
    CP -->|Agent snapshots| DISPATCH[Event dispatcher]
    NEWS[NewsLiquid events] --> DISPATCH
    DISPATCH -->|Wake envelopes| WORKERS[Research and book workers]
    WORKERS -->|Scoped tool calls| MCP[Unified MCP]
    MCP --> VENDORS
    WORKERS -->|Run results and order intents| CP
    CP -->|Privy-backed execution| VENUES[Trading venues]
```

- **Control plane:** owns API workflows, persistent account and agent state, billing writes, and trade execution. Supabase stores the operational ledger; Zep holds semantic memory.
- **Event dispatcher:** maintains agent routes, snapshots, concurrency limits, and queues in memory, then sends work to the sandbox pool.
- **Worker runtime:** runs bounded load-context, reasoning, and decision stages. Research and book workers use separate fleets and return results to the control plane for persistence and execution.
- **Unified MCP:** exposes the tool catalog and enforces scoped capability tokens. Vendor credentials for worker research stay in this service; workers do not receive wallet signing keys or Supabase service-role credentials.

### Repository layout

```text
app/                         FastAPI routers, chat, graphs, billing, trading, treasury
frontend/                    Next.js App Router UI and browser clients
services/event-dispatcher/    Event routing, queues, and sandbox placement
services/orchestrator-worker/ Worker server and agent reasoning runtime
services/unified-mcp/         Tool server, manifest, client, and tool registry
packages/contracts/          Shared versioned DTOs and security contracts
packages/formatting/         Shared output formatting
packages/vendors/            Shared research and market-provider adapters
blaxel/                      Service Dockerfiles and Blaxel deployment manifests
supabase/                    Database migrations and Supabase configuration
tests/                       Unit, contract, and opt-in integration tiers
.agents/ops/                 Repeatable operator actions
docs/                        Architecture, testing, and product references
```

For design details, start with the [control plane](docs/Arch/Control_plane.md), [event dispatcher](docs/Arch/EventDispatcherService.md), [agent harness](docs/Arch/harness.md), and [sandboxes](docs/Arch/sandbox.md). The [trigger playbook](docs/TRIGGER_PLAYBOOK.md) and [CP pricing reference](docs/CP_PRICING.md) cover their respective workflows. Some references retain older paths and implementation notes; use the current source and deployment configuration when checking commands.

## Development

Run Python checks from the repository root so [`pytest.ini`](pytest.ini) supplies the shared-package and service import paths:

```bash
python -m pytest --collect-only -q
python -m pytest tests/unit tests/contract -q --durations=5
python .agents/ops/check_repo_hygiene.py
```

The fast suite is hermetic: it blocks external sockets and does not depend on `.env`, real credentials, or model output. Integration tests belong in `tests/integration/`, require explicit service setup, and are excluded from CI. See the [testing policy](docs/TESTING.md) and [integration-tier guide](tests/integration/README.md).

For frontend changes, run from `frontend/`:

```bash
npx next typegen
npx tsc --noEmit
npm run lint
```

CI runs the Python gate and frontend typecheck. ESLint is available locally but is not currently a CI gate. The [pre-commit hook](.githooks/pre-commit) runs collection, the fast suite, and repository hygiene; do not bypass it.

Before contributing, read [`AGENTS.md`](AGENTS.md) and the relevant architecture references. Match tests to the repository's tiers and existing file map. Agents must treat `docs/` as read-only.

## Deployment

- **API:** AWS Elastic Beanstalk. [`deploy-backend-eb.yml`](.github/workflows/deploy-backend-eb.yml) tests and deploys matching changes on `main` and `development`; [`Procfile`](Procfile) defines the entrypoint and shared-package import paths.
- **Frontend:** AWS Amplify, with `frontend/` as the application root. [`amplify.yml`](amplify.yml) installs Node.js 22, runs `npm ci`, and builds Next.js.
- **Agent infrastructure:** Blaxel hosts Unified MCP, the event dispatcher, and the worker sandbox image. Deployment manifests live in [`blaxel/`](blaxel/); use the [documented operator actions](.agents/ops/README.md) to deploy and provision the pool.

Set the API's `FRONTEND_URL` and `CORS_ORIGINS` to the frontend origin, and the frontend's `API_PROXY_TARGET` to the API origin. Voice requires WebSocket forwarding to `/ws/*`. Configure research-provider keys separately on the control plane and Unified MCP according to the tools each runs.

Live execution is explicitly armed by the server settings in [`.env.example`](.env.example) and [`app/trading/config.py`](app/trading/config.py). Additional venues require `LIVE_TRADING_VENUES` and their own funding and credentials. Use the wallet provisioning actions in the operator guide before enabling live agents.

## Help

- **API unreachable or proxy errors:** check that the API is listening on port 5000, then compare the two `/api/config` requests above. Check `API_PROXY_TARGET` and restart Next.js after changing it.
- **Missing configuration or sign-in unavailable:** inspect `missing_keys` and `auth` in `/api/config`. Check Supabase settings, email verification, and OAuth redirect URLs.
- **Missing market charts:** check provider credentials, database migrations, and the market demand worker. The worker is off when `CONDUENCE_ENV` is empty unless explicitly enabled.
- **Agent access denied or no runs:** check account approval, agent/trigger status, dispatcher connectivity, worker-pool capacity, and CP balance when billing enforcement is enabled.
- **Voice unavailable:** check Deepgram credentials, the configured voice model deployment, Cartesia settings if enabled, and WebSocket proxy support.

Report bugs and request features through [GitHub Issues](https://github.com/ConduenceAi/Conduence/issues). Include reproduction steps, the relevant app surface, and sanitized errors. The repository is maintained by [ConduenceAi](https://github.com/ConduenceAi).

## License

MIT. The repository does not yet include a standalone `LICENSE` file with the full license text and copyright notice.
