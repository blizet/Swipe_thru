# Conduence mobile: product notes

**What it is:** a swipe-based app for building and running a prediction-market thesis on Polymarket. An agent applies the thesis, and a vault layer lets other people back a trader's thesis with real capital. It's a hackathon project.

Status markers used below: **Decided** means confirmed. **Proposed** means a suggestion that is not yet confirmed. **Open** means undecided.

---

## 1. Core loop

Build a thesis in Shape → triggers detect events → the user gets a notification with candidate markets → swipes refine the thesis and place orders → the agent manages exits → a deviation card offers a new thesis version.

## 2. Thesis and swipes (Decided)

- **Shape mode builds the thesis.** On mobile, Brainstorm is replaced by swipes. Web keeps Brainstorm.
- **On a trade recommendation, right swipe means buy intent, and the order is placed.** Left swipe rejects. Social discovery cards use a separate right-swipe action described below.
- **The amount is customizable on each card.** Every card has a customization section, so the user sets the stake to suit them. The agent's sized amount is the default, so a swipe without edits stays one gesture.
- **Card customization fields:** the prototype ([SwipeMarketApp.tsx](frontend/components/mobile/SwipeMarketApp.tsx)) exposes entry price, side (YES/NO), stake, estimated probability, take profit and stop loss. Only the stake is confirmed as a decision; see "Still open" for the rest.
- **Versioning:** positions stay attributed to the thesis version they were entered under, which gives per-version PNL.
- **Deviation:** once a thesis drifts more than 25%, a card offers the next version.

## 3. Positions and risk (Decided)

- **Users decide when to buy, and the agent decides when to sell.**
- **SL is required on every position and comes from the current implementation.**
- **TP is optional.** The agent can hold to resolution.
- **Holding period** is the time limit on an opened position.
- **Agent sell notifications** are part of the flow.

## 4. Notifications (Decided)

- A new event sends a notification with a list of markets.
- The "place or skip the whole event" action exists only when acting from the notification. In the feed, swipes are per market.

## 5. Screens (from the original notes)

- **Home:** header with notifications, logo and profile; the market card with name, smart money, recommended position and quote, and risk management; footer with the active agent's memory, trigger and reasoning.
- **Agent configuration:** reached by tapping the agent.
- **Trigger:** shows the events received and markets analysed, with an edit option.
- **Memory:** the memories tied to the agent, with a visual way to browse them.
- **Profile:** follow users and see their PNL and public information. Generally it shows total PnL.

## 6. Baskets and vaults (Decided)

- **A basket works like a vault.** Contributors deposit money into the basket's vault, and it's used for the basket's positions. The creator keeps a small fee.
- **Contributors are betting on the trader**, not just the agent. Agents run on the owner's thesis.
- **The creator's swipe-right plus buy tap places the order** for the whole vault. New positions are entered on the complete capital, so nobody is front-run.
- **Baskets have a time limit.**
- **A basket's thesis is always visible to its depositors.**
- **Anyone can create a vault at any time.**
- **No legal structure is needed for the hackathon.**

## 7. Audience (Decided)

All Polymarket users, not only experienced traders.

## 8. Proposals (Proposed, not confirmed)

- **Deviation per assumption.** Each card tests one assumption, a swipe is evidence on it, and the update card names the drifting assumption.
- **Swipes accumulate, but only a deliberate commit creates V2.** That matters most for vaults, where a V2 also notifies depositors and opens a withdrawal window.
- **An undo window of a few seconds** after a right swipe, since it now moves money.
- **The notification's "place" action buys the single best market**, not all of them, because markets in one event are highly correlated.
- **Basket term details:** a few presets, deposits until the creator's first trade or a short window, no early exit, and the fee paid once at settlement on realized profit.
- **Safeguards:** show the creator's own deposit, and have a wind-down if the creator goes inactive.
- **Card copy** that says the price can gap past the SL.
- **Social order:** follow and profile PNL first, then remix as onboarding. Challenge and collaborative baskets come last.

## Social discovery and memory analysis (New idea)

