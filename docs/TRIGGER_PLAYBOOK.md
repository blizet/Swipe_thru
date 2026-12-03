# Trigger Playbook — News Triggers for Politics / Geopolitics on Polymarket

This is a working reference for building triggers in the agent platform, plus three
ready-to-use **news-type** triggers tuned for politics, geopolitics, and adjacent
Polymarket categories (tech, economy, elections). Source of truth for every field
below is `app/orchestrator/triggers/newsliquid.py` and `app/orchestrator/triggers/store.py`.

## 1. The four trigger types

A trigger has exactly one `source_type`, chosen from four values
(`SOURCE_TYPES` in `newsliquid.py:18`):

| `source_type` | What it watches | Typical use |
| --- | --- | --- |
| `news` | Wire services, outlets, social/telegram feeds, scored by a relevance engine | Headline-driven trading (this playbook) |
| `market` | Price/volume metrics on a coin or exchange | Momentum/breakout entries |
| `twitter` | Specific X/Twitter accounts or event types | Tracking named accounts (officials, exchanges) |
| `wallet` | On-chain wallet activity (default platform: **Polymarket**) | Following "smart money" wallets trading Polymarket markets |

You said you knew about `news` and `market` — the other two are **`twitter`** and
**`wallet`**. `wallet` is worth noting for your use case: its default monitor
platform is literally `"polymarket"`, so it's the tool for "alert me when wallet
X takes a position on Polymarket," which pairs well with the news triggers below.

## 2. Every parameter a trigger can carry

### 2.1 Envelope (same for all 4 types) — `AgentTriggerLink` (`store.py:36-58`)

| Field | Purpose | Default |
| --- | --- | --- |
| `name` | Human label | — (required) |
| `source_type` | One of the 4 above | `news` |
| `enabled` | On/off switch | `true` |
| `lifecycle` | `draft \| active \| paused \| completed \| archived` | `active` |
| `thesis_text` / `thesis_graph_id` | Links the trigger to a written thesis/rule so the agent has *why*, not just *what fired* | `""` |
| `entry_confidence_threshold` | Min model confidence to open a position off this trigger | `0.65` |
| `exit_confidence_threshold` | Min confidence to hold; below this, exit | `0.40` |
| `entry_conviction_threshold` | Min conviction score to enter | `0.60` |
| `exit_conviction_threshold` | Min conviction score to hold | `0.35` |
| `valid_from` / `invalid_from` / `expires_at` | Time-bounds the trigger (good for event-driven windows, e.g. "election week only") | `null` |
| `enabled_capabilities` | Which agent capabilities this trigger may invoke | `[]` |

### 2.2 Vendor payload shape (what actually gets sent), common to all types — `build_trigger_payload` (`newsliquid.py:509-623`)

```
name, description, sourceType, visibility ("private"), enabled,
intervalSeconds (>= 30, default 60),
scope { logic, items[] },
conditions { logic: "or", groups: [ { id, logic: "and", items[] } ] },
notifyConfig { soundId, cooldownSeconds, bgColor }
```

- **`scope.items`** = *what universe of things to watch* (news sources, coins, wallets, accounts).
- **`conditions.groups`** = *what has to be true to fire*. Groups are OR'd; items
  inside a group are AND'd. This is the lever for precision vs. recall — one big
  AND group is strict, several small OR'd groups catch more shapes of the same
  story.

### 2.3 News-type-specific fields

| Field | What it does | Where |
| --- | --- | --- |
| `news_types` (aka `news_sources`/`sources`) | Multiselect of outlets/wires to watch — this is your "which newsletter" answer | scope item `news_type` |
| `keywords` | Comma-separated free text | condition item `keyword`, `matchType: contains \| exact` |
| `news_score` | Engine's relevance/quality score, 1–100 | condition item `metric: news_score`, default threshold `50`, operator `>=` |
| `coins` / `excluded_coins` | Restrict (or exclude) stories to ones also tagged with a coin | scope item `coin`, mode `include`/`exclude` (include always wins over exclude) |
| `intervalSeconds` | How often the engine polls | default `60` for news |

**63 selectable news sources** exist today (`NEWS_SOURCES`, `newsliquid.py:26-90`).
The ones relevant to politics/geopolitics/economy/tech are pulled out below.

### 2.4 How this maps to Polymarket

Polymarket's own nav categories (`POLYMARKET_UMBRELLAS`,
`app/chat/polymarket/market_tag_cache.py:22-39`) include `Politics`, `Geopolitics`,
`Tech`, `Economy`, `Elections`, `Finance`, `Culture`. There is **no domain/category
field on the trigger form itself** — you get there by choosing sources + keywords
that map onto those umbrellas, and by setting the *agent's* `specialization` to
`politics` (or `cross-market`) so it's the one whose `enabled_triggers` list
includes these triggers (`app/orchestrator/agent/schema.py:61-86`,
`app/orchestrator/agent/config.py:231`).

## 3. How to build a good trigger (method, not just examples)

1. **Pick sources deliberately, in two tiers.** Tier A = wire services (fast,
   low-noise, good for confirmation). Tier B = opinion/social (faster but noisier —
   good for early signal, needs a higher `news_score` bar to compensate).
2. **Write keywords as entities + event verbs, not single generic words.**
   `"war"` alone will drown you in noise; `"Iran strike"`, `"ceasefire talks"`,
   `"sanctions package"` are precise enough to fire on the actual event shape.
   Comma-separate; `matchType: contains` is almost always right for phrases,
   `exact` only for short tickers/codes where partial matches misfire.
