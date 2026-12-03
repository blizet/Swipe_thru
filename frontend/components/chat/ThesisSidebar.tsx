"use client";

import { useEffect, useId, useRef, useState } from "react";
import {
  THESIS_TOPICS,
  thesisComposerPrompt,
  type ThesisEntry,
} from "@/lib/chat/thesisCatalog";
import type { DeskChatMode } from "@/lib/chat/deskSessionMode";
import {
  getSelectedThesis,
  selectThesis,
  subscribeThesisSelection,
} from "@/lib/chat/thesisPicker";
import { cn } from "@/lib/utils";

type ThesisLibraryProps = {
  mode: DeskChatMode;
  onPromptSelect: (prompt: string) => void;
};

type ThesisSection = {
  id: string;
  title: string;
  theses: ThesisEntry[];
};

const ALL_THESES = THESIS_TOPICS.flatMap((topic) => topic.theses);

/** Brainstorm welcome tabs. Shape keeps Digital assets / Macro / Global affairs. */
const BRAINSTORM_SECTIONS = [
  // Each Discover ask is answerable from the live sources Brainstorm can
  // reach (OpenNews on-chain/market feeds, prediction markets, smart money).
  {
    id: "discover",
    title: "Discover",
    prompts: [
      "Show markets for geopolitics",
      "Give me a postmortem report for wallet 0x…",
      "Find wallets that trade like 0x…",
      "What's trending on Polymarket right now?",
      "Show me the hottest markets",
      "Show me Elon Musk markets",
      "Show markets on the Fed rate decision",
    ],
  },
  {
    id: "strategize",
    title: "Strategize",
    prompts: [
      "Turn my strongest view into a strategy I can deploy as an agent",
      "Read the market and help me choose a strategy to match the current conditions",
      "Help me fade the crowd by following the smart money",
      "Catch breakouts early, as smart money starts piling in",
    ],
  },
] as const;

const THESES_BY_ID = new Map(ALL_THESES.map((thesis) => [thesis.id, thesis]));

/** Hand-picked by id so each tab holds what its title says. */
function pickTheses(ids: readonly string[]): ThesisEntry[] {
  return ids.flatMap((id) => {
    const thesis = THESES_BY_ID.get(id);
    return thesis ? [thesis] : [];
  });
}

const THESIS_SECTIONS: ThesisSection[] = [
  {
    id: "digital-assets",
    title: "Digital assets",
    theses: pickTheses([
      "thesis-01-bitcoin-intraday-direction",
      "thesis-04-bitcoin-all-time-high-deadline",
      "thesis-06-funding-and-positioning-reset",
      "thesis-08-liquidation-cascade",
      "thesis-09-ethereum-direction-and-beta",
      "thesis-12-solana-high-beta-direction",
      "thesis-18-etf-flow-direction",
      "thesis-19-stablecoin-depeg-risk",
      "thesis-26-sec-enforcement-and-agency-action",
      "thesis-28-exchange-insolvency-and-reserve-risk",
    ]),
  },
  {
    id: "macro-policy",
    title: "Macro & policy",
    theses: pickTheses([
      "thesis-35-fed-path-to-crypto",
      "thesis-36-data-prints-to-crypto",
      "thesis-62-central-bank-rate-decisions",
      "thesis-63-inflation-threshold-releases",
      "thesis-64-jobs-report-thresholds",
      "thesis-65-recession-declaration",
      "thesis-66-tariff-announcement-vs-implementation",
      "thesis-67-trade-deal-deadline",
      "thesis-57-government-shutdown-occurrence",
      "thesis-60-debt-ceiling-deadline",
    ]),
  },
  {
    id: "global-affairs",
    title: "Global affairs",
    theses: pickTheses([
      "thesis-73-escalation-ladder",
      "thesis-74-ceasefire-deadline",
      "thesis-76-strait-of-hormuz-and-chokepoint-closure",
      "thesis-78-nuclear-negotiation-milestones",
      "thesis-80-ceasefire-and-negotiation",
      "thesis-82-peace-deal-vs-temporary-truce",
      "thesis-84-blockade-vs-invasion-vs-quarantine",
      "thesis-87-global-election-fields",
      "thesis-90-sanctions-escalation-and-relief",
      "thesis-91-oil-and-commodity-confirmation",
    ]),
  },
];

