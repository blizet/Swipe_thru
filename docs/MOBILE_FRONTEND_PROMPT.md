# Build the Conduence mobile frontend (frontend only, mock data)

You are working in the Conduence monorepo. Build the complete mobile web app described in `Conduence_am_eth.md` (repo root) as a Next.js PWA under `/mobile`. Read that file first: sections 1–12 are the product decisions, and "Still open" lists undecided items you must put behind flags (see "Feature flags").

This task is **frontend only**. Do not call `/api/*`, do not edit anything under `app/`, `services/`, `packages/` or `supabase/`, and do not add dependencies. All data comes from typed mocks behind a data-source interface that will later be swapped for the real API.

## 1. Ground rules

- **Edit only:**
  - `frontend/app/mobile/**`
  - `frontend/components/mobile/**`
  - `frontend/lib/mobile/**` (new)
- **Do not touch:** desktop routes and components, `frontend/components/AppProviders.tsx` (it already renders `/mobile*` without auth or shell — keep that bypass), `frontend/lib/api.ts`, `frontend/lib/auth.tsx`, `frontend/public/sw.js`, `frontend/public/manifest.webmanifest`.
- **Stack:** Next 16 App Router, React 19, TypeScript strict, `lucide-react` icons, CSS Modules. No new npm packages: no framer-motion, chart library, SWR or React Query. Animate with CSS transitions and pointer events, and draw charts as hand-written SVG (the repo's existing pattern).
- **Conventions:**
  - `"use client"` only on interactive components; route `page.tsx` files stay server components that render a client screen.
  - Named exports. Props typed as `type XProps = {…}`, with JSDoc on non-obvious props.
  - Path alias `@/*` maps to `frontend/*`. Use `cn()` from `@/lib/utils`.
- **Reuse, don't duplicate:**
  - Types from `@/lib/types` (`Agent`, `AgentTrigger`, `TriggerState`, `OpenMarket`, `OpenMarketLive`, `ClosedTrade`, `PositionStatistics`, `AgentBankroll`, `OrchestratorDecision`, `OrchestratorRun`, `EvidenceItem`, `GraphNode`, `GraphEdge`, `TreasuryPortfolio`). `MarketCard` is in `@/components/chat/ChatMessage` (line ~54).
  - Formatters from `@/lib/format` (`formatUsd`, `formatSignedUsd`, `formatPct`, `formatSignedPct`, `toEpochMs`).
  - Position helpers from `@/lib/agents/positionStatus` (`positionTag`, `positionTagLabel`, `positionPayout`, `sidePrice`).
  - Do **not** import desktop UI components (`components/desktop/**`, `components/reasoning/**`, `MarketDetailModal`): they are styled for desktop. Read them for logic and field usage only.

## 2. Design system

- Keep the visual language of the existing prototype (`components/mobile/SwipeMarketApp.module.css`): a light, airy blue-grey palette, white rounded cards, soft shadows and a blue chart stroke.
- Move every color, radius, shadow, spacing and duration into **one token file**: `components/mobile/tokens.module.css`, using a `.root` class with CSS variables such as `--m-bg`, `--m-surface`, `--m-ink`, `--m-muted`, `--m-line`, `--m-accent`, `--m-yes`, `--m-no`, `--m-danger`, `--m-radius-card`, `--m-shadow-card`, `--m-dur-fast`. No hex literals anywhere else. Reuse the global motion tokens `--ease-out` and `--duration-*` and the font `var(--font-sans)` from `app/globals.css`.
- **Layout:**
  - Mobile-first at 360–500px. The app column is `min(100%, 500px)`, centered on wider screens.
  - Use `100dvh` and `env(safe-area-inset-*)`.
  - Touch targets are at least 44px.
  - Respect `prefers-reduced-motion`.
- **Shared primitives** in `components/mobile/ui/`: `MobileShell` (header + scroll area + bottom nav), `TopBar`, `BottomNav`, `BottomSheet` (drag-to-dismiss, focus-trapped, Esc closes), `Toast` and `UndoToast` (with countdown), `Chip`, `Segmented`, `Slider` (labelled range), `Stat`, `PnlText` (signed and colored), `Sparkline` and `PriceChart` (SVG), `EmptyState`, `Skeleton`, `ErrorState`, `ConfirmDialog`, `Avatar`, `Countdown`.
- Every screen has loading (skeleton), empty and error states. The mock source must be able to produce each one (see section 4).
- **Accessibility:**
  - Every swipe has button equivalents (✕ Skip, ✓ Buy, ☆ Save) and keyboard shortcuts (←, →, S).
  - Use ARIA labels and live regions for toasts.
  - Sheets and dialogs move focus correctly.
  - Color is never the only signal: YES/NO and PNL sign also use text or icons.

## 3. Routes and navigation

The header follows the spec: notifications bell (with unread badge), Conduence wordmark (`/images/mobile-wordmark.png`), profile avatar. The bottom nav has five tabs: **Home, Explore, Baskets, Positions, Profile**.

| Route | Screen |
|---|---|
| `/mobile` | Home swipe feed |
| `/mobile/notifications` | Notification inbox |
| `/mobile/events/[eventId]` | Event review: all markets for one event, place or skip all |
| `/mobile/markets/[conditionId]` | Market detail |
| `/mobile/agent` | Active agent configuration (view and edit) |
| `/mobile/agent/triggers` | Triggers list |
| `/mobile/agent/triggers/[triggerId]` | Events received and markets analysed for a trigger |
| `/mobile/agent/triggers/[triggerId]/edit` | Edit trigger |
| `/mobile/agent/memory` | Memories attached to the agent |
| `/mobile/agent/memory/shape` | Shape builder (build or edit the thesis) |
| `/mobile/thesis` | Current thesis, assumptions, version history, per-version PNL |
| `/mobile/thesis/versions/[version]` | One version: assumptions diff and its positions |
| `/mobile/positions` | Open and closed positions, PNL |
| `/mobile/watchlist` | Saved markets |
| `/mobile/explore` | Social discovery |
| `/mobile/theses/[thesisId]` | A published thesis (another user's), with comments and challenges |
| `/mobile/theses/[thesisId]/remix` | Remix flow |
| `/mobile/theses/[thesisId]/challenge` | Challenge flow |
| `/mobile/baskets` | Baskets: mine, backed, discover |
| `/mobile/baskets/new` | Create basket/vault |
| `/mobile/baskets/[basketId]` | Basket/vault detail |
| `/mobile/baskets/[basketId]/deposit` | Deposit flow |
| `/mobile/baskets/[basketId]/trade` | Creator's vault swipe feed |
| `/mobile/u/[handle]` | Public profile |
| `/mobile/profile` | Own profile |
| `/mobile/settings` | Account, privacy, spending limits, notifications |

Reasoning, memory peek, trigger peek and comments open as **bottom sheets** over the current screen, not as routes. Each sheet has a "See all" link to the full route.

## 4. Data layer (`frontend/lib/mobile/`)

- `types.ts`:
  - Re-export the reused types from `@/lib/types`.
  - Define new types for features with no backend yet. Each one gets a JSDoc line saying it has no backend yet.
- **New types (minimum set):**
  - `FeedCard`: a union of `MarketRecommendationCard | DeviationCard | EventPromptCard`.
  - `MarketRecommendationCard`:
    - Market and venue: `id`, `conditionId`, `title`, `platform: "Polymarket"`, `image?`, `yesPrice`, `noPrice`, `volume24h`, `liquidity`, `resolvesAt`, `priceHistory: [ts, price][]`.
    - Smart money: `{ netFlowUsd, smartWallets, topWalletLabel?, side }`.
    - Agent recommendation: `recommended: { side, entryPrice, stakeUsd, estimatedProbability }`, `risk: { exitPlan: ExitRule[] }` (the same shape as `exit_plan`; SL is required, TP is optional), `holdingPeriodEndsAt`.
    - Provenance: `agentId`, `triggerId`, `eventId`, `decisionId`, `thesisVersion`, `quotedAt`, `basketId?`.
  - `SwipeAction`: `{ cardId, action: "buy" | "reject" | "save", customization?, at }`.
  - `CardCustomization`: `{ stakeUsd, entryPrice, side, estimatedProbability, stopLoss, takeProfit | null }`.
  - Thesis types: `Thesis`, `ThesisVersion`, `Assumption` (`{ id, text, direction, linkedEventId?, evidenceFor, evidenceAgainst, weight }`).
  - `DeviationCard`: `{ thesisId, assumptionId, deviationPct, evidenceCount, suggestedText }`.
  - Event types: `AgentEvent` (headline, source, receivedAt, triggerId, markets: `MarketRecommendationCard[]`), `MobileNotification` (a discriminated union, see 5.3).
  - Limits: `SpendingLimits` (`dailyCapUsd`, `perPositionCapUsd`, `perEventBudgetUsd`, `spentTodayUsd`).
  - Social types: `PublicProfile`, `Follow`, `Post` (thesis, remix or challenge), `Comment`, `Like`.
  - Basket types: `Basket` (vault, term, fee, creator stake, TVL, deposit window, status), `BasketDeposit`, `BasketProposal` and `Vote` (collaborative), `Settlement`.
- **Shape fidelity.** Fixtures for existing endpoints must match the real payloads exactly, so that wiring later is a swap and not a rewrite:
  - **Timestamps differ by object.** Agent config and positions use epoch **ms**. Trigger links and graphs use epoch **seconds** (float). Decisions, runs, evidence, rules and trigger states use **ISO strings**. Normalize to ms only inside hooks, never in fixtures.
  - **Side casing differs.** Decisions use `"YES" | "NO"`; positions (`simulation.side`) use `"yes" | "no"`.
  - **Prices are 0–1 fractions.** `simulation.entry_price` is always the YES price. `exit_plan` is `{ type: "take_profit" | "stop_loss", threshold, description }[]`, with the threshold a 0–1 price on the **held side**. An empty `exit_plan` means "rides to resolution". Display prices in ¢ in the UI, but store them as 0–1.
  - **Reuse `OrchestratorState`** from `@/lib/types` for the `/state` response. It covers agent, thesis, triggers, `trigger_states`, rules, `positions.open/closed` (each with `simulation` and an optional `live` overlay), statistics, bankroll, decisions, runs and evidence.
  - **Market endpoints can return `202 { pending: true }`** on a cache miss. The mock must be able to produce that, and the UI must show a pending state. Charts are double-nested: `candlesticks.candlesticks[{ end_period_ts, price: { close } }]`.
  - **Treasury amounts are six-decimal dollar strings**, not numbers.
  - **No TypeScript types exist** for smart-money activity items (`condition_id, title, market_slug, smart_wallet_count, smart_volume, smart_realized_pnl, smart_total_pnl, avg_smart_roi, avg_smart_win_rate, net_buyers_pct`), leaderboard wallets (`address, display_name, rank, realized_pnl, total_pnl, volume, roi, win_rate, trades, profit_factor, trading_styles { primary_style, labels, flags }, entry_edge`), `/api/memories` items (`id, summary, label, name`) or `/api/profile` (`{ avatar_id }`). Define these in `lib/mobile/types.ts` with exactly these field names.
  - **Agent SSE frames** are change signals only: `run_persisted`, `position_committed`, `position_closed` and `execution_outcome`. The mock can emit them on a timer to drive "new activity" UI.
  - **Error payloads** are `{ error: string }`.
- `source.ts`: a `MobileDataSource` interface with async methods grouped by area (feed, swipes, events, agent, triggers, memory, thesis, positions, watchlist, notifications, social, baskets, profile, settings). Put a JSDoc on every method naming the real endpoint it will wire to when one exists, for example `/** Wires to GET /api/agents/{id}/state */`, or saying "no backend yet".
- **Endpoints to name in those JSDocs:**
  - Agents: `GET /api/agents`, `GET /api/agents/{id}/state`, `GET /api/agents/open-markets`, `GET /api/agents/{id}/decisions?trigger_id=`, `PATCH /api/agents/{id}`, `POST /api/agents/{id}/pause|resume`, `POST /api/agents/{id}/positions/{position_id}/close`.
  - Triggers: `GET /api/triggers`, `PATCH /api/triggers/{id}`, `GET /api/triggers/{id}/events|runs|evidence`.
  - Markets: `GET /api/markets/detail|charts|open-interest`, `GET /api/smart-money/activity`, `GET /api/leaderboard`.
  - Memory and money: `GET /api/graph`, `GET /api/graphs`, `GET /api/treasury/portfolio`, `GET /api/profile`.
  - Live updates: SSE `GET /api/agents/{id}/events`.
- `mock/`:
  - **Fixtures:** one active agent with two triggers; one thesis with three versions and six assumptions; about 12 recommendation cards across crypto, economics, politics, sports and world, with realistic prices and SVG-ready histories; 3 events; 15 notifications covering every type; 8 open and 12 closed positions spread across versions; 6 public profiles; 10 posts with comments; 4 baskets in different states (collecting deposits, trading, ending soon, settled).
  - **`mockSource`:** implements `MobileDataSource` with 150–400ms simulated latency and in-memory mutation, so a swipe, follow, deposit or edit persists for the session. Keep that state in a small store using `useSyncExternalStore`.
  - **Scenario switch:** `?mock=empty`, `?mock=error` or `?mock=slow` force every screen into that state, for review.
- `hooks.ts`: thin hooks over the source (`useFeed`, `useAgent`, `useThesis`, `usePositions`, `useNotifications`, `useBasket`, …), each returning `{ data, loading, error, refresh }`.
- `MobileDataProvider` (client) at `app/mobile/layout.tsx` provides the source. Selecting the source is a single line (`NEXT_PUBLIC_MOBILE_DATA`, default `mock`). Do not implement a live source; leave a `liveSource.ts` stub that throws `"not wired"`, so the swap point is obvious.
- `flags.ts`: `MOBILE_FLAGS` for undecided items, each with a comment pointing to "Still open" in the spec:
  - `allowSideFlip` (default true, with a warning)
  - `allowLimitEntry` (entry price below market rests as a limit; default true)
  - `showEstimatedProbability` (default true)
  - `notificationPlaceAction: "best" | "all"` (default `"best"`)
  - `undoSeconds` (default 3)
  - `allowSlEditAfterEntry` (default false)
- `validation.ts`: a pure `validateOrder(customization, card, limits, portfolio)` that returns typed errors. It mirrors the backend checks the real API will enforce:
  - Stake ≥ $1 venue minimum, ≤ per-position cap, ≤ remaining daily cap and per-event budget, ≤ free cash.
  - SL required and strictly below the entry price on the chosen side.
  - TP, when set, strictly above entry.
  - Market not resolved; not already held.
  - The quote is stale if more than 60s old **or** the mock price moved more than 2¢. When stale, the card refreshes its quote instead of failing.

## 5. Screens and behaviour

### 5.1 Home feed (`/mobile`)

- A card stack with the top card interactive and the next one peeking behind it.
- Pointer-event swipe: the card follows the finger and tilts slightly. Past an 80px threshold, show a YES-BUY or SKIP stamp. Snap back below the threshold.
- **Card content, top to bottom:**
  1. Market header: icon or image, category, title, platform badge "Polymarket".
  2. Price chart with a YES/NO legend, 24h change, volume, and the resolution date labelled "Resolves …". Show the resolution date separately from the holding period.
  3. **Smart money** row: net flow, number of smart wallets, dominant side. Tapping it opens a sheet listing top wallets (mock leaderboard rows).
  4. **One row, two columns** (per the spec):
     - Left, **Recommended position**: side, quote (¢), stake ($), and agent confidence.
     - Right, **Risk management**: SL (always shown), TP or "Holds to resolution", holding period countdown.
     - Each column expands into the **customization section**: sliders for stake (default = agent amount), entry price, side, estimated probability, TP with a "None" toggle, and SL (required, cannot be cleared).
     - Run `validateOrder` live and show inline errors.
     - If the entry is below market and `allowLimitEntry` is on, show "Rests as a limit order".
     - A flipped side shows "Against your agent's recommendation".
  5. A small line: "Price can gap past your stop loss."
  6. A thesis-version chip ("Thesis v2"); tapping it goes to `/mobile/thesis`.
  7. **Footer agent bar:** active agent avatar and name (goes to `/mobile/agent`), plus three buttons: **Memory**, **Trigger**, **Reasoning**. Each opens a bottom sheet:
     - **Memory sheet:** the memories that produced this card.
     - **Trigger sheet:** the triggering event headline and its other markets.
     - **Reasoning sheet:** `reasoning_summary`, estimated vs market probability, edge, and supporting vs contradicting evidence counts with expandable evidence items (`EvidenceItem`).
- **Right swipe or ✓:**
  - Run `validateOrder`. On errors, bounce back and open the customization section focused on the error.
  - If valid, show an `UndoToast` with a `MOBILE_FLAGS.undoSeconds` countdown ("Order places in 3s · Undo"). Only when the countdown ends does the mock record the position.
  - Then re-check staleness. If the price drifted, show "Price moved — review new quote" and return the card with the new quote.
- **Left swipe or ✕:** reject; the card leaves. **☆:** save to watchlist.
- **Deviation card:** appears in the stack when the mock thesis crosses 25% on an assumption with at least 5 pieces of evidence. It shows:
  - the drifting assumption, the deviation %, and the evidence count with a for/against bar;
  - the suggested rewrite;
  - actions **Keep current thesis**, **Update to v(n+1)** (opens a diff editor sheet; committing creates the new version) and **Remind me later** (cooldown).
- **Event prompt card:** "New event: … · 4 markets", which opens `/mobile/events/[eventId]`.
- **Spending meter** in the feed header area: "$X of $Y today". When the cap is reached, the feed shows a capped state.
- **Empty feed:** if there is no thesis, the empty state links to the Shape builder. If the feed is caught up, offer "Check watchlist" and "Explore".

### 5.2 Event review (`/mobile/events/[eventId]`)

- Event headline, source, time and trigger name.
- A vertical list of compact market cards. Each has its own buy (with customization) and skip.
- A sticky footer with **Place all** (or **Place best market**, per `notificationPlaceAction`) and **Skip event**.
  - Place all: one confirmation dialog listing total stake versus caps, then a single undo countdown.
  - Skip event: removes these cards from the home feed.

### 5.3 Notifications (`/mobile/notifications`)

- Grouped by Today / Earlier, with unread dots and a mark-all-read action.
- Types, each with its own icon and copy:
  - `new_event`: markets list, with inline **Place** and **Skip** actions.
  - `sell_executed`: SL hit, TP hit, holding period ended or market resolved. Informational, with realized PNL.
  - `sell_confirm`: discretionary agent exit. **Confirm sell** and **Hold** buttons, plus a countdown to automatic execution.
  - `deviation`
  - Social: `follow`, `comment`, `like`, `remix`, `challenge`.
  - Baskets: `basket_deposit`, `basket_term_ending`, `basket_settled`, `basket_proposal`.
- Tapping a notification deep-links to its screen.

### 5.4 Market detail (`/mobile/markets/[conditionId]`)

- A larger chart with 1D/1W/1M/All ranges, an open-interest sparkline, and liquidity and volume stats.
- The smart-money section and the resolution rules text.
- Your position, if held: entry, mark, PNL, SL and TP, holding period, and a close button with confirmation.
- Agent decisions on this market.
- Buy (opens the same customization sheet) and save to watchlist.

### 5.5 Agent (`/mobile/agent` and children)

- **Agent config:**
  - Name, status (Active/Paused toggle), and trading mode shown read-only as Paper/Live.
  - Model, tools list (`tool_access`), max slots, bankroll (starting capital, deployed, free cash, equity).
  - Risk preferences (default stake, default SL distance, default holding period).
  - Spending limits (daily, per position, per event).
  - Attached memories and triggers, each linking to its screen.
  - Edit mode with validation and Save/Cancel; saving mutates the mock.
- **Triggers list:** name, source type (news/market/X/wallet), status, last fired, and wins/losses/PNL from `TriggerState`.
- **Trigger detail:** a timeline of every event received. Each event expands to show the markets the agent analysed, with its decision action (`enter_position`, `avoid_market`, `ignore_event`…), probabilities and whether the user bought. An **Edit** button goes to the edit route.
- **Trigger edit:** a form mirroring `AgentTrigger` fields (name, keywords, source bindings, thesis text, entry/exit confidence and conviction thresholds, expiry, Telegram notify), plus a lifecycle control (active, paused, archived).
- **Memory:**
  - The memories attached to the agent, filterable by "produced markets for event X".
  - Show them as a clustered node view (SVG bubbles grouped by node type, with edges as light lines) and as a list.
  - Tapping a node opens a sheet with its facts and connected nodes, plus Edit and Forget (with a confirmation).
  - A prominent **Shape** button opens the Shape builder. There is no Brainstorm on mobile; show "Brainstorm is available on web" as a small note.
- **Shape builder:**
  - A guided flow: (1) type the thesis, or tap a mic button that shows "Dictation coming soon"; (2) the agent proposes assumptions (mock); (3) edit the assumptions as cards (text, direction supports/opposes, linked event), then add, remove or reorder them; (4) review and save.
  - Saving creates v1, or a new version when editing.

### 5.6 Thesis (`/mobile/thesis`)

- The current version's text and assumptions. Each assumption shows an evidence bar (for vs against) and its deviation %.
- Version history V1…Vn, with date, a change summary and **per-version PNL** (realized and unrealized, plus win rate). Positions stay attributed to the version they were entered under.
- The version detail page shows the assumptions diff against the previous version, and the positions entered under that version.

### 5.7 Positions (`/mobile/positions`) and Watchlist

- **Positions:**
  - Segments Open / Closed.
  - A summary: total PNL, realized, unrealized, win rate.
  - Each row: market, side, entry → mark, PNL, SL/TP, holding-period countdown, version chip and status tag (via `positionTag`).
  - A row opens market detail. A manual close is allowed for personal positions, with a confirmation.
- **Watchlist:** saved markets with live mock price and change, a **Buy** action that opens the customization sheet, and remove.

### 5.8 Social

- **Explore:**
  - Tabs: Theses, Remixes, Challenges, Baskets.
  - Each post card has author, thesis title, top assumptions, linked markets, author's real-money PNL, and like, comment, share and remix counts and buttons.
  - Follow buttons inline. A search field with category chips.
- **Published thesis page:** the full thesis, its version history, a comment thread (sheet), challenges listed under it, and actions Remix and Challenge.
- **Remix:** copy the assumptions into an editable Shape-style editor and attach the result to your own agent. A note says remixed markets are **buy-only** and your agent owns the exits. A remix does not follow the original's new versions; it shows a banner "The original changed — review diff".
- **Challenge:** an opposing summary, counter-assumptions and proposed markets, posted as a reply.
- **Comments:** threaded one level, with like, report and delete on your own comments.
- **Share:** use `navigator.share` with a copy-link fallback.

### 5.9 Baskets and vaults

- **Baskets home:** Mine / Backed / Discover. Each card shows the thesis title, creator, TVL, creator's own stake, term countdown, status, fee % and number of depositors.
- **Create:**
  - Pick the thesis (must have one).
  - Term preset (7, 14 or 30 days), deposit window (until first trade, or 24h).
  - Fee % (slider capped at 20%, labelled "on net profit at settlement").
  - Required creator deposit (minimum shown).
  - Liquidity notice, then a review step.
  - Copy notes that the thesis and agent settings freeze for the term, and that a new view means a new basket.
- **Detail:**
  - Header stats: TVL, creator stake, depositors, term progress, status.
  - The **thesis always visible**.
  - Open and closed vault positions with PNL.
  - Activity feed.
  - Contributors list.
  - **Collaborative** section: proposals to add markets, with up/down votes and a discussion thread.
- **Deposit:** amount with a share preview, the terms (no early exit, the fee, the term end), an acknowledgement checkbox and confirmation. Blocked when the deposit window is closed.
- **Creator trade feed:** the same swipe card, but the stake is set as a **% of vault capital**, capped by a mock "max % of book depth". Copy: "Places one order for the whole vault."
- **Settled state:** realized PNL, creator fee paid, and each depositor's payout.

### 5.10 Profile and settings

- **Own profile:**
  - Avatar, handle, followers and following.
  - **Total PNL** (real money only, with a label saying so), win rate, published theses, remixes, baskets created and backed.
  - Edit profile.
- **Public profile:** the same data read-only, with Follow/Unfollow.
- **Settings:**
  - Account.
  - Privacy: PNL public (default on), publish theses (opt-in), show activity after entry only.
  - Spending limits.
  - Notification preferences per type.
  - Linked Telegram (display only).
  - Sign out (no-op in the mock).

## 6. Deliver in phases

Run the typecheck after every phase and fix it before moving on.

1. Foundation: tokens, UI primitives, shell and bottom nav, `lib/mobile` types, fixtures, source, hooks, flags, validation, provider, and the route skeletons with placeholder content.
2. Home feed: card, swipe, customization, undo, the footer sheets (memory, trigger, reasoning), smart money sheet, deviation card, spending meter. This replaces the old `SwipeMarketApp`; delete its unused CSS classes.
3. Notifications and event review.
4. Agent, triggers, memory and the Shape builder.
5. Thesis and versions, positions, watchlist, market detail.
6. Profile and settings.
7. Social: explore, published thesis, comments, remix, challenge, follow.
8. Baskets and vaults: home, create, detail, deposit, creator trade feed, collaboration, settlement.

## 7. Acceptance criteria

- `cd frontend && npx next typegen && npx tsc --noEmit` passes. This is the CI gate.
- `npx eslint app/mobile components/mobile lib/mobile` reports no errors in the new files. The repo-wide lint backlog is out of scope.
- `npm run build` succeeds.
- No `fetch("/api…")` and no `apiFetch` anywhere under the three mobile folders. No new dependencies in `package.json`.
- No hex color literals outside `components/mobile/tokens.module.css`.
- Every route in section 3 renders loading, empty and error states with `?mock=slow|empty|error`.
- Every swipe action has button and keyboard equivalents, and there are no console errors or hydration warnings.
- **Demo walkthrough works end to end at 390×844:**
  1. Build a thesis in Shape.
  2. A new-event notification arrives.
  3. Open the event and place the best market, or open it and skip.
  4. In the feed, customize the stake and SL on a card, swipe right, and watch the undo countdown place the order.
  5. Swipe left on another card.
  6. The deviation card appears; commit v(n+1). The thesis page shows per-version PNL.
  7. Create a vault, deposit as a second mock user (a user switcher in settings, mock only), and trade from the creator feed.
  8. Settle and see the creator fee and payouts.
- In your final summary, list every `MOBILE_FLAGS` default you chose and any spec ambiguity you resolved yourself.

