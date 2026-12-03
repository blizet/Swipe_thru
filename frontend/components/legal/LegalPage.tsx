import Link from "next/link";
import type { ReactNode } from "react";
import { PixelMotif } from "@/components/auth/PixelMotif";

const UPDATED = "September 30, 2026";
const CONTACT_EMAIL = "contact@conduence.xyz";

const DOCS = [
  { key: "privacy", label: "Privacy Policy", href: "/privacy-policy" },
  { key: "terms", label: "Terms of Service", href: "/terms-of-service" },
] as const;

const TICKS =
  "repeating-linear-gradient(90deg, transparent 0px, transparent 2px, #C9C0B4 2px, #C9C0B4 3px)";

export type LegalDoc = (typeof DOCS)[number]["key"];

export type LegalSection = {
  id: string;
  title: string;
  body: ReactNode;
};

type LegalPageProps = {
  doc: LegalDoc;
  title: string;
  summary: string;
  sections: LegalSection[];
};

function sectionNumber(index: number) {
  return String(index + 1).padStart(2, "0");
}

function DocSwitch({ doc }: { doc: LegalDoc }) {
  return (
    <nav aria-label="Legal documents" className="inline-flex border border-[#0B0B0C] bg-white">
      {DOCS.map((item, index) => {
        const active = item.key === doc;
        return (
          <Link
            key={item.key}
            href={item.href}
            aria-current={active ? "page" : undefined}
            className={`px-3 py-2 font-mono text-[11px] tracking-[0.14em] uppercase transition-colors sm:px-4 ${
              index !== 0 ? "border-l border-[#0B0B0C]" : ""
            } ${active ? "bg-[#1A1A1C] text-white" : "text-[#1A1A1C] hover:bg-[#EFEAE2]"}`}
          >
            {item.label}
          </Link>
        );
      })}
    </nav>
  );
}

function Contents({ sections }: { sections: LegalSection[] }) {
  return (
    <nav aria-label="On this page" className="sticky top-8">
      <p className="font-mono text-[11px] tracking-[0.16em] text-[#6F6A64] uppercase">
        On this page
      </p>
      <ol className="mt-4 border-l border-[#0B0B0C]">
        {sections.map((section, index) => (
          <li key={section.id}>
            <a
              href={`#${section.id}`}
              className="-ml-px flex gap-3 border-l-2 border-transparent py-1.5 pl-4 font-mono text-[12px] leading-snug text-[#6F6A64] transition-colors hover:border-[#48A8D0] hover:text-[#1A1A1C]"
            >
              <span className="shrink-0 text-[#1A1A1C]">{sectionNumber(index)}</span>
              <span>{section.title}</span>
            </a>
          </li>
        ))}
      </ol>
    </nav>
  );
}

function ContactCard({ doc }: { doc: LegalDoc }) {
  const other = DOCS.find((item) => item.key !== doc)!;
  return (
    <section
      aria-labelledby="legal-contact"
      className="mt-16 border border-[#0B0B0C] bg-[#F7F4EE] px-6 py-8 sm:px-10"
    >
      <p className="font-mono text-[11px] tracking-[0.16em] text-[#6F6A64] uppercase">Contact</p>
      <h2 id="legal-contact" className="auth-display mt-3 text-[34px] leading-tight">
        Questions about this document?
      </h2>
      <p className="mt-3 font-mono text-[13px] leading-relaxed text-[#6F6A64]">
        Email us about data requests, account deletion, or anything on this page.
      </p>
      <div className="mt-6 grid gap-3 sm:grid-cols-2">
        <a
          href={`mailto:${CONTACT_EMAIL}`}
          className="inline-flex h-10 items-center justify-center border border-[#0B0B0C] bg-[#48A8D0] px-4 font-mono text-[12px] tracking-[0.12em] text-[#0B0B0C] uppercase shadow-[4px_4px_0_0_#0B0B0C] transition-all duration-150 hover:bg-[#3A96BC] active:translate-x-[2px] active:translate-y-[2px] active:shadow-[2px_2px_0_0_#0B0B0C]"
        >
          {CONTACT_EMAIL}
        </a>
        <Link
          href={other.href}
          className="inline-flex h-10 items-center justify-center border border-[#9A9A9A] bg-white px-4 font-mono text-[12px] tracking-[0.12em] text-[#1A1A1C] uppercase shadow-[2px_2px_0_0_rgba(26,26,28,0.22)] transition-all duration-150 hover:bg-[#EFEAE2] active:translate-x-px active:translate-y-px active:shadow-none"
        >
          Read the {other.label}
        </Link>
      </div>
    </section>
  );
}