export function ThesisLibrary({ mode, onPromptSelect }: ThesisLibraryProps) {
  const [tab, setTab] = useState(THESIS_SECTIONS[0].id);
  const [selectedId, setSelectedId] = useState<string | null>(
    () => getSelectedThesis()?.id ?? null,
  );
  const [selectedStarter, setSelectedStarter] = useState<string | null>(null);
  const [brainstormTab, setBrainstormTab] = useState<
    (typeof BRAINSTORM_SECTIONS)[number]["id"]
  >(BRAINSTORM_SECTIONS[0].id);

  useEffect(() => {
    return subscribeThesisSelection((selection) => {
      setSelectedId(selection?.id ?? null);
    });
  }, []);

  const active =
    THESIS_SECTIONS.find((section) => section.id === tab) || THESIS_SECTIONS[0];

  if (mode === "brainstorm") {
    const section =
      BRAINSTORM_SECTIONS.find((item) => item.id === brainstormTab) ||
      BRAINSTORM_SECTIONS[0];
    return (
      <section
        className="thesis-library thesis-library--brainstorm"
        aria-label="Brainstorm starting points"
      >
        <div
          className="thesis-library__tabs"
          role="tablist"
          aria-label="Brainstorm topics"
        >
          {BRAINSTORM_SECTIONS.map((item) => {
            const selected = item.id === section.id;
            return (
              <button
                key={item.id}
                type="button"
                role="tab"
                aria-selected={selected}
                className={selected ? "is-active" : undefined}
                onClick={() => setBrainstormTab(item.id)}
              >
                <span
                  className={
                    item.id === "discover"
                      ? "thesis-library__dot"
                      : "thesis-library__diamond"
                  }
                  aria-hidden="true"
                />
                {item.title}
              </button>
            );
          })}
        </div>
        <div className="thesis-library__items" role="tabpanel">
          {section.prompts.map((prompt) => (
            <button
              key={prompt}
              type="button"
              className={cn(
                "thesis-library__item",
                selectedStarter === prompt && "is-selected",
              )}
              aria-pressed={selectedStarter === prompt}
              onClick={() => {
                setSelectedStarter(prompt);
                onPromptSelect(prompt);
              }}
            >
              {prompt}
            </button>
          ))}
        </div>
      </section>
    );
  }

  return (
    <section className="thesis-library" aria-label="Thesis starting points">
      <div
        className="thesis-library__tabs"
        role="tablist"
        aria-label="Thesis topics"
      >
        {THESIS_SECTIONS.map((section) => {
          const selected = section.id === active.id;
          return (
            <button
              key={section.id}
              type="button"
              className={selected ? "is-active" : undefined}
              role="tab"
              aria-selected={selected}
              onClick={() => setTab(section.id)}
            >
              <span className="thesis-library__dot" aria-hidden="true" />
              {section.title}
            </button>
          );
        })}
      </div>
      <div className="thesis-library__scroll">
      <div className="thesis-library__items" role="tabpanel">
        {active.theses.map((thesis) => (
          <button
            key={thesis.id}
            type="button"
            className={cn(
              "thesis-library__item",
              selectedId === thesis.id && "is-selected",
            )}
            aria-pressed={selectedId === thesis.id}
            onClick={() => {
              const prompt = thesisComposerPrompt(thesis);
              selectThesis({ id: thesis.id, prompt });
              onPromptSelect(prompt);
            }}
          >
            {thesis.title}
          </button>
        ))}
      </div>
      </div>
    </section>
  );
}

type QuickItem = { key: string; label: string; prompt: string; thesisId?: string };
type QuickSection = { id: string; title: string; icon: "dot" | "diamond"; items: QuickItem[] };