- **Discovery feed:** While scrolling, users see public positions from other traders, including people they do not follow, and public baskets. Favor positions currently in profit while including a varied selection of traders. Show the position's side, market, entry and current price, and current PNL where available; label PNL as a snapshot, not a guarantee. Respect each user's and basket's visibility settings.
- **Right swipe on social content:** Save the idea for analysis, not as a buy order. Prompt the user to select one of the memories attached to their agent; if there is only one, it can be preselected. Make the card type and action clear so this gesture is distinguishable from the right swipe on a trade recommendation, which places an order.
- **Agent trigger:** The selected social position or basket becomes the trigger for the agent to analyze the exact shared position against the selected memory and its thesis. Preserve the source and the selected memory, but use the viewer's own thesis and current market information rather than adopting the original trader's reasoning. For a basket, analyze its visible thesis and constituent positions where available; flag missing or stale details.
- **Result:** Explain whether the position fits or conflicts with the selected thesis, why, and any relevant risks or changed prices. The agent may recommend a trade or no trade. A trade requires a separate recommendation card and the existing user-approved buy flow; saving social content alone never places an order or deposits into a vault.
- **Memory changes (proposed):** Save the source as linked evidence in the chosen memory; do not silently rewrite its thesis or create a new thesis version. Any substantive thesis change follows the existing user review and commit flow.

**Open details:** How strongly should the feed favor profitable positions, and should a right swipe add linked evidence immediately or only after the user reviews the analysis? Which basket details and position-level PNL can creators choose to make public?

## 9. Build implications

Taken from the backend analysis.

- Polymarket only, with the existing custodial wallet signed by Conduence.
- Add a `thesis_version` stamp on positions. Today positions store only `trigger_id`, so per-version PNL is not possible yet.
- Make TP optional and add a holding-period field. Today the stop watcher enforces SL from `exit_plan`, and TP lives in the same list.
- Add a swipe-driven entry path, since the agent currently opens positions on its own through the execution intent outbox.
- Add a vault wallet per basket with share accounting. Nothing like this exists in the backend; treasury accounts are per user.
- Auto-buy stays a possible later opt-in, not part of v1.
- No swipe or interaction log exists yet. Deviation detection and behaviour learning depend on it.
- No social tables exist yet (follow, like, comment, remix, challenge, basket). A discovery feed also needs public-content and visibility controls, position and basket snapshots, ranking, links from saved content to a selected memory, and a social-content analysis trigger.
- **Mobile stack:** the mobile app is a Next.js 16 / React 19 PWA at `/mobile` (standalone manifest, service worker registered). Neither the service worker nor the backend has push notifications; only Telegram and the in-app event stream exist. Push means adding Web Push (VAPID keys, a sender, a service-worker handler). On iOS, web push works only after the user adds the app to the home screen.
- **Thesis today:** `/api/agents/{id}/state` takes the thesis from the first trigger's `thesis_text` (falling back to the trigger name). An agent can hold several triggers, and Brainstorm keeps its own separate `thesis_versions`. There is no single source of truth per agent yet.
- **TP is currently mandatory:** the worker vetoes any entry without both TP and SL (`missing_exit_levels`). Optional TP needs that veto changed to require SL only.
- **Paper SL is not enforced:** the stop watcher only handles live positions. In paper mode the SL is left to the agent's judgement.
- **Agent access is approval-gated** (`require_agent_access`), which blocks the "all Polymarket users" audience until it is auto-approved or whitelisted.
- **Card customization needs server-side validation.** Every user-edited value must pass the same checks as an agent entry: SL below entry (an existing veto), stake at or above the venue minimum, the spending caps, free capital and concentration.
- **Entry price below market is a new order type.** Today entries are taker orders with a slippage ceiling (`TRADING_MAX_SLIPPAGE_BPS`). A user-set entry price below the market would be a resting limit buy, which needs an expiry, cancellation and partial-fill handling.

## 10. Still open

