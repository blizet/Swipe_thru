import Link from "next/link";
import { Inter, Playfair_Display } from "next/font/google";
import { cn } from "@/lib/utils";

/*
 * The landing site's pricing page (ConduenceLandingPage
 * src/components/pricing/PricingPage.tsx), inside the app. Copy, frames and
 * fonts match it; only the buttons differ, because a visitor here is already
 * signed in: Beta goes to the credit top-up, the onboarding call opens the
 * landing site's founder page.
 */

const ui = Inter({ subsets: ["latin"], variable: "--font-pricing-ui", display: "swap" });
const display = Playfair_Display({
  subsets: ["latin"],
  weight: ["400", "500", "700", "900"],
  variable: "--font-pricing-display",
  display: "swap",
});

const LANDING_URL = (process.env.NEXT_PUBLIC_LANDING_URL || "https://conduence.xyz").replace(/\/+$/, "");

const ACCENT = "#48A8D0";
const INK = "#140206";
const LINE = "rgba(20,2,6,0.12)";
const CREAM = "#F5F4F1";
const FRAME = "border-[2.5px] border-[#140206] shadow-[5px_5px_0_0_#140206]";
const DISPLAY_FONT = "[font-family:var(--font-pricing-display),Georgia,serif]";
const UI_FONT = "[font-family:var(--font-pricing-ui),system-ui,sans-serif]";

const PLANS = [
  {
    name: "Beta",
    eyebrow: "Starter",
    tone: "accent" as const,
    summary: "Start with 20,000 free CP, then receive 4,000 CP every month.",
    cta: "Get started",
    href: "/settings/billing",
    external: false,
    includesLabel: "Includes:",
    includes: [
      "20,000 free CP for new accounts",
      "4,000 free CP every month after your starting grant",
      "Top up from $5, 200 CP per $1",
      "Mind mesh for your reasoning",
      "Trace for every run",
      "Voice for mind mesh",
      "Library of tools and triggers",
    ],
  },
  {
    name: "Pay as you go",
    eyebrow: "Usage",
    tone: "plain" as const,
    summary: "Billed for what you run, with a direct line when the book needs it.",
    cta: "Book an onboarding call",
    href: `${LANDING_URL}/talk-to-founder`,
    external: true,
    includesLabel: "Everything in beta, plus:",
    includes: [
      "Usage-based billing",
      "Agent Studio, no code",
      "Paper simulator on live data",
      "Telegram or Discord",
      "Priority support",
    ],
  },
] as const;

function Check() {
  return (
    <svg viewBox="0 0 24 24" className="mt-0.5 size-4 shrink-0" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden>
      <path d="M20 6 9 17l-5-5" />
    </svg>
  );
}

function FeatureList({ label, items }: { label: string; items: readonly string[] }) {
  return (
    <div className="mt-6 border-t pt-5" style={{ borderColor: LINE }}>
      <p className={cn("m-0 text-[0.95rem] text-[#8A8A8A]", UI_FONT)}>{label}</p>
      <ul className={cn("m-0 mt-3 flex list-none flex-col gap-2 p-0", DISPLAY_FONT)}>
        {items.map((item) => (
          <li key={item} className="flex items-start gap-3 text-[0.98rem] leading-snug">
            <Check />
            <span>{item}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function PricingPage() {
  const ctaClass = cn(
    "mt-4 inline-flex w-full items-center justify-center px-5 py-2.5 text-center text-[0.9rem] font-medium transition-colors hover:bg-[#3b96bc]",
    UI_FONT,
    FRAME,
  );
  return (
    <div className={cn(ui.variable, display.variable, "h-dvh overflow-y-auto bg-white text-black")}>
      <header className="mx-auto flex w-full max-w-7xl items-center justify-between gap-4 px-6 pt-6 lg:px-8">
        <Link href="/desk" className="flex min-w-0 items-center gap-2" aria-label="Conduence home">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/images/brand_logo.png" alt="" className="size-[18.7px] shrink-0 rounded-full object-contain invert" aria-hidden="true" />
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/images/conduence-wordmark.png" alt="" className="h-[11.9px] w-auto object-contain" aria-hidden="true" />
        </Link>
        <Link
          href="/desk"
          className={cn(
            "border-[2px] border-[#140206] bg-white px-4 py-2 text-[0.78rem] font-medium uppercase tracking-[0.12em] shadow-[3px_3px_0_0_#140206] transition-colors hover:bg-[#F5F4F1]",
            UI_FONT,
          )}
        >
          Back to Desk
        </Link>
      </header>
      <div className="mx-auto w-full max-w-7xl px-6 pt-12 pb-8 md:pt-16 lg:px-8">
        <h1 className={cn("m-0 text-center text-[2.45rem] font-normal leading-[0.98] tracking-[-0.02em] md:text-[3rem]", DISPLAY_FONT)}>
          Pay as you Go
        </h1>
        <p className={cn("m-0 mx-auto mt-4 max-w-4xl text-balance text-center text-[1.15rem] leading-[1.35] text-[#6B6B6B] md:text-[1.35rem]", DISPLAY_FONT)}>
          Start creating your Second Brain running on the fastest agentic Trading Operating System for Agents
        </p>
      </div>

      <div className="mx-auto w-full max-w-5xl px-6 pb-20 lg:px-8">
        <section id="plans">
          <div className="grid grid-cols-1 items-stretch gap-8 md:grid-cols-2">
            {PLANS.map((plan) => (
              <article key={plan.name} className={cn("flex h-full flex-col bg-white p-4", FRAME)}>
                <div
                  className="relative min-h-[12rem] overflow-hidden p-5 md:px-6 md:py-7"
                  style={{
                    background:
                      plan.tone === "accent" ? "linear-gradient(165deg, #d7f0f8 0%, #48A8D0 100%)" : CREAM,
                  }}
                >
                  <p className={cn("relative m-0 mb-2 text-[0.8rem] font-medium uppercase tracking-[0.08em] text-black/55", UI_FONT)}>
                    {plan.eyebrow}
                  </p>
                  <h2 className={cn("relative m-0 text-[2.15rem] font-normal leading-none tracking-[-0.04em] md:text-[2.35rem]", DISPLAY_FONT)}>
                    {plan.name}
                  </h2>
                  <p className={cn("relative m-0 mt-3 max-w-[22rem] text-[0.9rem] leading-[1.45] text-black/70", UI_FONT)}>
                    {plan.summary}
                  </p>
                </div>
                {plan.external ? (
                  <a
                    href={plan.href}
                    target="_blank"
                    rel="noopener noreferrer"
                    className={ctaClass}
                    style={{ background: ACCENT, color: INK }}
                  >
                    {plan.cta}
                  </a>
                ) : (
                  <Link href={plan.href} className={ctaClass} style={{ background: ACCENT, color: INK }}>
                    {plan.cta}
                  </Link>
                )}
                <FeatureList label={plan.includesLabel} items={plan.includes} />
              </article>
            ))}
          </div>
        </section>
      </div>
    </div>
  );
}

export default PricingPage;