/** The welcome tabs, as the chip row above an ongoing chat's composer shows them. */
function quickSections(mode: DeskChatMode): QuickSection[] {
  if (mode === "brainstorm") {
    return BRAINSTORM_SECTIONS.map((section) => ({
      id: section.id,
      title: section.title,
      icon: section.id === "discover" ? "dot" : "diamond",
      items: section.prompts.map((prompt) => ({ key: prompt, label: prompt, prompt })),
    }));
  }
  return THESIS_SECTIONS.map((section) => ({
    id: section.id,
    title: section.title,
    icon: "dot",
    items: section.theses.map((thesis) => ({
      key: thesis.id,
      label: thesis.title,
      prompt: thesisComposerPrompt(thesis),
      thesisId: thesis.id,
    })),
  }));
}

/**
 * Starting points mid-conversation: a chip per welcome tab sits on top of the
 * composer, and a chip opens its prompts in a card above it. Picking one fills
 * the composer, exactly like the welcome list.
 */
export function ComposerQuickPrompts({
  mode,
  disabled,
  onPromptSelect,
}: ThesisLibraryProps & { disabled?: boolean }) {
  const sections = quickSections(mode);
  const [openId, setOpenId] = useState<string | null>(null);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const panelId = useId();
  const open = sections.find((section) => section.id === openId) || null;

  useEffect(() => {
    if (!openId) return;
    function onDocClick(event: MouseEvent) {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpenId(null);
    }
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") setOpenId(null);
    }
    document.addEventListener("mousedown", onDocClick);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      document.removeEventListener("keydown", onKey);
    };
  }, [openId]);

  // A mode switch swaps the chips; a card left open would list the old ones.
  const [lastMode, setLastMode] = useState(mode);
  if (lastMode !== mode) {
    setLastMode(mode);
    setOpenId(null);
  }

  if (!sections.length) return null;

  return (
    // In the composer's own column and in the dock's flow: opening a list makes
    // the dock taller, so the chat above moves up instead of being covered.
    <div ref={rootRef} className="composer-quick mb-2 flex flex-col gap-1.5">
      {open ? (
        <div
          id={panelId}
          role="group"
          aria-label={`${open.title} prompts`}
          className="flex max-h-[min(40vh,320px)] flex-col overflow-y-auto overscroll-contain [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
        >
          {open.items.map((item) => (
            <button
              key={item.key}
              type="button"
              className="w-full shrink-0 rounded-full px-3.5 py-2 text-left text-[14px] leading-snug text-[#3f3f46] transition-colors hover:bg-[#f4f4f5] hover:text-[#18181b] focus-visible:bg-[#f4f4f5] focus-visible:outline-none"
              onClick={() => {
                if (item.thesisId) selectThesis({ id: item.thesisId, prompt: item.prompt });
                onPromptSelect(item.prompt);
                setOpenId(null);
              }}
            >
              {item.label}
            </button>
          ))}
        </div>
      ) : null}

      <div
        className="flex items-center gap-1.5 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
        aria-label={mode === "brainstorm" ? "Brainstorm starting points" : "Thesis starting points"}
      >
        {sections.map((section) => {
          const selected = section.id === openId;
          return (
            <button
              key={section.id}
              type="button"
              disabled={disabled}
              aria-expanded={selected}
              aria-controls={selected ? panelId : undefined}
              onClick={() => setOpenId(selected ? null : section.id)}
              className={cn(
                "inline-flex h-8 shrink-0 items-center gap-1.5 rounded-full border px-3 text-[12.5px] leading-none whitespace-nowrap transition-colors disabled:opacity-50",
                selected
                  ? "border-black/15 bg-[#f4f4f5] font-semibold text-[#18181b]"
                  : "border-black/10 bg-white/90 font-medium text-[#3f3f46] hover:bg-[#f4f4f5]",
              )}
            >
              <span
                className={section.icon === "dot" ? "thesis-library__dot" : "thesis-library__diamond"}
                aria-hidden="true"
              />
              {section.title}
            </button>
          );
        })}
      </div>
    </div>
  );
}

export default ThesisLibrary;