- Fee size and who sets it.
- Basket term presets and the deposit window.
- Whether depositors can set their own max loss.
- The inactivity period for wind-down.
- Whether users can adjust the SL after entry. The card already lets them set it at entry.
- What the notification's "place" action covers: best market only, or all.
- The numbers for the daily spend cap and per-position cap. The prototype's $1–$100 stake slider could serve as the per-position cap for the demo.
- Which card fields stay besides stake:
  - **Side flip:** buying the opposite side contradicts the agent's thesis. The agent's thesis-based exit logic could then sell the position straight away. Either disable the flip, or have the agent manage flipped positions only through SL, TP and holding period.
  - **Entry price:** keep it only if resting limit buys are in scope (see Build implications).
  - **Estimated probability:** nothing consumes it yet. It could feed the deviation measure, or be dropped.
  - **TP:** the slider always has a value. Optional TP needs a "none" choice that shows "Holds to resolution".
- How customization works in a vault: the creator's stake should be a share of vault capital, not a dollar amount.
- One thesis per agent in v1: limit an agent to one trigger, or add a thesis entity.
- Push approach: Web Push on the PWA, with Telegram as the demo fallback.

## 11. Suggested hackathon demo

1. Build a thesis in Shape.
2. A news event triggers a notification.
3. Swipe right to buy, with SL shown, and swipe left on another.
4. A deviation card offers V2.
5. Open a vault with a term, deposit from a second user, and show the creator's swipe buying for the whole vault.
6. Settle and pay the creator's fee.

## 12. Risks and resolutions (Proposed)

The gaps found in review, with proposed answers. None are confirmed except the stake amount (Decided, section 2).

**Swipes and money**

- **Safety checks.** A right swipe approves a proposal the agent has already sized and checked. The same vetoes run again on the user's customized values when the order is submitted. If one fails, for example the price moved, the card refreshes with a new quote instead of failing silently.
- **Spending limits.** Add a daily spend cap, a per-position cap and a per-event budget. Polymarket's own regional rules apply to every user and depositor. Run the demo on test or small funds.
- **Undo window.** Place the order only after the undo window closes. Then re-run the vetoes and re-quote with a slippage limit, and cancel and tell the user if the price drifted too far. Show a countdown on the card ("order places in 3s"). The prototype currently enters straight away on swipe.
- **Customization as evidence.** Log card edits along with swipes. A lowered stake, a tighter SL or a flipped side says more about conviction than a swipe does.

**The 25% deviation rule**

- Measure deviation per assumption, after at least 5 pieces of evidence on that assumption. This merges the original "5 market selections" note with the 25% threshold.
- Deviation means 25% or more of the assumption's evidence weight points the other way. Money actions count most.
- Apply a cooldown after the user dismisses the card.
- "Agree, but not at this price" can be expressed with the card's entry-price field (a limit buy) instead of a left swipe, if that field stays.

**Vaults**

- **Creator front-running.** Require the creator's capital inside the vault. Disclose the creator's own positions in markets the vault trades, and block personal trades from the creator's Conduence wallet in those markets during the term.
- **Fee and risk-taking.** Charge the fee once, on net profit across the whole term, not per winning position. Cap the fee. Keep the creator's capital in the vault.
- **Track-record gaming.** Profiles show real-money PNL only, across all versions and all vaults, including closed and failed ones. Paper PNL is excluded.
- **Mid-term changes.** Freeze the vault's thesis, SL rules and agent config for the term. A new view means a new vault, so there is no mid-term V2, no withdrawal window and no mid-term vault valuation.
- **Liquidity.** Cap each order at a share of visible book depth, and split large orders. Cap deposits at what the markets can absorb.
- **Term end.** Only allow markets that resolve before the term ends, and stop entries a little before it. Sell anything still open at market at term end. For a disputed or delayed resolution, pay out what is available and distribute the rest when it resolves.
- **Credits.** For the hackathon, the platform pays the vault agent's credits, and term-end settlement runs as a platform job. Live SL and resting TP orders keep working even if an agent pauses at 0 CP.
- **Paper-mode SL.** Extend the stop watcher to paper positions, or demo on small real funds. The platform should enforce "SL required", not the agent.

**Definitions**

- **Thesis.** One thesis per agent in v1. Its committed version is the source of truth, and the memory graph backs its assumptions.
- **Shape on mobile.** A guided builder: the user types or dictates a thesis, the agent proposes assumptions, and the user edits them as cards (text, direction, linked event). The graph is derived, not drawn. This replaces Brainstorm on the memory screen.
- **Clocks.**
  - Card validity: no visible timer; the stale-price check handles it.
  - Holding period: set by the agent from the catalyst date. At expiry the agent exits automatically and sends a push.
  - Basket term: chosen by the creator from presets. The holding period must fit inside it.
  - Resolution: comes from the market.