3. **Use OR'd groups instead of one giant AND list.** One group per "shape of
   story" (e.g., diplomacy vs. military escalation) lets each shape carry its own
   score bar, instead of one bar being either too loose for one shape or too
   strict for another.
4. **Set `news_score` by source tier**, not a single global number: 65–70 for
   wire-service groups (already vetted by an editor), 75–80 for social/opinion
   groups (raise the bar since anyone can post).
5. **Leave `coins`/`excluded_coins` empty for pure politics/geopolitics** —
   they're a crypto-market filter and irrelevant unless you specifically want
   "politics stories that also mention BTC" (sanctions-evasion angle, etc.), in
   which case use `excluded_coins` the other way: exclude pure-crypto sources
   flooding a geopolitics trigger with unrelated token news.
6. **`intervalSeconds: 60`** is a sane default for politics/geopolitics — fast
   enough not to miss a news cycle, slow enough not to double-fire on wire
   syndication of the same story.
7. **Link it to an agent** via `enabled_triggers`, set the agent's
   `specialization: "politics"` (or `"cross-market"` if it should also act on
   tech/economy triggers), and write a one-line `thesis_text` so the agent knows
   *why* this trigger exists, not just what fired.
8. **Confidence/conviction thresholds**: for a fast-moving geopolitics trigger,
   keep the platform defaults (`entry_confidence 0.65`, `entry_conviction 0.60`).
   Raising them past ~0.75 on a headline-driven trigger usually means it never
   fires in time to matter; lowering below ~0.55 means it fires on noise.

## 4. Three ready-to-use news triggers

All three use `source_type: "news"`. Source names are exact values from
`NEWS_SOURCES` — copy them as-is into the News Type multiselect.

### Trigger 1 — Geopolitics: Conflict & Diplomacy Watch

Broad early-warning trigger for military/diplomatic flashpoints (Iran, Israel-Gaza,
Russia-Ukraine, Taiwan-China). Maps to Polymarket's `Geopolitics` and `Politics`
umbrellas.

- **News sources (Tier A — wire):** `Reuters`, `Bloomberg`, `BBC`, `CNN`, `FT`, `Interfax`, `TASS`, `USTR`, `Treasury`
- **News sources (Tier B — social/opinion, optional second group):** `Twitter`, `Telegram`, `Truth Social`
- **Keywords (group A, score ≥ 70):**
  `Iran, Israel, Gaza, Ukraine, Russia, ceasefire, sanctions package, NATO, Taiwan, invasion, missile strike, hostage deal, nuclear talks, troop deployment, airstrike`
- **Keywords (group B, score ≥ 80):**
  `breaking, confirmed strike, martial law, evacuation order, emergency session`
- **Match type:** `contains`
- **Coins / excluded coins:** leave empty
- **Interval:** `60s`
- **Suggested name:** `"Geopolitics – Conflict & Diplomacy Watch"`
- **Thesis text:** "React to confirmed escalation/de-escalation in active conflict zones that move geopolitical-risk Polymarket markets."

### Trigger 2 — US Politics & Elections Pulse

Domestic political events: elections, executive/legislative/judicial action, party
politics. Maps to Polymarket's `Politics`/`Elections` umbrellas.

- **News sources:** `Politico`, `CNN`, `CNBC`, `FT`, `Washington Examiner`, `LBC`, `Google`
- **News sources (opinion tier, separate group, higher score bar):** `Breitbart`, `Dailywire`, `Truth Social`, `Twitter`
- **Keywords (group A, score ≥ 65):**
  `election, primary results, swing state, indictment, impeachment, Congress vote, Senate confirmation, SCOTUS ruling, executive order, cabinet nomination, poll lead`
- **Keywords (group B, score ≥ 78):**
  `campaign rally, endorsement, resign, VP pick, ballot recount`
- **Match type:** `contains`
- **Coins / excluded coins:** leave empty
- **Interval:** `60s`
- **Suggested name:** `"US Politics & Elections Pulse"`
- **Thesis text:** "Catch domestic political events that shift election/legislative Polymarket odds before consensus prices in."

### Trigger 3 — Trade, Sanctions & Tech-Policy Shock

Cross-domain trigger for the overlap between geopolitics, economy, and tech policy
— tariffs, export controls, chip bans, rate decisions. Maps to Polymarket's
`Economy`, `Tech`, and `Geopolitics` umbrellas simultaneously, which is the
"politics + geopolitics + tech" spread you asked for.

- **News sources:** `Reuters`, `Bloomberg`, `FT`, `USTR`, `Treasury`, `ECB`, `CNBC`, `Techcrunch`, `Handelsblatt`, `Welt`
- **Keywords (score ≥ 70):**
  `tariff, export ban, chip ban, semiconductor restrictions, trade deal, sanctions on, interest rate decision, rate hike, antitrust ruling, subsidy package, OPEC cut, oil embargo`
- **Match type:** `contains`
- **Coins / excluded coins:** leave empty (this is a macro/policy trigger, not a coin trigger)
- **Interval:** `60s`
- **Suggested name:** `"Trade, Sanctions & Tech-Policy Shock"`
- **Thesis text:** "Fire on state-level economic/trade actions that move macro and tech-regulation Polymarket markets before it's priced in."

## 5. Optional 4th: pair with a `wallet` trigger

Since the wallet trigger's default platform is `polymarket`, once you know (from
on-chain research) a wallet that consistently trades geopolitics/politics markets
well, add a `wallet` trigger on that address (`metric: transfer_usd`,
`operator: >=`, `value: <your size threshold>`) alongside the three `news`
triggers above. That gives you both directions of signal — the news that should
move a market, and confirmation that informed capital is actually moving on it.
