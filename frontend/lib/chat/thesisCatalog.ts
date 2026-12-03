/** Thesis library for Brainstorm starters.

Derived from `docs/content/thesis.md`. Topics are collapsible groups; each subthesis
is a composer prompt. Keep this file in step with the Markdown library.
*/

export type ThesisEntry = {
  id: string;
  number: number;
  title: string;
  text: string;
};

export type ThesisTopic = {
  id: string;
  number: number;
  title: string;
  blurb: string;
  theses: ThesisEntry[];
};

export const THESIS_TOPICS: ThesisTopic[] = [
  {
    id: "topic-01",
    number: 1,
    title: "Bitcoin",
    blurb: "The highest-frequency book on the page. Most of these are microstructure trades with a clock.",
    theses: [
      {
        id: "thesis-01-bitcoin-intraday-direction",
        number: 1,
        title: "Bitcoin Intraday Direction",
        text: "The 5m, 15m, 1H, and daily Bitcoin up/down series are microstructure trades, not adoption bets. Price spot momentum, time remaining, realized volatility, and book depth together, and confirm the opening reference, settlement exchange, and whether the rule is a strict greater-than. As expiry approaches, distance from the reference and execution quality outweigh any broad directional signal.",
      },
      {
        id: "thesis-02-bitcoin-strike-ladder",
        number: 2,
        title: "Bitcoin Strike Ladder",
        text: "Above/below strikes sharing a deadline are one distribution, not independent bets. Convert every rung into a cumulative probability and test for monotonicity, excessive gaps, and impossible combinations; when the curve breaks, the relative mispricing beats a naked directional view. Confirm all rungs share the same deadline, price source, and touch-versus-close definition before trading the inconsistency.",
      },
      {
        id: "thesis-03-bitcoin-monthly-close",
        number: 3,
        title: "Bitcoin Monthly Close",
        text: "Monthly-close contracts differ from hit-price markets: path matters less than the final reference print, so an intramonth touch never secures a close threshold. Track the designated candle, timezone, exchange, and whether a brief final-minute print can decide settlement. Into month-end, options positioning, funding, and benchmark flows dominate distant narrative catalysts.",
      },
      {
        id: "thesis-04-bitcoin-all-time-high-deadline",
        number: 4,
        title: "Bitcoin All-Time-High Deadline",
        text: "ATH-by-date markets are a function of distance to strike, time remaining, volatility regime, and catalyst timing. Compare the implied required return against recent realized volatility before believing a narrative that ignores the arithmetic. Distinguish an intraday record from a closing record and verify the historical benchmark the rules reference.",
      },
      {
        id: "thesis-05-weekend-sessions-and-the-cme-gap",
        number: 5,
        title: "Weekend Sessions and the CME Gap",
        text: "Weekend BTC contracts trade on thin books, and price can drift toward Friday's CME close — but the gap is a magnet, not a law. Require momentum, distance, and enough time before settlement, and compare several major spot venues so one exchange wick is not mistaken for a market-wide move. Thin weekend liquidity creates both the opportunity and severe exit slippage, so size below weekday levels.",
      },
      {
        id: "thesis-06-funding-and-positioning-reset",
        number: 6,
        title: "Funding and Positioning Reset",
        text: "Extreme positive or negative perpetual funding foreshadows a positioning reset that reaches near-dated up/down contracts. Funding alone is not a signal; pair it with open interest, visible liquidation levels, and spot confirmation. A crowded book that spot demand absorbs produces no reset.",
      },
      {
        id: "thesis-07-options-expiry-and-gamma-pin",
        number: 7,
        title: "Options Expiry and Gamma Pin",
        text: "Large BTC and ETH options expiries can pin spot near major strikes and release volatility afterward. Map gamma concentration onto the prediction-market strikes sitting inside the pin zone, and treat max pain as a magnet rather than a deterministic target. The post-expiry volatility release is often the better trade than the pin itself.",
      },
      {
        id: "thesis-08-liquidation-cascade",
        number: 8,
        title: "Liquidation Cascade",
        text: "Dense leveraged positioning turns a modest move into a cascade that can reach strikes several percent away. The confirming set is falling depth, rising liquidations, and futures-led price discovery. Open interest that resets without spot follow-through means the cascade has already finished.",
      },
    ],
  },
  {
    id: "topic-02",
    number: 2,
    title: "Ethereum",
    blurb: "",
    theses: [
      {
        id: "thesis-09-ethereum-direction-and-beta",
        number: 9,
        title: "Ethereum Direction and Beta",
        text: "ETH up/down contracts need their own beta and catalyst model, not a copied BTC signal. Separate broad market beta from ETH-specific catalysts by comparing the move against BTC and SOL over the same window, and watch ETH/BTC, ETF flows, and network news. When the relative signal is weak, an ETH narrative the spot market is not confirming is not worth paying for.",
      },
      {
        id: "thesis-10-protocol-upgrade-delivery",
        number: 10,
        title: "Protocol Upgrade Delivery",
        text: "Upgrade-by-date contracts are software-delivery markets. Price testnet status, audits, governance approval, client readiness, and explicit delay language, and distinguish a code release from a scheduled activation and from a successful mainnet activation — the rules may recognize only one. Repeated testnet failures, client disagreement, or unresolved security findings cut the probability faster than roadmap optimism raises it.",
      },
      {
        id: "thesis-11-etf-staking-approval",
        number: 11,
        title: "ETF Staking Approval",
        text: "Staking-inside-an-ETF markets resolve on formal approval of the specific filing language, not issuer requests or political support. Separate amendment, approval, launch, and the date staking actually begins, because a contract usually names only one. Regulatory posture moves the odds; issuer press releases do not.",
      },
    ],
  },
  {
    id: "topic-03",
    number: 3,
    title: "Solana, XRP & Dogecoin",
    blurb: "",
    theses: [
      {
        id: "thesis-12-solana-high-beta-direction",
        number: 12,
        title: "Solana High-Beta Direction",
        text: "SOL short-horizon markets amplify crypto beta and exchange positioning. Use BTC direction as context, but require Solana-specific flow or news before paying a high implied probability, and monitor relative volume, funding, network performance, and large ecosystem-token moves. Because SOL overshoots in both directions, size down when the spread does not compensate for its jump risk.",
      },
      {
        id: "thesis-13-xrp-legal-and-etf-catalysts",
        number: 13,
        title: "XRP Legal and ETF Catalysts",
        text: "XRP contracts are unusually sensitive to court, agency, and ETF text. Trade the exact dated legal or approval outcome rather than extrapolating from social-media claims, and distinguish a filing, an acknowledgment, a procedural deadline, a settlement, and a final approval — each changes the path differently. Confirm qualifying developments through court dockets or regulator publications before connecting them to a price contract.",
      },
      {
        id: "thesis-14-dogecoin-and-attention-beta",
        number: 14,
        title: "Dogecoin and Attention Beta",
        text: "DOGE thresholds are attention and liquidity markets, not fundamental-value markets. Size only when attention converts into spot volume and usable depth; compare social activity against exchange volume, open interest, and the timing of authenticated posts from relevant public figures. Decaying attention alongside an elevated contract price is a warning, not momentum.",
      },
    ],
  },
  {
    id: "topic-04",
    number: 4,
    title: "Cross-Asset Crypto Pricing",
    blurb: "",
    theses: [
      {
        id: "thesis-15-cross-asset-relative-value",
        number: 15,
        title: "Cross-Asset Relative Value",
        text: "Simultaneous BTC, ETH, SOL, XRP, and DOGE targets reveal the market's implied beta hierarchy, and an inconsistent hierarchy is a cleaner trade than guessing one coin. Normalize each target by current spot, time remaining, and recent volatility so nominal price distances are comparable. Only trade the inconsistency when settlement windows and reference methodologies align closely enough to support a relative view.",
      },
      {
        id: "thesis-16-volatility-regime",
        number: 16,
        title: "Volatility Regime",
        text: "A probability can be directionally sensible and still wrong for the current volatility regime. Reprice target and up/down markets when realized and implied volatility shift, not only when spot moves, and identify whether volatility is trending, event-driven, or mean-reverting. Near a major catalyst, a quiet historical window mechanically understates tail probability.",
      },
    ],
  },
  {
    id: "topic-05",
    number: 5,
    title: "Crypto ETFs",
    blurb: "",
    theses: [
      {
        id: "thesis-17-etf-approval-clock",
        number: 17,
        title: "ETF Approval Clock",
        text: "Crypto ETF markets price the formal review calendar, legal standard, amendments, and named agency — not political mood. Map each statutory milestone and distinguish acknowledgment, exchange-rule approval, registration effectiveness, and actual launch; deadline extensions are information. Revise when filings change substantive concerns such as custody, surveillance, staking, or manipulation — not because another meeting occurred. The same ladder governs BTC, ETH, SOL, XRP, and every later asset.",
      },
      {
        id: "thesis-18-etf-flow-direction",
        number: 18,
        title: "ETF Flow Direction",
        text: "Daily inflow/outflow binaries are flow-measurement markets, not price calls. Identify which funds and reporting sources the resolution includes, whether the threshold is net or gross, and the known reporting lag; avoid double counting preliminary estimates. Large confirmed flows can reprice near-term strikes with a lag, but that mapping breaks during macro shocks, so require spot depth to confirm absorption before extending it.",
      },
    ],
  },
  {
    id: "topic-06",
    number: 6,
    title: "Stablecoins",
    blurb: "",
    theses: [
      {
        id: "thesis-19-stablecoin-depeg-risk",
        number: 19,
        title: "Stablecoin Depeg Risk",
        text: "Depeg markets price redemption access, exchange dispersion, reserve news, and the exact duration and venue rule — a transient bad print is not a sustained depeg. Check whether deviations are broad across credible venues or isolated to a thin pair, and model arbitrage capacity, banking hours, issuer communication, and redemption friction, because those determine whether the peg recovers before cutoff. USDC carries more US banking and regulatory sensitivity than generic stablecoin narratives imply; compare against other issuers to avoid mislabeling a dollar-liquidity problem as an issuer failure.",
      },
      {
        id: "thesis-20-stablecoin-legislation",
        number: 20,
        title: "Stablecoin Legislation",
        text: "Stablecoin-law markets separate passage, signature, rulemaking, licensing, and effective date. Issuers can react before implementation, but that reaction does not resolve the policy contract. Watch must-pass vehicles and amendment attachments, which often create a faster path than standalone legislation.",
      },
    ],
  },
  {
    id: "topic-07",
    number: 7,
    title: "Crypto Treasuries & Public Companies",
    blurb: "",
    theses: [
      {
        id: "thesis-21-treasury-company-beta",
        number: 21,
        title: "Treasury-Company Beta",
        text: "Treasury-company contracts are leveraged Bitcoin plus corporate finance. Separate BTC direction from issuance, leverage, index inclusion, and purchase events, and use official filings rather than executive hints to track financing capacity, purchase timing, and holdings. For valuation or holdings thresholds, model dilution and the chance that financing closes after the deadline.",
      },
      {
        id: "thesis-22-corporate-treasury-adoption",
        number: 22,
        title: "Corporate Treasury Adoption",
        text: "Adoption binaries resolve on a named company's actual announcement or filing, not executive enthusiasm. Distinguish authorization to buy from a completed purchase and check whether the rules require a minimum amount. Company cash, debt capacity, governance, and jurisdiction determine whether an announced intention becomes a qualifying action before expiry.",
      },
      {
        id: "thesis-23-sovereign-bitcoin-reserve",
        number: 23,
        title: "Sovereign Bitcoin Reserve",
        text: "Sovereign-reserve markets are legal and budget-execution contracts, not campaign-slogan contracts. Distinguish authorization, funding, custody, and completed purchase, and map which institution can act, whether appropriation is required, and whether seized assets count under the rules. Political support matters only when it shortens a real implementation path before the deadline.",
      },
      {
        id: "thesis-24-crypto-ipo-and-corporate-events",
        number: 24,
        title: "Crypto IPO and Corporate Events",
        text: "Exchange, issuer, miner, and infrastructure IPO markets are filing-and-window contracts. Separate confidential filing, public registration, roadshow, pricing, and first trade, because the contract resolves on one milestone. Acquisition markets resolve on signed agreements or completed transactions as defined — not rumors or strategic investment — and antitrust and financing create separate clocks.",
      },
    ],
  },
  {
    id: "topic-08",
    number: 8,
    title: "Crypto Regulation & Enforcement",
    blurb: "",
    theses: [
      {
        id: "thesis-25-crypto-legislation-passage",
        number: 25,
        title: "Crypto Legislation Passage",
        text: "Bill-passage markets require chamber math, committee path, amendment risk, calendar time, and executive support; a favorable speech is not enacted law. Separate passage in one chamber, passage of identical text, conference resolution, and presidential signature. Must-pass vehicles and amendment attachments can create a faster path than a standalone bill.",
      },
      {
        id: "thesis-26-sec-enforcement-and-agency-action",
        number: 26,
        title: "SEC Enforcement and Agency Action",
        text: "Enforcement markets track filings, court deadlines, settlement incentives, and jurisdiction. Build a timeline of motions, hearings, appeals, and agency votes and compare it against the contract cutoff; social-media certainty is worthless while procedural steps remain. Leadership changes matter only if they can legally alter the specific action in time. Rulemaking markets separate proposal, comment period, final rule, publication, and effective date.",
      },
    ],
  },
  {
    id: "topic-09",
    number: 9,
    title: "Exchanges, Custody & Security",
    blurb: "",
    theses: [
      {
        id: "thesis-27-exchange-listing-event",
        number: 27,
        title: "Exchange Listing Event",
        text: "Listing markets are information-asymmetry contracts with high manipulation risk. Require official exchange evidence and verify whether spot, derivatives, roadmap inclusion, or custody support qualifies under the exact rules. On-chain deposits or API traces are supporting evidence at best; a price pump is not proof.",
      },
      {
        id: "thesis-28-exchange-insolvency-and-reserve-risk",
        number: 28,
        title: "Exchange Insolvency and Reserve Risk",
        text: "Venue-failure markets prioritize withdrawals, reserve evidence, liabilities, banking access, and legal filings; token-price weakness is not insolvency proof. Distinguish temporary maintenance, selective withdrawal delays, a liquidity mismatch, and a formal insolvency filing, and check whether affiliated entities or jurisdictional protections could isolate the problem from the exact exchange named in the contract. Reserve attestations need asset, liability, and wallet-scope definitions — a large wallet balance without customer liabilities proves nothing.",
      },
      {
        id: "thesis-29-exploit-and-recovery",
        number: 29,
        title: "Exploit and Recovery",
        text: "Hack markets need clear definitions of exploit, loss amount, and affected protocol; separate confirmed on-chain movement from attribution and recoverability. Verify whether oracle failures, compromised keys, governance attacks, and white-hat rescues count, and exclude attacker-owned funds and double-counted bridge representations before comparing against a threshold. Recovery contracts are legal and operational rather than technical: price frozen funds, attacker negotiation, insurance, and whether \"recovered\" means returned on-chain, seized by authorities, or reimbursed to users.",
      },
    ],
  },
  {
    id: "topic-10",
    number: 10,
    title: "Token Launches & Meme Coins",
    blurb: "",
    theses: [
      {
        id: "thesis-30-token-launch-and-airdrop-deadline",
        number: 30,
        title: "Token Launch and Airdrop Deadline",
        text: "Launch markets resolve on distribution and tradability definitions, not points, teasers, or testnet activity — read the market's definition of \"launch\" before pricing. Track audits, governance votes, exchange readiness, token contracts, and official timelines for operational progress, and separate snapshot, eligibility checker, claim opening, and transferability, which community rumors routinely conflate. Cut the probability when the project can preserve hype by delaying at no cost. For valuation ladders, adjust for vesting, claims, market-maker inventory, and the venue used for the reference price, since thin float can print a qualifying number that is economically unsustainable.",
      },
      {
        id: "thesis-31-meme-coins-and-celebrity-tokens",
        number: 31,
        title: "Meme Coins and Celebrity Tokens",
        text: "Meme-coin event markets are dominated by attention, distribution, and venue access; influencer posts are catalysts only when they change measurable liquidity or trigger official action. Track holder concentration, unlocks, market-maker support, and the authenticity of the token contract, since a few wallets can control the settlement print. For celebrity tokens, require authenticated control — verified announcements plus on-chain links to wallets or entities controlled by the named person — and check whether promotion, endorsement, or licensing qualifies as \"launching\" under the rules.",
      },
    ],
  },
  {
    id: "topic-11",
    number: 11,
    title: "Prediction-Market Venue Risk",
    blurb: "The venue itself is a tradable entity — and a risk to every other position.",
    theses: [
      {
        id: "thesis-32-platform-token-and-corporate-events",
        number: 32,
        title: "Platform Token and Corporate Events",
        text: "Platform-token, funding, launch, and regulatory markets are separate from volume growth; user activity does not guarantee a token or corporate event. Distinguish hints, points programs, corporate restructuring, official token documentation, and actual distribution. Regulatory access or fundraising can increase capacity while simultaneously reducing the incentive to launch a token, so avoid a one-directional growth narrative.",
      },
      {
        id: "thesis-33-platform-volume-thresholds",
        number: 33,
        title: "Platform Volume Thresholds",
        text: "Volume thresholds depend on the election calendar, incentives, wash-trade controls, and source definitions. Attention is not enough; completed trading volume must follow. Model the seasonal shape — election months dominate the annual distribution — before extrapolating from a quiet period.",
      },
      {
        id: "thesis-34-resolution-and-oracle-dispute-risk",
        number: 34,
        title: "Resolution and Oracle Dispute Risk",
        text: "Near resolution, oracle disputes and ambiguous wording can dominate the real-world event. Price the contract's dispute process separately from the underlying question, and read the exact resolution source, cutoff, and escalation path. This is the risk most often left unpriced, and it applies to every other thesis on this page.",
      },
    ],
  },
  {
    id: "topic-12",
    number: 12,
    title: "Macro → Crypto Transmission",
    blurb: "",
    theses: [
      {
        id: "thesis-35-fed-path-to-crypto",
        number: 35,
        title: "Fed Path to Crypto",
        text: "Fed ladders are a primary input to near-dated crypto thresholds: a tighter expected path usually pressures risk binaries, but confirmation in the dollar, yields, and crypto depth is required. Separate the current decision from the projected path, since the same headline move can carry different forward guidance. Reduce the cross-market signal when crypto-specific demand, positioning, or liquidation dynamics clearly dominate.",
      },
      {
        id: "thesis-36-data-prints-to-crypto",
        number: 36,
        title: "Data Prints to Crypto",
        text: "CPI, PCE, and payroll surprise risk matters only through the expected policy and liquidity response; the sign of one print is not a crypto trade. Compare the release against consensus, prior revisions, composition, and what the Fed is currently emphasizing. The reaction in rates and the dollar is a better real-time transmission check than the raw number alone.",
      },
      {
        id: "thesis-37-geopolitical-risk-off-to-crypto",
        number: 37,
        title: "Geopolitical Risk-Off to Crypto",
        text: "Sudden escalation first raises volatility and usually pressures short-horizon crypto risk, but the direction is not permanent. Wait for oil, dollar, yields, and actual crypto depth before extending the move, and separate an initial liquidation impulse from a sustained macro repricing. If crypto quickly absorbs forced selling, the conflict headline has stopped being a directional signal.",
      },
    ],
  },
  {
    id: "topic-13",
    number: 13,
    title: "US Elections",
    blurb: "The deepest, most liquid book on the venue. Election months dominate annual volume.",
    theses: [
      {
        id: "thesis-38-election-field-and-nominee-markets",
        number: 38,
        title: "Election Field and Nominee Markets",
        text: "Multi-candidate nomination and winner markets are one distribution: sum the field, look for excess probability mass, and treat the residual \"any other candidate\" outcome as a real position. Price ballot access, filing deadlines, delegate math, and party rules ahead of national polling. Confirm whether the contract resolves on nomination, convention vote, or general-election victory — those are three different questions.",
      },
      {
        id: "thesis-39-primary-calendar-ladder",
        number: 39,
        title: "Primary Calendar Ladder",
        text: "Primary and caucus markets resolve state by state on a fixed calendar, so early-state momentum is only tradable where the delegate math still allows a change. Track filing deadlines, allocation rules, and whether the contract counts pledged delegates, popular vote, or the state call. Once a candidate mathematically clinches, remaining state contracts become execution trades rather than forecasting trades.",
      },
      {
        id: "thesis-40-poll-aggregation-and-its-limits",
        number: 40,
        title: "Poll Aggregation and Its Limits",
        text: "Polling averages set the prior for election contracts, but they are not the contract. Model house effects, likely-voter screens, undecided allocation, and historical polling error in comparable races, then widen the distribution rather than trusting a narrow lead. A polling lead inside historical error is not a high-probability contract.",
      },
      {
        id: "thesis-41-electoral-college-vs-popular-vote",
        number: 41,
        title: "Electoral College vs Popular Vote",
        text: "These are separate contracts with separate distributions and a real historical split. Price the state-level path to 270 independently from the national popular vote, and never let one resolve the other in your model. Check whether the market counts electors pledged, electors cast, or the certified result.",
      },
      {
        id: "thesis-42-state-correlation",
        number: 42,
        title: "State Correlation",
        text: "State outcomes are heavily correlated, so a basket of individual state contracts is not a diversified book. Model regional and demographic correlation before sizing several states in the same direction, and use tipping-point-state pricing to check whether the national contract is consistent. Correlated positions that look independent are the most common way an election book blows up.",
      },
      {
        id: "thesis-43-house-control",
        number: 43,
        title: "House Control",
        text: "House-control markets are the aggregate of hundreds of district races plus redistricting and retirements. Price generic-ballot polling, open seats, redistricting rulings, and special-election swing rather than national presidential sentiment. Check whether the contract resolves on election-night calls, certification, or seating.",
      },
      {
        id: "thesis-44-senate-control",
        number: 44,
        title: "Senate Control",
        text: "Senate control depends on which specific seats are up, incumbent retirements, and tie-breaking rules. Price the map, not the mood; a favorable national environment cannot flip a chamber where the class of seats does not allow it. Confirm whether a vice-presidential tiebreak counts as control under the rules.",
      },
      {
        id: "thesis-45-governor-and-state-level-races",
        number: 45,
        title: "Governor and State-Level Races",
        text: "Governor and statewide races diverge from federal results more than national narratives assume, and incumbency, local issues, and candidate quality carry real weight. Price each race on its own polling and fundamentals rather than importing presidential margins. These markets are often thinner, so require the spread to compensate.",
      },
      {
        id: "thesis-46-candidate-exit-and-withdrawal",
        number: 46,
        title: "Candidate Exit and Withdrawal",
        text: "Withdrawal markets resolve on a formal act — suspension, withdrawal, or removal from the ballot — not on poor polling or media speculation. Price fundraising, ballot deadlines, legal problems, and party pressure, and check whether suspending a campaign counts as dropping out under the rules. Candidates with money and ballot access rarely exit early regardless of the narrative.",
      },
      {
        id: "thesis-47-debate-and-event-participation",
        number: 47,
        title: "Debate and Event Participation",
        text: "Participation markets resolve on attendance at a specifically defined event, so read the organizer, date, format, and qualification rules first. Price incentives — a front-runner often gains nothing from appearing — alongside polling and fundraising thresholds. A stated intention is not attendance, and a rescheduled event may void the contract.",
      },
      {
        id: "thesis-48-running-mate-selection",
        number: 48,
        title: "Running-Mate Selection",
        text: "Running-mate markets are a small-field distribution driven by ticket balance, vetting, and timing rather than public speculation. Price the announcement window against convention dates and check whether the contract resolves on announcement or formal nomination. Vetting leaks are weak evidence; formal scheduling is stronger.",
      },
    ],
  },
  {
    id: "topic-14",
    number: 14,
    title: "Trump & the Presidency",
    blurb: "",
    theses: [
      {
        id: "thesis-49-cross-domain-hub",
        number: 49,
        title: "Cross-Domain Hub",
        text: "A single high-salience political figure can simultaneously drive election, appointment, legal, tariff, crypto-policy, and foreign-policy contracts. Route each headline to the specific contract it can actually resolve instead of applying one directional view across the book. Check for correlated exposure across sections before sizing — the same news can move six positions at once.",
      },
      {
        id: "thesis-50-executive-orders-and-executive-action",
        number: 50,
        title: "Executive Orders and Executive Action",
        text: "Executive-action markets resolve on a signed, published instrument of the named type by the cutoff — a memorandum, proclamation, and executive order are not interchangeable. Price drafting signals, agency preparation, and legal constraints rather than speeches. Litigation can block implementation without preventing signature, so check whether the contract asks about signing or about taking effect.",
      },
      {
        id: "thesis-51-pardons-and-clemency",
        number: 51,
        title: "Pardons and Clemency",
        text: "Clemency markets resolve on an official grant recorded for a named individual, not on advocacy or reporting. Price the formal process, precedent, and political incentives, and distinguish a pardon, a commutation, and a reprieve. Timing clusters around predictable political moments, especially end of term.",
      },
      {
        id: "thesis-52-indictment-conviction-and-sentencing",
        number: 52,
        title: "Indictment, Conviction and Sentencing",
        text: "Legal-outcome markets are procedural: charges, motions, trial dates, verdicts, appeals, and sentencing are separate resolvable events with their own clocks. Price the court calendar against the contract cutoff, because delay is the modal outcome in high-profile cases. Distinguish an indictment from a conviction, and a conviction from a sentence actually imposed.",
      },
    ],
  },
  {
    id: "topic-15",
    number: 15,
    title: "Appointments, Fed Chair & the Courts",
    blurb: "",
    theses: [
      {
        id: "thesis-53-cabinet-and-appointment-markets",
        number: 53,
        title: "Cabinet and Appointment Markets",
        text: "Appointment markets are small-field distributions governed by nomination, hearings, and confirmation votes. Separate nomination from confirmation and from actually taking office, since a contract names only one. Reshuffles and departures resolve on formal announcement or effective date, not on reported friction.",
      },
      {
        id: "thesis-54-fed-chair-and-central-bank-appointments",
        number: 54,
        title: "Fed Chair and Central-Bank Appointments",
        text: "Fed leadership markets combine a small candidate field with a confirmation process and a fixed term calendar. Price term-expiry dates, the nominating authority's stated preferences, and Senate math rather than commentary. Distinguish renomination, a new nominee, confirmation, and the date the term begins.",
      },
      {
        id: "thesis-55-supreme-court-vacancy",
        number: 55,
        title: "Supreme Court Vacancy",
        text: "Vacancy markets resolve on death, a retirement announcement, or formal departure within the window — not on speculation about health or ideology. Base rates are low over short windows, so treat elevated prices with suspicion. Check whether an announced future retirement counts immediately or only on the effective date.",
      },
      {
        id: "thesis-56-supreme-court-decisions",
        number: 56,
        title: "Supreme Court Decisions",
        text: "Decision markets resolve on the actual holding by the end of a term, so read whether the contract asks about the outcome, the vote split, or the timing. Price argument signals, the Court's calendar, and precedent, and remember that opinions cluster at the end of term. A narrow or remanded holding may not satisfy a contract written for a broad outcome.",
      },
    ],
  },
  {
    id: "topic-16",
    number: 16,
    title: "Congress, Shutdowns & Fiscal Deadlines",
    blurb: "",
    theses: [
      {
        id: "thesis-57-government-shutdown-occurrence",
        number: 57,
        title: "Government Shutdown Occurrence",
        text: "Shutdown markets resolve on funding lapsing at a specific deadline, so the trade is legislative arithmetic and calendar time, not rhetoric. Price the availability of a continuing resolution, leadership incentives, and whether a partial lapse counts. Brinkmanship is the norm; last-minute stopgaps are the historical base case.",
      },
      {
        id: "thesis-58-shutdown-duration",
        number: 58,
        title: "Shutdown Duration",
        text: "Duration ladders are a separate distribution from occurrence, and the two must stay consistent. Price political pain thresholds, paycheck dates, and the specific counting convention — calendar days, business days, and partial days differ. Most shutdowns are short; long ones require a specific structural standoff.",
      },
      {
        id: "thesis-59-bill-passage-and-signing",
        number: 59,
        title: "Bill Passage and Signing",
        text: "Passage markets need chamber math, committee path, amendment risk, and floor time. Separate one-chamber passage, identical-text passage, conference resolution, and signature, because the contract names one. Attachment to a must-pass vehicle is often the only realistic path late in a session.",
      },
      {
        id: "thesis-60-debt-ceiling-deadline",
        number: 60,
        title: "Debt-Ceiling Deadline",
        text: "Debt-ceiling markets price the projected exhaustion date, extraordinary measures, and legislative options — suspension, raise, and default are distinct outcomes. Track official cash-flow projections rather than commentary, since the effective deadline moves with receipts. Actual default has no modern precedent; the tradable question is usually timing and mechanism.",
      },
      {
        id: "thesis-61-impeachment-and-removal",
        number: 61,
        title: "Impeachment and Removal",
        text: "Impeachment and removal are separate contracts with radically different base rates: a simple majority can impeach, but removal requires a supermajority that has no modern precedent. Price them independently and never let an impeachment vote imply removal. Read whether the contract covers articles introduced, a floor vote, or conviction.",
      },
    ],
  },
  {
    id: "topic-17",
    number: 17,
    title: "Fed & US Macro Data",
    blurb: "",
    theses: [
      {
        id: "thesis-62-central-bank-rate-decisions",
        number: 62,
        title: "Central-Bank Rate Decisions",
        text: "Rate-decision ladders resolve on the announced target at a scheduled meeting, so price the meeting calendar, the projected path, and the difference between the current decision and forward guidance. Compare the market ladder against futures-implied probabilities and require monotonic consistency across the rungs. Non-Fed central banks trade thinner and are often mispriced relative to their own guidance.",
      },
      {
        id: "thesis-63-inflation-threshold-releases",
        number: 63,
        title: "Inflation Threshold Releases",
        text: "CPI and PCE contracts resolve on a specific series, vintage, and rounding convention published by the designated agency at a fixed time. Price the exact series — headline versus core, month-over-month versus year-over-year — and confirm whether later revisions count. Nowcasts and component forecasts are the input; the released print is the resolution.",
      },
      {
        id: "thesis-64-jobs-report-thresholds",
        number: 64,
        title: "Jobs-Report Thresholds",
        text: "Payroll and unemployment contracts resolve on the first published print of a named series unless the rules say otherwise, so revisions usually do not count. Price the survey period, seasonal adjustment, and the historical size of surprise relative to the threshold. A threshold sitting inside the typical surprise band is closer to a coin flip than the narrative suggests.",
      },
      {
        id: "thesis-65-recession-declaration",
        number: 65,
        title: "Recession Declaration",
        text: "Recession contracts resolve on a declaring authority or a mechanical rule, and the declaring body lags by design. Read whether resolution depends on an official determination, two consecutive negative quarters, or another stated rule, because those can diverge for a year or more. Deteriorating data can be real while the contract still resolves NO because the declaration has not arrived.",
      },
    ],
  },
  {
    id: "topic-18",
    number: 18,
    title: "Trade & Tariffs",
    blurb: "",
    theses: [
      {
        id: "thesis-66-tariff-announcement-vs-implementation",
        number: 66,
        title: "Tariff Announcement vs Implementation",
        text: "Announcement, legal instrument, effective date, exemption, and suspension are five separate resolvable events, and a single headline rarely satisfies more than one. Price the statutory authority being used, the required notice period, and litigation risk rather than the rhetoric. Exemptions and carve-outs are the most common way an announced tariff fails to resolve an implementation contract.",
      },
      {
        id: "thesis-67-trade-deal-deadline",
        number: 67,
        title: "Trade-Deal Deadline",
        text: "Trade-agreement markets resolve on a specifically defined milestone — framework, signature, ratification, or entry into force — and negotiators routinely announce progress that satisfies none of them. Price negotiating rounds, domestic ratification requirements, and deadline extensions, and treat \"agreement in principle\" as distinct from a signed text. Extensions are the base case in multi-party negotiations.",
      },
    ],
  },
  {
    id: "topic-19",
    number: 19,
    title: "US Policy & Platform Regulation",
    blurb: "",
    theses: [
      {
        id: "thesis-68-tech-platform-ban-and-divestiture",
        number: 68,
        title: "Tech-Platform Ban and Divestiture",
        text: "Platform-ban markets resolve on a specific legal state — statutory deadline, enforcement action, divestiture completion, or app-store removal — and each can occur without the others. Price the litigation calendar, extension authority, and whether a qualifying transaction has actually closed. Enforcement discretion frequently keeps a platform available past a statutory deadline.",
      },
      {
        id: "thesis-69-immigration-executive-action",
        number: 69,
        title: "Immigration Executive Action",
        text: "Immigration-action markets resolve on a published instrument or a formally implemented program, not on stated intent. Price the legal authority, injunction risk, and agency capacity, and distinguish announcement, publication, implementation, and continued operation under litigation. Courts frequently stay these actions, so a signed order does not resolve an implementation contract.",
      },
      {
        id: "thesis-70-border-and-enforcement-thresholds",
        number: 70,
        title: "Border and Enforcement Thresholds",
        text: "Encounter, crossing, and removal thresholds resolve on a specific agency series with a defined release cadence and revision policy. Price the seasonal pattern, policy changes, and reporting lag, and confirm whether the contract counts encounters, apprehensions, or removals, which differ substantially. The published series — not reporting or rhetoric — decides the contract.",
      },
    ],
  },
  {
    id: "topic-20",
    number: 20,
    title: "Approval Ratings & Rhetoric",
    blurb: "",
    theses: [
      {
        id: "thesis-71-approval-rating-thresholds",
        number: 71,
        title: "Approval-Rating Thresholds",
        text: "Approval markets resolve on a named aggregator or a specific poll at a specific time, so the aggregator's methodology is the contract. Price the current level, recent trend, historical volatility of that exact series, and the update schedule, and never substitute a different pollster's number. Approval moves slowly; large short-window jumps are rare absent a major shock.",
      },
      {
        id: "thesis-72-speech-and-mention-markets",
        number: 72,
        title: "Speech and Mention Markets",
        text: "Mention, phrase, and word-count markets are literal-text contracts decided by exact wording rules, event scope, and the transcript source. Price the speaker's habitual patterns, the event format, and the length of the qualifying window, and read whether paraphrase, plural forms, or partial matches count. These resolve on the transcript, so historical frequency in comparable events is the base rate.",
      },
    ],
  },
  {
    id: "topic-21",
    number: 21,
    title: "Iran, Israel & the Gulf",
    blurb: "The fastest-moving geopolitical book. Definitional precision matters more here than anywhere else.",
    theses: [
      {
        id: "thesis-73-escalation-ladder",
        number: 73,
        title: "Escalation Ladder",
        text: "Regional escalation markets form a ladder from rhetoric through strikes, direct state-on-state attack, and sustained campaign, and each rung has its own definitional threshold. Price the rungs together and check consistency: a high probability on a severe rung alongside a low probability on its prerequisite is a tradable inconsistency. Require attribution and official confirmation, since early reports routinely misstate actor and scale.",
      },
      {
        id: "thesis-74-ceasefire-deadline",
        number: 74,
        title: "Ceasefire Deadline",
        text: "Ceasefire contracts resolve on a defined agreement or a verified cessation, so read whether announcement, implementation, or a duration requirement decides it. Price mediator involvement, prior collapse rates, and the specific parties named, and treat a temporary pause as distinct from an agreement. Continued violations after an announcement often mean the contract still resolves NO.",
      },
      {
        id: "thesis-75-direct-military-action",
        number: 75,
        title: "Direct Military Action",
        text: "Contracts on a named state's operations require attribution, target type, and a scale threshold. Distinguish covert action, a single strike, a sustained campaign, and formal declaration, and confirm whether official acknowledgment is required for resolution. Unattributed incidents are the most common source of ambiguous resolution in this family.",
      },
      {
        id: "thesis-76-strait-of-hormuz-and-chokepoint-closure",
        number: 76,
        title: "Strait of Hormuz and Chokepoint Closure",
        text: "Closure markets need a precise definition: full closure, partial disruption, a transit-volume threshold, and insurer withdrawal are different contracts with very different base rates. Full closure is historically rare and economically self-harming, so verify the threshold before paying an elevated price. Track transit counts, insurance rates, and naval posture rather than headlines.",
      },
      {
        id: "thesis-77-proxy-and-non-state-escalation",
        number: 77,
        title: "Proxy and Non-State Escalation",
        text: "Proxy-conflict markets need actor attribution and a defined qualifying act, since groups operate across borders with contested sponsorship. Price the specific named group and geography, and treat claimed responsibility as weaker evidence than verified attribution. Escalation by a proxy does not automatically satisfy a contract naming a state sponsor.",
      },
      {
        id: "thesis-78-nuclear-negotiation-milestones",
        number: 78,
        title: "Nuclear Negotiation Milestones",
        text: "Nuclear-program markets resolve on inspection findings, enrichment thresholds, formal agreements, or determinations from a named authority. Distinguish talks resuming, an interim understanding, a signed framework, and verified technical compliance. Agency reporting cadence — not diplomatic optimism — sets the resolution timeline.",
      },
      {
        id: "thesis-79-hostage-and-prisoner-exchange",
        number: 79,
        title: "Hostage and Prisoner Exchange",
        text: "Exchange markets resolve on completed transfers of specifically defined groups, and partial releases frequently fail the contract's threshold. Price mediator channels, prior deal structure, and whether the rules require all named individuals or a count. Announced deals collapse often enough that completion, not announcement, is the tradable event.",
      },
    ],
  },
  {
    id: "topic-22",
    number: 22,
    title: "Russia & Ukraine",
    blurb: "",
    theses: [
      {
        id: "thesis-80-ceasefire-and-negotiation",
        number: 80,
        title: "Ceasefire and Negotiation",
        text: "Ceasefire contracts here resolve on a defined agreement between named parties, often with a duration or verification requirement. Price negotiating channels, battlefield incentives, and the historical collapse rate of announced pauses, and separate a local or humanitarian pause from a general ceasefire. Leader statements about willingness are not agreements.",
      },
      {
        id: "thesis-81-territorial-control-and-annexation",
        number: 81,
        title: "Territorial Control and Annexation",
        text: "Control markets require a named settlement or region, a control definition, and a verification source, since contested and partial control are common. Price the specific source the rules designate rather than either side's claims, and treat annexation declarations as legal acts distinct from effective control. Front lines move slowly relative to most contract windows.",
      },
      {
        id: "thesis-82-peace-deal-vs-temporary-truce",
        number: 82,
        title: "Peace Deal vs Temporary Truce",
        text: "A comprehensive settlement and a temporary truce are separate contracts with very different probabilities, and the market wording decides which one is in play. Price whether the rules require a signed framework, territorial terms, or only a cessation of hostilities. Partial agreements on specific issues rarely satisfy a comprehensive-peace contract.",
      },
    ],
  },
  {
    id: "topic-23",
    number: 23,
    title: "China & Taiwan",
    blurb: "",
    theses: [
      {
        id: "thesis-83-invasion-by-date-markets",
        number: 83,
        title: "Invasion-by-Date Markets",
        text: "Invasion contracts over short windows have a very low base rate, and elevated prices usually reflect headline risk rather than changed capability. Price observable indicators — mobilization, shipping and airspace disruption, evacuation advisories — against the contract's definition of invasion. Rhetoric and exercise cycles are recurring and largely uninformative.",
      },
      {
        id: "thesis-84-blockade-vs-invasion-vs-quarantine",
        number: 84,
        title: "Blockade vs Invasion vs Quarantine",
        text: "A blockade, a quarantine, an exercise, and an invasion are distinct resolvable events with different thresholds and different probabilities. Read which one the contract names and price it independently — an aggressive exercise can satisfy a blockade contract while failing an invasion contract entirely. Track shipping and insurance data as the observable input.",
      },
    ],
  },
  {
    id: "topic-24",
    number: 24,
    title: "North Korea & Regime Risk",
    blurb: "",
    theses: [
      {
        id: "thesis-85-missile-and-nuclear-tests",
        number: 85,
        title: "Missile and Nuclear Tests",
        text: "Test markets resolve on a defined event type — ballistic launch, ICBM-class launch, satellite attempt, or nuclear detonation — confirmed by a named authority. Price the historical cadence, which is high for launches and very low for detonations, and read whether a failed launch counts. Base rates differ by orders of magnitude across these categories.",
      },
      {
        id: "thesis-86-leadership-and-regime-change",
        number: 86,
        title: "Leadership and Regime Change",
        text: "Regime-change and leadership-exit markets resolve on a formal status change for a named individual — death, resignation, removal, or loss of effective control as defined. Base rates over short windows are low, and unrest is not the same as an exit. Price the defined mechanism and require official confirmation rather than rumor.",
      },
    ],
  },
  {
    id: "topic-25",
    number: 25,
    title: "Global Elections & Governments",
    blurb: "",
    theses: [
      {
        id: "thesis-87-global-election-fields",
        number: 87,
        title: "Global Election Fields",
        text: "Non-US election markets require country-specific rules: electoral systems, coalition thresholds, and the body that formally declares a winner all differ substantially. Price the specific system — proportional, first-past-the-post, two-round — rather than importing US intuitions, and confirm the resolution authority and date. These books are thinner, so definitional errors are more common and the spread must compensate.",
      },
      {
        id: "thesis-88-coalition-formation-and-government",
        number: 88,
        title: "Coalition Formation and Government",
        text: "In multiparty systems the election result and the resulting government are separate contracts, and formation can take weeks or months. Price coalition arithmetic, stated red lines, and historical formation times against the contract deadline. A party winning the most seats does not resolve a \"forms the government\" contract.",
      },
      {
        id: "thesis-89-snap-elections-and-confidence-votes",
        number: 89,
        title: "Snap Elections and Confidence Votes",
        text: "Early-election and no-confidence markets resolve on a formal act — dissolution, a scheduled date, or a recorded vote — within the window. Price who holds dissolution power, fixed-term rules, and the incumbent's incentive, and separate calling an election from the election occurring. Leadership challenges and confidence votes have low base rates absent a visible parliamentary trigger.",
      },
    ],
  },
  {
    id: "topic-26",
    number: 26,
    title: "Sanctions, Oil & Logistics",
    blurb: "",
    theses: [
      {
        id: "thesis-90-sanctions-escalation-and-relief",
        number: 90,
        title: "Sanctions Escalation and Relief",
        text: "Sanctions markets resolve on a designation, a delisting, or a defined package published by a named authority. Price the issuing body, the legal mechanism, and whether secondary sanctions or specific named entities are required, and distinguish announcement from entry into force. Relief is usually slower and more conditional than escalation.",
      },
      {
        id: "thesis-91-oil-and-commodity-confirmation",
        number: 91,
        title: "Oil and Commodity Confirmation",
        text: "Oil and commodity markets both trade in their own right and serve as the confirmation signal for conflict-escalation contracts. A geopolitical headline that does not move crude, freight, or insurance is usually not going to resolve an escalation contract. Read the exact benchmark, expiry, and settlement source, since Brent and WTI ladders are separate books.",
      },
    ],
  },
  {
    id: "topic-27",
    number: 27,
    title: "Desk Discipline",
    blurb: "These five map to no market. They are the reason the other 91 make money.",
    theses: [
      {
        id: "thesis-92-crypto-contract-quality-filter",
        number: 92,
        title: "Crypto Contract Quality Filter",
        text: "Before any crypto position: confirm the exact resolution source, the timezone and cutoff, the touch-versus-close rule, current depth and spread, and whether a related market on the same event offers a better price. Reject the market when the settlement reference is ambiguous or the spread exceeds the estimated edge. A correct forecast on a badly specified contract is still a loss.",
      },
      {
        id: "thesis-93-political-contract-quality-filter",
        number: 93,
        title: "Political Contract Quality Filter",
        text: "Before any politics or geopolitics position: identify the declaring authority, the exact qualifying act, the counting convention, whether official acknowledgment is required, and what happens if the event is partial or delayed. Reject markets whose definitions cannot be verified from a primary source. Most losses in this book come from definitional error, not forecasting error.",
      },
      {
        id: "thesis-94-breaking-news-overreaction",
        number: 94,
        title: "Breaking-News Overreaction",
        text: "The first minutes after a wake event systematically overreact, then partially revert as details and attribution arrive. Wait for a primary source and one independent confirmation before entering, and treat the reversion window as the tradable phase rather than the initial spike. This applies to every wake entity — `iran`, `trump`, `ukraine`, `taiwan`, `bitcoin`.",
      },
      {
        id: "thesis-95-crypto-cross-market-consistency",
        number: 95,
        title: "Crypto Cross-Market Consistency",
        text: "Related crypto contracts must imply a coherent joint distribution: price ladders, ETF approvals, legislation, and up/down series on the same asset and window cannot contradict each other. Scan for inconsistencies across related markets and expiries before taking any single directional view. The inconsistency is usually a better risk-adjusted trade than the outright.",
      },
      {
        id: "thesis-96-political-joint-distribution-filter",
        number: 96,
        title: "Political Joint-Distribution Filter",
        text: "Election, appointment, legal, conflict, and macro contracts frequently share underlying drivers, so verify that the whole book implies one coherent world state. A position set that requires contradictory outcomes is a concentrated bet, not a diversified one. Check correlation across sections before adding exposure.",
      },
    ],
  },
];

export function thesisComposerPrompt(thesis: ThesisEntry): string {
  return `${thesis.title}. ${thesis.text}`.trim();
}