- **Sells.**
  - SL and TP execute automatically, with a notification that informs.
  - Discretionary, thesis-invalidated exits ask for confirmation, then execute after an expiry.
  - Users can close their own positions manually.
  - In a vault only the creator can close positions, and depositors wait for term end.
- **Remix exits.** The remixer's own agent runs on their copy of the thesis and owns the exits. A remix doesn't follow the original's V2; it shows a "the original changed" diff to review.
- **Skipped events.** Skipping an event removes its cards from the feed.
- **Visibility.** Total PNL is public by default, with a toggle. Followed users' activity appears only after an entry is placed, never as pending intent.
- **Held markets.** Never show held markets as cards. Selling is explicit or agent-driven.
- **Card layout.** Always show SL. Show TP, or "Holds to resolution" when there is none.

---

# Original notes (kept as written)

ideas

after suppose 5 market selection the option to update the thesis comes
market remix - follow the user

- users decide when to buy, agents decide when to sell.
- left right swipe game, news based market recommendations.
- market remix, follow friends, only buy not sell
- sell and buy recommendation for each user.
- notification for sell
- baseket of markets for freinds
- time limit on the opened market

the interaction of the user with the markets is what is suppose to be recorded or log to check the leaning of the user for that thesis and what his actions rea changing
once the specific thesis has deviated more than 25%, the user will get the card to update if he wants to update his thesis to v1 version or the next version, whichever it is.

For each new event that comes, the user receives a notification, and there is a list of markets. The user has to go to all those markets. If the user is busy at that moment, he can either select "Place all the bets" or "Skip the event completely."

On the home page, when the user clicks on the agent, he should go to the agent configuration page for changes. When he clicks on a trigger, he should go to all the events that he has received till now and all the markets that were analyzed for it. There should be an edit option. When he clicks on edit, he should be redirected to the page where the trigger can be edited, and the same goes for memory as well.

In the profile page, we are supposed to decide what all goes over there, but two things are there that you can follow each profile.
You can also check their PNL, or their market, or any public information that can be made available.

ui level

home page
- header (notification, conduence logo, profile)
- card
-- the polyarmket name
-- smart money of that market
-- 1 row 2 columns
--- position that is recommended by the agent the quote
--- risk management (tp and sl)
-footer (ative agent)(memory, trigger, reasoning)

when clicked on the agent it should open the agent configuration page

trigger clicked
- it should show events and then there hsould be a section to edit and that helps to edit the trigger

memory
- all the memories that were attached to that active agent whose event has resulted in teh list of markets
- some nice way to reppresent and there should be option for shape and brainstorm chat

---

# **Conduence Mobile App – Feature Breakdown**

Updated to match the decisions above. Items marked *(changed)* differ from the earlier draft.

## **1. Social Features**

- **Explore:** Discover public positions, including profitable positions from unfamiliar traders, and baskets alongside other users' theses, market cards, remixes and challenges. Right swipe on social content selects a memory and triggers analysis against the viewer's own thesis; it does not place an order.
- **Remix:** Instagram-style feature to reuse and modify another user's thesis or market idea. Remixed markets are buy-only. *(Proposed: used as onboarding, after follow and profile PNL.)*
- **Challenge:** Challenge someone's thesis by proposing an opposing view, assumptions or markets. *(Proposed: built last.)*
- **Baskets:** *(changed)* Vault-backed collections of markets around a shared thesis. Contributors deposit into the basket's vault, the creator keeps a fee, and baskets have a time limit. Anyone can create one.
- **Collaborative Baskets:** Invite friends to contribute markets, discuss ideas and vote on changes. *(Proposed: built last.)*
- **Following:** Follow users and their public market activity. *(Proposed: built first.)*
- **Social Engagement:** Like, comment, share and remix posts.
- **Notifications:** Updates for new followers, comments, remixes, challenges and basket activity.
- **Public Profiles:** Display public PNL, win rate, published theses, remixes and baskets.