export function LegalPage({ doc, title, summary, sections }: LegalPageProps) {
  return (
    <div className="legal-page min-h-svh">
      <header className="border-b border-[#0B0B0C] bg-white">
        <div className="mx-auto flex max-w-6xl items-center justify-between gap-4 px-6 py-5 sm:px-10">
          <Link href="/desk" className="flex items-center">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src="/images/conduence-wordmark.png"
              alt="Conduence"
              className="h-[16px] w-auto object-contain"
            />
          </Link>
          <Link
            href="/desk"
            className="inline-flex h-9 items-center border border-[#0B0B0C] bg-[#48A8D0] px-4 font-mono text-[12px] tracking-[0.12em] text-[#0B0B0C] uppercase shadow-[3px_3px_0_0_#0B0B0C] transition-all duration-150 hover:bg-[#3A96BC] active:translate-x-[2px] active:translate-y-[2px] active:shadow-[1px_1px_0_0_#0B0B0C]"
          >
            Open app
          </Link>
        </div>
      </header>

      <section className="relative overflow-hidden border-b border-[#0B0B0C] bg-white">
        <PixelMotif className="max-lg:hidden" />
        <div className="relative mx-auto max-w-6xl px-6 py-14 sm:px-10 sm:py-20">
          <DocSwitch doc={doc} />
          <h1 className="auth-display mt-8 text-[clamp(44px,7vw,80px)] leading-[0.95]">{title}</h1>
          <p className="mt-6 max-w-2xl font-mono text-[14px] leading-relaxed text-[#6F6A64]">
            {summary}
          </p>
          <div className="mt-8 flex flex-wrap gap-3 font-mono text-[11px] tracking-[0.16em] uppercase">
            <span className="border border-dashed border-[#C9C3B8] px-3 py-2 text-[#6F6A64]">
              Last updated <span className="text-[#1A1A1C]">{UPDATED}</span>
            </span>
            <span className="border border-dashed border-[#C9C3B8] px-3 py-2 text-[#6F6A64]">
              <span className="text-[#1A1A1C]">{sections.length}</span> sections
            </span>
          </div>
        </div>
      </section>

      <main className="mx-auto grid max-w-6xl gap-12 px-6 py-12 sm:px-10 sm:py-16 lg:grid-cols-[220px_minmax(0,1fr)] lg:gap-16">
        <aside className="max-lg:hidden">
          <Contents sections={sections} />
        </aside>

        <div className="min-w-0">
          <div className="max-w-3xl pr-3 pb-3">
            <div className="relative">
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-0 translate-x-3 translate-y-3 border-2 border-[#1A1A1C] bg-white"
              />
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-0 translate-x-1.5 translate-y-1.5 border-2 border-[#1A1A1C] bg-white"
              />
              <article className="legal-prose relative border-2 border-[#1A1A1C] bg-white">
                {sections.map((section, index) => (
                  <section
                    key={section.id}
                    id={section.id}
                    aria-labelledby={`${section.id}-title`}
                    className="scroll-mt-8 border-b border-dashed border-[#C9C3B8] px-6 py-9 last:border-b-0 sm:px-10 sm:py-10"
                  >
                    <div className="flex items-start gap-4">
                      <span
                        aria-hidden="true"
                        className="mt-0.5 flex size-8 shrink-0 items-center justify-center bg-[#48A8D0] font-mono text-[12px] text-[#0B0B0C]"
                      >
                        {sectionNumber(index)}
                      </span>
                      <h2
                        id={`${section.id}-title`}
                        className="auth-display text-[clamp(26px,3vw,32px)] leading-tight"
                      >
                        {section.title}
                      </h2>
                    </div>
                    <div className="mt-5 sm:pl-12">{section.body}</div>
                  </section>
                ))}
              </article>
            </div>

            <ContactCard doc={doc} />
          </div>
        </div>
      </main>

      <footer className="bg-white">
        <div aria-hidden="true" className="h-3" style={{ background: TICKS }} />
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-4 px-6 py-6 font-mono text-xs text-[#6F6A64] sm:px-10">
          <span>© 2026 Conduence</span>
          <nav aria-label="Legal" className="flex gap-5">
            {DOCS.map((item) => (
              <Link
                key={item.key}
                href={item.href}
                aria-current={item.key === doc ? "page" : undefined}
                className={`underline underline-offset-4 hover:text-[#1A1A1C] ${
                  item.key === doc ? "text-[#1A1A1C]" : ""
                }`}
              >
                {item.label}
              </Link>
            ))}
          </nav>
        </div>
      </footer>
    </div>
  );
}