## **2. Basic Features**

- **Home Page:** Personalized swipe-based market feed with notifications, logo and profile.
- **Swipe Interactions:** *(changed)* On trade recommendation cards, right swipe means buy intent and places the order; left swipe rejects. On social discovery cards, right swipe saves an idea for memory-based analysis instead of buying. *(Proposed: a few seconds of undo after a right swipe.)*
- **Market Cards:** Display market name, platform, smart money, recommended position, entry quote, required SL and optional TP. *(changed)* Each card has a customization section where the user sets the stake, with the agent's amount as the default. *(Proposed: copy noting the price can gap past the SL.)*
- **Market Details:** Open individual markets to explore more information.
- **Thesis Updates:** Show cards when thesis deviation crosses the 25% threshold, allowing users to retain or update their thesis. *(Proposed: one card per drifting assumption, and only a deliberate commit creates V2.)*
- **Profile Management:** Manage personal information, account and privacy settings.
- **Watchlist:** Save interesting markets for later.
- **Bulk Event Actions:** *(changed)* Available only from the event notification: place or skip the whole event. In the feed, swipes are per market.

## **3. Market Features**

- **Market Discovery:** Agent-recommended markets based on the user's thesis and incoming events.
- **Market Monitoring:** Track market movements, relevant events and changing conditions.
- **Buy/Sell Recommendations:** *(changed)* The user decides when to buy; the agent decides when to sell and sends a sell notification.
- **Risk Management:** *(changed)* SL is required on every position. TP is optional, and the agent can hold to resolution. Recommended quotes and position monitoring stay.
- **Smart Money Tracking:** Display notable market activity.
- **Market Time Limits:** *(changed)* The time limit on an opened position is a holding period. Show it separately from the market's resolution deadline.
- **Event Notifications:** Notify users when new events generate relevant market opportunities.
- **Market Baskets:** Group multiple markets under a common thesis, backed by the basket's vault.
- **Individual Performance:** Track positions, PNL and market-level performance. *(changed)* PNL is also reported per thesis version.

## **4. Agent Features**

- **Active Agent:** Dedicated agent configuration page accessible from Home.
- **Edit Agent:** Change agent settings, tools, permissions, risk preferences and execution capabilities. *(Open: whether users can ever adjust the SL.)*
- **Brainstorm Mode:** *(changed)* Persistent chat with the active agent. Web only; on mobile it is replaced by swipes.
- **Shape Mode:** Visual interface to organize theses, assumptions, events and related markets. This is where the thesis is built on mobile.
- **Mode Switching:** *(changed)* Switch between Brainstorm and Shape on web. Mobile has Shape and swipes.
- **Memory:** View and manage the memories attached to the active agent.
- **Triggers:** Configure event detection conditions and view previously detected events.
- **Reasoning:** Understand why the agent recommended a particular market or action.
- **Behaviour Learning:** Record swipes, saves, market views, buys, sells and skipped recommendations to understand user preferences.
- **Thesis Versioning:** *(changed)* Maintain V1, V2 and subsequent versions. Positions stay attributed to the version they were entered under.
- **Thesis Deviation Detection:** Identify changes in assumptions, events and conviction, and prompt the user when the 25% threshold is crossed. For a vault, a V2 also notifies depositors and opens a withdrawal window *(Proposed)*.
- **Agent Notifications:** Receive personalized market updates and sell recommendations.

## **5. Vaults** *(new)*

- **Wallet:** One vault wallet per basket, with share accounting for contributors.
- **Orders:** The creator's swipe-right plus buy tap places the order on the vault's complete capital, so nobody is front-run.
- **Visibility:** The basket's thesis is always visible to its depositors.
- **Terms:** Time-limited. *(Proposed: a few presets, deposits until the creator's first trade or a short window, no early exit, fee paid once at settlement on realized profit.)*
- **Safeguards:** *(Proposed)* Show the creator's own deposit, and have a wind-down if the creator goes inactive.
- **Scope:** No legal structure is needed for the hackathon.

**Core distinction:** Social features drive discovery and engagement; market features drive trading decisions; agent features provide intelligence and personalization; vaults let others back a trader with capital; basic features tie the mobile experience together.
