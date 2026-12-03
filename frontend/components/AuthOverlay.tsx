"use client";

import {
  FormEvent,
  useEffect,
  useState,
  type ReactNode,
} from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth";
import { authHref, guestPath, safeNextPath } from "@/lib/auth-routes";
import { PixelMotif } from "@/components/auth/PixelMotif";

const ACCENT = "#48A8D0";

function MicrosoftLogo() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden className="h-[1em] w-[1em] shrink-0">
      <path fill="#f25022" d="M0 0h11.408v11.408H0z" />
      <path fill="#7fba00" d="M12.594 0H24v11.408H12.594z" />
      <path fill="#00a4ef" d="M0 12.594h11.408V24H0z" />
      <path fill="#ffb900" d="M12.594 12.594H24V24H12.594z" />
    </svg>
  );
}

function NvidiaLogo() {
  return (
    <svg viewBox="0 0 18.947 20" aria-hidden className="h-[1em] w-[1em] shrink-0">
      <path
        d="M129.832 124.085v-1.807c.175-.013.353-.022.533-.028 4.941-.155 8.183 4.246 8.183 4.246s-3.5 4.863-7.255 4.863a4.553 4.553 0 0 1-1.461-.234v-5.478c1.924.232 2.31 1.082 3.467 3.01l2.572-2.169a6.81 6.81 0 0 0-5.042-2.462 9.328 9.328 0 0 0-1 .059m0-5.968v2.7c.177-.014.355-.025.533-.032 6.871-.232 11.348 5.635 11.348 5.635s-5.142 6.253-10.5 6.253a7.906 7.906 0 0 1-1.383-.122v1.668a9.1 9.1 0 0 0 1.151.075c4.985 0 8.59-2.546 12.081-5.559.578.463 2.948 1.591 3.435 2.085-3.319 2.778-11.055 5.018-15.44 5.018-.423 0-.829-.026-1.228-.064v2.344h18.947v-20Zm0 13.009v1.424c-4.611-.822-5.89-5.615-5.89-5.615a9.967 9.967 0 0 1 5.89-2.85v1.563h-.007a4.424 4.424 0 0 0-3.437 1.571s.845 3.035 3.444 3.908m-8.189-4.4a11.419 11.419 0 0 1 8.189-4.449v-1.463c-6.043.485-11.277 5.6-11.277 5.6s2.964 8.569 11.277 9.354v-1.555c-6.101-.781-8.189-7.5-8.189-7.5Z"
        transform="translate(-118.555 -118.117)"
        fill="#74b71b"
      />
    </svg>
  );
}

const BACKERS = [
  {
    name: "NVIDIA",
    Logo: NvidiaLogo,
    labelClassName: "text-[0.91em]",
    sizeClassName: "text-[clamp(1.25rem,2.65vw,1.55rem)]",
  },
  {
    name: "Microsoft",
    Logo: MicrosoftLogo,
    labelClassName: "text-[0.91em]",
    sizeClassName: "",
  },
] as const;

const STORIES = [
  {
    label: "Conduence",
    quote: "I am your reasoning and your perception, scaled past every limit.",
    name: "Conduence",
    role: "The trading layer for agents",
    stats: [
      { value: "850 ms", label: "from market event to agent awake" },
      { value: "1.3%", label: "divergence from how you decide" },
    ],
  },
  {
    label: "Thesis",
    quote:
      "Every pass through a market files what matters, then the next one starts from that.",
    name: "Thesis that compounds",
    role: "Shape it, revise it, keep the record",
    stats: [
      { value: "Each pass", label: "filed in memory" },
      { value: "Your rules", label: "agents follow them" },
    ],
  },
  {
    label: "Desk",
    quote: "Brainstorm the market, set the controls, and leave the rest to the agent.",
    name: "One desk",
    role: "Markets, memory, and tools together in one layer",
    stats: [
      { value: "No card", label: "to start" },
      { value: "Free CP", label: "on a new account" },
    ],
  },
] as const;

const inputClass =
  "h-12 w-full rounded-none border border-[#0B0B0C] bg-white px-3 py-2 font-mono text-[15px] text-[#1A1A1C] placeholder:text-[#8A847C] focus-visible:outline-none";

function AuthShowcase() {
  const [index, setIndex] = useState(0);
  const story = STORIES[index];

  return (
    <aside className="auth-screen__aside relative h-full min-h-svh bg-white">
      <PixelMotif />
      <div className="relative flex h-full flex-col justify-center overflow-y-auto">
        <div className="mx-auto flex w-full max-w-xl flex-col px-8 py-12 sm:px-10">
          <div
            aria-label="Supported by"
            className="mr-4 flex flex-wrap items-center justify-center gap-x-[clamp(0.75rem,2vw,1.25rem)] gap-y-2 bg-white px-[5%] py-[clamp(0.9rem,2vw,1.25rem)] text-center text-black"
          >
            <span className="font-mono text-[clamp(0.680625rem,0.1815vw+0.605rem,0.75625rem)] font-semibold tracking-[0.34em] text-black uppercase">
              Supported by
            </span>
            {BACKERS.map(({ name, Logo, labelClassName, sizeClassName }, backerIndex) => (
              <span key={name} className="flex items-center gap-x-[clamp(0.75rem,2vw,1.25rem)]">
                {backerIndex !== 0 ? (
                  <span className="text-black/25" aria-hidden="true">
                    ·
                  </span>
                ) : null}
                <span
                  className={`flex items-center gap-x-[clamp(0.4rem,1vw,0.6rem)] text-black/80 ${sizeClassName || "text-[clamp(1.1rem,2.4vw,1.4rem)]"}`}
                >
                  <Logo />
                  <span
                    className={`auth-display tracking-[-0.01em] text-black/70 uppercase ${labelClassName}`}
                  >
                    {name}
                  </span>
                </span>
              </span>
            ))}
          </div>
          <div className="mt-8 pr-4 pb-4">
            <div className="relative">
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-0 translate-x-3 translate-y-3 border-2 border-[#1A1A1C] bg-white"
              />
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-0 translate-x-1.5 translate-y-1.5 border-2 border-[#1A1A1C] bg-white"
              />
              <section
                aria-roledescription="carousel"
                aria-label="Product"
                className="relative flex min-h-[420px] flex-col border-2 border-[#1A1A1C] bg-white px-8 pt-10 pb-6"
              >
                <div className="flex min-h-0 flex-1 items-start overflow-hidden">
                  <p
                    aria-live="polite"
                    className="auth-display text-[clamp(26px,2.2vw,34px)] leading-snug text-[#1A1A1C]"
                  >
                    “{story.quote}”
                  </p>
                </div>
                <div className="mt-8">
                  <p className="font-mono text-[12px] tracking-[0.16em] text-[#1A1A1C] uppercase">
                    {story.name}
                  </p>
                  <p className="mt-1 text-[14px] text-[#8A847C]">{story.role}</p>
                </div>
                <div className="mt-5 grid grid-cols-2 gap-4">
                  {story.stats.map((stat) => (
                    <div
                      key={stat.label}
                      className="border border-dashed border-[#C9C3B8] px-4 py-4"
                    >
                      <p className="auth-display text-[32px] leading-none text-[#1A1A1C]">
                        {stat.value}
                      </p>
                      <p className="mt-2 text-[13px] leading-snug text-[#8A847C]">
                        {stat.label}
                      </p>
                    </div>
                  ))}
                </div>
                <div className="mt-6 flex items-center gap-1.5">
                  {STORIES.map((item, dot) => (
                    <button
                      key={item.label}
                      type="button"
                      aria-label={`${item.label} story`}
                      aria-current={dot === index}
                      onClick={() => setIndex(dot)}
                      className="size-3.5"
                      style={{ background: dot === index ? ACCENT : "#E6E1D8" }}
                    />
                  ))}
                </div>
              </section>
            </div>
          </div>
        </div>
      </div>
    </aside>
  );
}

function OrDivider() {
  return (
    <div className="flex items-center gap-3">
      <div
        className="h-3 flex-1"
        style={{
          background:
            "repeating-linear-gradient(90deg, transparent 0px, transparent 2px, #C9C0B4 2px, #C9C0B4 3px)",
        }}
      />
      <span className="font-mono text-[11px] tracking-[0.16em] text-[#6F6A64] uppercase">
        or
      </span>
      <div
        className="h-3 flex-1"
        style={{
          background:
            "repeating-linear-gradient(90deg, transparent 0px, transparent 2px, #C9C0B4 2px, #C9C0B4 3px)",
        }}
      />
    </div>
  );
}

function TextField({
  type = "text",
  placeholder,
  autoComplete,
  value,
  onChange,
  required,
  minLength,
}: {
  type?: string;
  placeholder: string;
  autoComplete: string;
  value: string;
  onChange: (value: string) => void;
  required?: boolean;
  minLength?: number;
}) {
  return (
    <input
      type={type}
      className={inputClass}
      placeholder={placeholder}
      aria-label={placeholder}
      autoComplete={autoComplete}
      required={required}
      minLength={minLength}
      value={value}
      onChange={(event) => onChange(event.target.value)}
    />
  );
}

function PasswordField({
  placeholder,
  autoComplete,
  value,
  onChange,
  minLength,
}: {
  placeholder: string;
  autoComplete: string;
  value: string;
  onChange: (value: string) => void;
  minLength?: number;
}) {
  const [show, setShow] = useState(false);

  return (
    <div className="relative">
      <input
        type={show ? "text" : "password"}
        className={`auth-screen__password ${inputClass} pr-10`}
        placeholder={placeholder}
        aria-label={placeholder}
        autoComplete={autoComplete}
        required
        minLength={minLength}
        value={value}
        onChange={(event) => onChange(event.target.value)}
      />
      <button
        type="button"
        className="absolute top-0 right-0 flex h-full items-center px-3 text-[#8A847C]"
        onClick={() => setShow((open) => !open)}
      >
        <svg
          viewBox="0 0 24 24"
          width="20"
          height="20"
          fill="currentColor"
          aria-hidden="true"
        >
          <path d="M22 22h-2v-2h2v2Zm-6-2H8v-2h8v2Zm4 0h-2v-2h2v2ZM8 18H4v-2h4v2Zm10 0h-2v-2h2v2ZM4 16H2v-2h2v2Zm6-6h2v2h2v2h2v2h-6v-2H8V8h2v2Zm12 6h-2v-2h2v2ZM2 14H0v-4h2v4Zm22 0h-2v-4h2v4Zm-8-2h-2v-2h2v2ZM4 10H2V8h2v2Zm10 0h-2V8h2v2Zm8 0h-2V8h2v2ZM6 6h2v2H4V4h2v2Zm14 2h-4V6h4v2Zm-4-2h-6V4h6v2ZM4 4H2V2h2v2Z" />
          {show ? <path d="M2 3h2v2H2V3Zm2 2h2v2H4V5Zm2 2h2v2H6V7Zm2 2h2v2H8V9Zm2 2h2v2h-2v-2Zm2 2h2v2h-2v-2Zm2 2h2v2h-2v-2Zm2 2h2v2h-2v-2Zm2 2h2v2h-2v-2Z" /> : null}
        </svg>
        <span className="sr-only">{show ? "Hide password" : "Show password"}</span>
      </button>
    </div>
  );
}

function PrimaryButton({
  children,
  disabled,
  type = "submit",
  onClick,
}: {
  children: string;
  disabled?: boolean;
  type?: "submit" | "button";
  onClick?: () => void;
}) {
  return (
    <button
      type={type}
      disabled={disabled}
      onClick={onClick}
      className="h-10 w-full cursor-pointer rounded-none border border-[#0B0B0C] bg-[#48A8D0] px-4 py-2 font-mono text-[13px] tracking-[0.12em] text-[#0B0B0C] uppercase shadow-[4px_4px_0_0_#0B0B0C] transition-all duration-150 hover:bg-[#3A96BC] active:translate-x-[2px] active:translate-y-[2px] active:shadow-[2px_2px_0_0_#0B0B0C] disabled:cursor-not-allowed disabled:opacity-50"
    >
      {children}
    </button>
  );
}

function GoogleButton({ onClick }: { onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="inline-flex h-10 w-full cursor-pointer items-center justify-center gap-2 rounded-none border border-[#9A9A9A] bg-white px-4 py-2 font-mono text-[13px] tracking-[0.12em] text-[#1A1A1C] uppercase shadow-[2px_2px_0_0_rgba(26,26,28,0.22)] transition-all duration-150 hover:bg-[#EFEAE2] active:translate-x-px active:translate-y-px active:shadow-none"
    >
      <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
        <path
          fill="#4285F4"
          d="M23.5 12.3c0-.8-.1-1.6-.2-2.3H12v4.4h6.5c-.3 1.5-1.1 2.8-2.4 3.6v3h3.9c2.3-2.1 3.5-5.2 3.5-8.7z"
        />
        <path
          fill="#34A853"
          d="M12 24c3.2 0 5.9-1.1 7.9-2.9l-3.9-3c-1.1.7-2.4 1.2-4 1.2-3.1 0-5.7-2.1-6.6-4.9H1.4v3.1C3.4 21.3 7.4 24 12 24z"
        />
        <path
          fill="#FBBC05"
          d="M5.4 14.4c-.2-.7-.4-1.4-.4-2.4s.1-1.7.4-2.4V6.5H1.4C.5 8.3 0 10.1 0 12s.5 3.7 1.4 5.5l4-3.1z"
        />
        <path
          fill="#EA4335"
          d="M12 4.8c1.7 0 3.3.6 4.5 1.8l3.4-3.4C17.9 1.1 15.2 0 12 0 7.4 0 3.4 2.7 1.4 6.5l4 3.1C6.3 6.8 8.9 4.8 12 4.8z"
        />
      </svg>
      <span>Continue with Google</span>
    </button>
  );
}

function GuestButton({ href }: { href: string }) {
  return (
    <div className="flex flex-col gap-2">
      <Link
        href={href}
        className="inline-flex h-10 w-full items-center justify-center rounded-none border border-dashed border-[#9A9A9A] bg-transparent px-4 py-2 font-mono text-[13px] tracking-[0.12em] text-[#1A1A1C] uppercase transition-colors duration-150 hover:bg-[#EFEAE2] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#48A8D0]"
      >
        Continue as guest
      </Link>
      <p className="text-center font-mono text-[12px] leading-relaxed text-[#6F6A64]">
        Look around first. Agents unlock once you sign in.
      </p>
    </div>
  );
}

function Mark() {
  return (
    <div className="flex items-center justify-center">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img
        src="/images/conduence-wordmark.png"
        alt="Conduence"
        className="h-[16px] w-auto object-contain"
      />
    </div>
  );
}

function ProtectedByPrivy() {
  return (
    <a
      href="https://www.privy.io/user-guide"
      target="_blank"
      rel="noopener noreferrer"
      aria-label="Protected by Privy"
      className="inline-flex text-[#6F6A64] transition-colors duration-150 hover:text-[#1A1A1C] focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-[#48A8D0]"
    >
      <svg
        xmlns="http://www.w3.org/2000/svg"
        viewBox="0 0 460 40"
        aria-hidden="true"
        className="h-4 w-auto"
        fill="currentColor"
      >
        <path d="M0 15.4v15.38h4.64V19.96h3.58c2.47 0 3.63-.01 3.77-.02 1-.08 1.49-.15 2.18-.3a9.45 9.45 0 0 0 4.6-2.37c1.66-1.57 2.64-3.87 2.81-6.56.02-.3.02-1.19 0-1.49-.1-1.77-.56-3.35-1.36-4.72A8.84 8.84 0 0 0 15.14.57c-.93-.3-1.75-.43-3.09-.54C11.9.02 10.2 0 5.93 0H0ZM10.85 4c1.85.05 3.1.45 4.16 1.3.22.17.54.49.69.68a5.97 5.97 0 0 1 1.19 3.13c.04.35.04 1.36 0 1.71-.08.68-.23 1.3-.44 1.85a4.8 4.8 0 0 1-1.09 1.68A5.63 5.63 0 0 1 12 15.92c-.6.08-.4.08-4.01.09H4.64V3.98h2.9c1.6 0 3.08 0 3.31.02ZM187.65 5.71v5.72h-.27l-.09-.14a15.9 15.9 0 0 0-1.21-1.73c-.43-.5-1-.95-1.7-1.36-.54-.3-1.05-.5-1.73-.63a8.98 8.98 0 0 0-1.7-.17 8.84 8.84 0 0 0-7.8 4.03 12.95 12.95 0 0 0-2.03 6.39c-.07.98-.06 2.15.02 3.13.2 2.47.87 4.53 2.02 6.25a8.98 8.98 0 0 0 10.22 3.65 6.5 6.5 0 0 0 2.8-1.93c.41-.51.84-1.1 1.1-1.55l.1-.17h.37v3.58h4.38V0h-4.48Zm-5.24 5.54c1.3.14 2.3.6 3.17 1.48.9.9 1.5 2.09 1.85 3.64.36 1.6.39 3.72.06 5.43a8.13 8.13 0 0 1-1.54 3.62 5.1 5.1 0 0 1-3.93 1.96 6.13 6.13 0 0 1-2.32-.31 5.87 5.87 0 0 1-3.33-3.5c-.39-1-.62-2.05-.72-3.32-.03-.32-.04-1.35-.02-1.73.08-1.56.4-2.91.96-4.05a6.2 6.2 0 0 1 1.06-1.58 5.08 5.08 0 0 1 3.6-1.66c.25-.02.9 0 1.16.02ZM210.07 15.39l.01 15.38h4.38l.01-3.57h.37l.09.15c.24.44.84 1.26 1.21 1.7a6.79 6.79 0 0 0 2.57 1.75 9.3 9.3 0 0 0 6.86-.49 9.28 9.28 0 0 0 4.05-4.07A13.05 13.05 0 0 0 231 21.6c.21-1.73.18-3.7-.09-5.32a13.03 13.03 0 0 0-1.5-4.3 9.1 9.1 0 0 0-3.75-3.63 9.15 9.15 0 0 0-4.43-.96 7.46 7.46 0 0 0-2.8.5A7.07 7.07 0 0 0 216 9.7c-.4.52-.82 1.12-1.1 1.59l-.07.14h-.27V0h-4.5Zm11.13-4.14c1.07.1 1.94.44 2.7 1.04a6.1 6.1 0 0 1 1.64 1.98c.43.84.78 2 .94 3.11.15 1.16.16 2.4.02 3.54a9.34 9.34 0 0 1-1.39 4.03 5.33 5.33 0 0 1-2.69 2.15c-.9.3-2.04.38-3.06.2a5.14 5.14 0 0 1-3.45-2.37 6.03 6.03 0 0 1-.45-.8c-.5-1.03-.8-2.2-.92-3.58-.04-.49-.06-.89-.05-1.53.01-.76.05-1.23.13-1.85.38-2.53 1.47-4.38 3.15-5.31a5.46 5.46 0 0 1 2.3-.63 10 10 0 0 1 1.13.02ZM69.05 2.17l-.01 2.77V7.7h-3.36v3.6h3.36v6.8l.01 7.15c.06 1.4.4 2.44 1.1 3.37a5.8 5.8 0 0 0 2.97 2.07c.91.3 1.83.42 2.9.38a8.71 8.71 0 0 0 2.66-.48l-.8-3.7-.38.06a4.96 4.96 0 0 1-2.43-.06c-.33-.1-.56-.25-.8-.49-.4-.41-.6-.88-.7-1.67-.02-.2-.02-.62-.03-6.82v-6.6h4.73V7.7h-4.73V2.16h-4.49ZM133.34 2.17V7.7h-3.39v3.6h3.38v6.9l.01 7.17a5.66 5.66 0 0 0 2.36 4.49c.85.6 2.03 1.03 3.26 1.17.85.1 2.03.05 2.81-.1.3-.06.75-.18 1-.26l.2-.06v-.05l-.81-3.67-.37.06a4.99 4.99 0 0 1-1.8.09c-.85-.13-1.32-.4-1.7-.97a2.63 2.63 0 0 1-.39-1.04c-.06-.4-.06 0-.06-7.1V11.3h4.7V7.7h-4.7l-.01-2.77V2.16h-4.49ZM293.41 2.36a14.56 14.56 0 0 0-13.7 16.07 14.59 14.59 0 0 0 21.86 11.08 14.5 14.5 0 0 0 7.11-14.07 14.61 14.61 0 0 0-6.53-10.73 14.49 14.49 0 0 0-8.74-2.35ZM350.8 2.36a10.17 10.17 0 0 0-7.56 4.2c-.16.2-.45.63-.58.83l-.05.1h-.47l-.01-4.36h-7.36v36.4h7.82V27.27h.49l.05.07a11.3 11.3 0 0 0 7.49 4.15 10.52 10.52 0 0 0 9.38-4.1c1.66-2.1 2.73-4.9 3.07-8.06.1-.87.13-1.4.13-2.37 0-.8 0-1.1-.07-1.76a15.95 15.95 0 0 0-3.23-8.72 12.8 12.8 0 0 0-1.85-1.84 10.49 10.49 0 0 0-7.26-2.28Zm-.94 6.05c1.27.15 2.33.65 3.2 1.5.98.96 1.67 2.31 2.03 4 .34 1.57.38 3.68.12 5.39a9.78 9.78 0 0 1-1.04 3.25c-.14.25-.44.69-.6.89a5.35 5.35 0 0 1-4.31 2.07 5.25 5.25 0 0 1-4.41-1.9 7.35 7.35 0 0 1-1.26-2.32 14.09 14.09 0 0 1-.62-4.83c.05-1.98.38-3.53 1.02-4.85a5.63 5.63 0 0 1 2.5-2.65c.66-.34 1.3-.5 2.14-.58.18-.02 1.04 0 1.23.03ZM363.63 3.1l-.01 3.2v3.16h1.43c1.26.01 1.44.02 1.54.04.42.09.66.28.79.62.08.23.08.08.08 2.96a911.57 911.57 0 0 1 .03 10.18v7.54h7.82v-7.4l.01-7.83c.03-.94.11-1.63.27-2.28.46-1.9 1.54-2.93 3.35-3.23.52-.08.2-.08 5-.08h4.4V3.08h-3.1c-3.48 0-3.91.01-4.67.1-1.83.2-3.04.79-3.96 1.88-.5.6-.9 1.32-1.26 2.26l-.06.17h-.46V3.09h-5.6c-4.46 0-5.6 0-5.6.02ZM390.8 16.95V30.8h3.87l3.86-.01V3.09h-7.73ZM400.6 3.1l-.01.4v.38l4.66 13.4 4.69 13.47.02.05h10.3l.03-.05 4.67-13.45 4.67-13.4V3.1h-7.43l-6.7 19.26h-.5l-3.28-9.5-3.31-9.64-.05-.12h-3.88l-3.88.01ZM430.98 3.1c-.01 0-.02.19-.02.4v.39l5.08 14.59c2.8 8.02 5.08 14.6 5.08 14.61.01.02-.22.02-4.8.02h-4.82v6.42h4.95c5.09 0 5.23 0 5.87-.06 3.15-.28 5.29-1.63 6.63-4.15.28-.55.44-.95.87-2.16L459 6.78l1-2.89v-.8h-7.43l-6.69 19.26h-.5l-3.27-9.46-3.31-9.64-.06-.16h-3.88l-3.88.01ZM36.57 7.36c-1.36.1-2.6.6-3.62 1.45a5.65 5.65 0 0 0-1.67 2.42l-.05.13H31V7.7h-4.35v23.08h4.5v-7.3c0-8 0-7.34.08-7.82a4.89 4.89 0 0 1 2.06-3.18c.83-.58 1.74-.89 2.87-.98a11.87 11.87 0 0 1 2.8.25H39v-4.3l-.21-.02c-.61-.07-1.74-.1-2.22-.07ZM51.08 7.41c-2.33.12-4.3.84-5.95 2.16a9.89 9.89 0 0 0-2.03 2.2 12.5 12.5 0 0 0-2 5.78 18.04 18.04 0 0 0 0 3.65 12.13 12.13 0 0 0 2.26 6.05 9.74 9.74 0 0 0 5 3.52c2.11.64 4.7.64 6.8 0a9.78 9.78 0 0 0 4.88-3.37c1.38-1.78 2.19-4 2.4-6.58.13-1.46.06-3.06-.18-4.42a11.24 11.24 0 0 0-3.58-6.6 10 10 0 0 0-5.75-2.35c-.56-.06-1.31-.07-1.85-.04Zm1.42 3.78c.88.1 1.62.34 2.28.75a6.13 6.13 0 0 1 1.99 2.15 10.31 10.31 0 0 1 1.2 5c.02 1.23-.12 2.44-.42 3.51a7.14 7.14 0 0 1-1.81 3.32c-.61.6-1.2.98-1.95 1.24a6 6 0 0 1-2 .3 5.7 5.7 0 0 1-2.72-.6 5 5 0 0 1-1.28-.94A7.1 7.1 0 0 1 46 22.73c-.57-1.99-.6-4.46-.08-6.5a7.24 7.24 0 0 1 2.03-3.67 5.13 5.13 0 0 1 3.35-1.4 11 11 0 0 1 1.2.03ZM92.05 7.4c-.96.06-1.56.15-2.3.33a9.62 9.62 0 0 0-6.09 4.66 13.5 13.5 0 0 0-1.71 7c0 .83 0 1.04.06 1.6.16 1.77.58 3.32 1.29 4.7A9.72 9.72 0 0 0 90.28 31c1.84.37 4.08.32 5.85-.13a9.07 9.07 0 0 0 5.02-3.1A7.64 7.64 0 0 0 102.5 25l-2.11-.39-2.11-.38-.08.13a4.72 4.72 0 0 1-2.35 2.55 6.3 6.3 0 0 1-2.23.58c-.29.03-1.13.03-1.44 0a6.35 6.35 0 0 1-3.02-1.04 5.93 5.93 0 0 1-2.02-2.43 8.44 8.44 0 0 1-.72-3.18v-.26h16.38v-.81c0-1.83-.06-2.76-.25-3.87-.2-1.22-.53-2.24-1.05-3.28a8.9 8.9 0 0 0-2.66-3.26 10.1 10.1 0 0 0-5.34-1.94 18.3 18.3 0 0 0-1.46-.03Zm1.3 3.75c1.2.13 2.19.55 3.05 1.3a5.8 5.8 0 0 1 1.78 2.96c.13.51.21 1.17.21 1.66v.15H86.43v-.12c.08-.97.3-1.78.72-2.61.5-1 1.2-1.8 2.14-2.42a5.32 5.32 0 0 1 2.9-.95c.2-.01.97 0 1.17.03ZM116.79 7.41c-2 .1-3.73.65-5.22 1.65a10.7 10.7 0 0 0-4.25 6.06 16.1 16.1 0 0 0-.5 5.8c.2 2.17.84 4.13 1.88 5.76.58.9 1.32 1.73 2.15 2.4a9.37 9.37 0 0 0 3.6 1.8 12.06 12.06 0 0 0 3.92.34 10.2 10.2 0 0 0 3.84-.95 8.31 8.31 0 0 0 4.76-6.75l.01-.04h-4.37l-.05.16a4.87 4.87 0 0 1-4.24 3.75c-.59.07-1.32.06-1.93-.05a5.47 5.47 0 0 1-3.5-2.27c-.56-.75-1-1.73-1.26-2.79a13.8 13.8 0 0 1-.16-5.24 7.77 7.77 0 0 1 2.1-4.3 5.48 5.48 0 0 1 2.15-1.3 6.4 6.4 0 0 1 3.89.1c.59.21 1.03.5 1.5.96a5.32 5.32 0 0 1 1.46 2.5l.04.15h4.37v-.06a8.22 8.22 0 0 0-5.31-6.94 10.98 10.98 0 0 0-4.88-.74ZM156.2 7.41a9.87 9.87 0 0 0-6 2.29 11.02 11.02 0 0 0-3.41 5.43c-.52 1.78-.68 3.9-.48 5.97.17 1.8.63 3.38 1.37 4.8a9.68 9.68 0 0 0 5.91 4.86c1.65.48 3.63.61 5.53.36 3.72-.49 6.55-2.62 7.56-5.69.12-.39.13-.42.1-.43-.02 0-4.13-.75-4.19-.75-.03 0-.04 0-.1.16-.18.42-.45.9-.72 1.22-.16.2-.49.53-.7.7-.67.54-1.5.9-2.43 1.08-.48.08-.83.11-1.41.11-.64 0-1.07-.04-1.6-.15a5.76 5.76 0 0 1-3.93-2.83 8 8 0 0 1-.99-3.79v-.16h16.38v-1.11l-.02-1.43c-.1-2.25-.53-4-1.35-5.59a9.24 9.24 0 0 0-6.18-4.75c-1.04-.26-2.2-.36-3.33-.3Zm1.45 3.74a5.35 5.35 0 0 1 3.66 1.94 6.1 6.1 0 0 1 1.38 4.01v.12h-11.97v-.06c0-.02 0-.14.02-.25a6.6 6.6 0 0 1 2.15-4.32 5.73 5.73 0 0 1 3.5-1.46c.25-.02 1 0 1.26.02ZM233.58 7.82l8.37 23.22a49.22 49.22 0 0 1-.67 1.9 5.36 5.36 0 0 1-1.14 1.8c-.41.4-.82.58-1.48.69-.27.04-1.03.03-1.35 0a8.05 8.05 0 0 1-1.1-.23l-1.08 3.67c0 .02.32.14.66.22.83.21 1.57.29 2.56.28.56-.01.8-.03 1.24-.1 2.71-.4 4.66-2.09 5.86-5.08l9.64-26.44c0-.02-4.82-.06-4.83-.05l-2.93 8.96-2.91 8.94h-.24l-.22-.65-2.91-8.95-2.7-8.3H233.53ZM293.05 35.8c-1.18.04-1.93.09-2.8.16-2.52.24-4.53.69-5.43 1.23-.7.41-.76.86-.2 1.28.88.66 3.29 1.19 6.36 1.4a48.55 48.55 0 0 0 5.75.05c3.47-.19 6.24-.78 7.11-1.5.22-.19.3-.34.3-.53 0-.1 0-.12-.04-.22-.35-.69-2.32-1.3-5.25-1.63a41.09 41.09 0 0 0-5.8-.24Zm0 0" />
      </svg>
    </a>
  );
}

function AuthFrame({ children, mobile }: { children: ReactNode; mobile: boolean }) {
  return (
    <div className="auth-screen" role="dialog" aria-modal="true" aria-labelledby="auth-title">
      <div className={`auth-screen__grid min-h-svh w-full bg-white ${mobile ? "auth-screen__grid--mobile" : ""}`}>
        <div className={`relative flex min-h-svh flex-col overflow-y-auto border-[#0B0B0C] bg-white px-6 py-8 sm:px-10 ${mobile ? "" : "lg:h-full lg:min-h-0 lg:border-r"}`}>
          <Mark />
          <div className="mx-auto my-auto flex w-full max-w-sm flex-col gap-6 py-8 pb-16">
            {children}
          </div>
          <nav aria-label="Legal" className="flex justify-center gap-5 font-mono text-xs text-[#6F6A64]">
            <Link href="/privacy-policy" className="underline underline-offset-4">Privacy Policy</Link>
            <Link href="/terms-of-service" className="underline underline-offset-4">Terms of Service</Link>
          </nav>
        </div>
        {!mobile && <AuthShowcase />}
      </div>
    </div>
  );
}

export function AuthScreen({
  view,
  nextPath,
  reason = "",
}: {
  view: "signin" | "signup";
  nextPath?: string;
  reason?: string;
}) {
  const router = useRouter();
  const back = safeNextPath(nextPath);
  const guest = guestPath(nextPath);
  const {
    ready,
    enabled,
    session,
    checkEmailAddress,
    signIn,
    signUp,
    signInWithGoogle,
  } = useAuth();

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [firstName, setFirstName] = useState("");
  const [lastName, setLastName] = useState("");
  const [signupEmail, setSignupEmail] = useState("");
  const [signupPassword, setSignupPassword] = useState("");
  const [signupConfirm, setSignupConfirm] = useState("");
  const [signupError, setSignupError] = useState("");
  const [busy, setBusy] = useState(false);
  const [emailGate, setEmailGate] = useState(false);

  useEffect(() => {
    if (!ready || !session) return;
    router.replace(back);
  }, [ready, session, back, router]);

  useEffect(() => {
    setEmailGate(false);
  }, [view]);

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      // Same landing as "Continue as guest": Escape must not return to a page
      // that sends a guest straight back here (Settings).
      if (event.key === "Escape") router.push(guest);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [guest, router]);

  if (!ready || session) return null;
  if (!enabled) {
    return (
      <div className="auth-screen flex min-h-svh flex-col items-center justify-center gap-4 px-6">
        <p className="font-mono text-[13px] text-[#6F6A64]">Sign-in is not available.</p>
        <Link href={back} className="auth-screen__link">
          Back
        </Link>
      </div>
    );
  }

  async function onSignIn(event: FormEvent) {
    event.preventDefault();
    setError("");
    setBusy(true);
    const err = await signIn(email.trim(), password);
    setBusy(false);
    if (err === "check-email") setEmailGate(true);
    else if (err) setError(err);
  }

  async function onSignUp(event: FormEvent) {
    event.preventDefault();
    setSignupError("");
    if (!firstName.trim() || !lastName.trim()) {
      setSignupError("Enter your first and last name.");
      return;
    }
    if (!signupEmail.trim() || !signupPassword) {
      setSignupError("Enter your email and a password.");
      return;
    }
    if (signupPassword.length < 6) {
      setSignupError("Password must be at least 6 characters.");
      return;
    }
    if (signupPassword !== signupConfirm) {
      setSignupError("Passwords do not match.");
      return;
    }
    setBusy(true);
    const result = await signUp({
      firstName: firstName.trim(),
      lastName: lastName.trim(),
      email: signupEmail.trim(),
      password: signupPassword,
    });
    setBusy(false);
    if (result === "check-email") setEmailGate(true);
    else if (result !== "session") setSignupError(result);
  }

  async function onGoogle(report: (message: string) => void) {
    report("");
    const err = await signInWithGoogle();
    if (err) report(err);
  }

  const shown = emailGate ? "check-email" : view;

  return (
    <AuthFrame mobile={/^\/mobile(?:[/?#]|$)/.test(back)}>
      {shown === "signin" && (
        <div className="flex flex-col gap-6" data-auth-view="signin">
          <div className="grid gap-3">
            <h1 id="auth-title" className="auth-display text-[44px] leading-none font-normal">
              Log in
            </h1>
            <p className="mb-1 font-mono text-[13px] leading-relaxed text-[#6F6A64]">
              {reason ||
                "Enter your email and password below to log in to your account"}
            </p>
          </div>
          <form className="flex w-full flex-col gap-4" onSubmit={onSignIn}>
            <TextField
              type="email"
              placeholder="Email"
              autoComplete="email"
              required
              value={email}
              onChange={setEmail}
            />
            <PasswordField
              placeholder="Password"
              autoComplete="current-password"
              value={password}
              onChange={setPassword}
            />
            {error ? (
              <p className="text-left font-mono text-[12px] text-[#EF4444]">{error}</p>
            ) : null}
            <PrimaryButton disabled={busy}>{busy ? "Signing in" : "Log in"}</PrimaryButton>
          </form>
          <OrDivider />
          <GoogleButton onClick={() => void onGoogle(setError)} />
          <GuestButton href={guest} />
          <div className="flex flex-col items-center gap-3">
            <p className="text-center font-mono text-[13px] tracking-wide text-[#6F6A64] uppercase">
              Don&apos;t have an account?{" "}
              <Link href={authHref("signup", back, reason)} className="auth-screen__link">
                Sign up
              </Link>
            </p>
            <ProtectedByPrivy />
          </div>
        </div>
      )}

      {shown === "signup" && (
        <div className="flex flex-col gap-6" data-auth-view="signup">
          <div className="grid gap-3">
            <h1 id="auth-title" className="auth-display text-[44px] leading-none font-normal">
              Sign up
            </h1>
            <p className="mb-1 font-mono text-[13px] leading-relaxed text-[#6F6A64]">
              {reason ||
                "Create an account to keep your memory graph and agents private."}
            </p>
          </div>
          <form className="flex w-full flex-col gap-4" onSubmit={onSignUp}>
            <div className="grid grid-cols-2 gap-3">
              <TextField
                placeholder="First name"
                autoComplete="given-name"
                required
                value={firstName}
                onChange={setFirstName}
              />
              <TextField
                placeholder="Last name"
                autoComplete="family-name"
                required
                value={lastName}
                onChange={setLastName}
              />
            </div>
            <TextField
              type="email"
              placeholder="Email"
              autoComplete="email"
              required
              value={signupEmail}
              onChange={setSignupEmail}
            />
            <PasswordField
              placeholder="Password"
              autoComplete="new-password"
              minLength={6}
              value={signupPassword}
              onChange={setSignupPassword}
            />
            <PasswordField
              placeholder="Confirm password"
              autoComplete="new-password"
              minLength={6}
              value={signupConfirm}
              onChange={setSignupConfirm}
            />
            {signupError ? (
              <p className="text-left font-mono text-[12px] text-[#EF4444]">{signupError}</p>
            ) : null}
            <PrimaryButton disabled={busy}>
              {busy ? "Creating account" : "Create account"}
            </PrimaryButton>
          </form>
          <OrDivider />
          <GoogleButton onClick={() => void onGoogle(setSignupError)} />
          <GuestButton href={guest} />
          <p className="text-center font-mono text-[13px] tracking-wide text-[#6F6A64] uppercase">
            Already have an account?{" "}
            <Link href={authHref("signin", back, reason)} className="auth-screen__link">
              Log in
            </Link>
          </p>
        </div>
      )}

      {shown === "check-email" && (
        <div className="flex flex-col gap-6" data-auth-view="check-email">
          <div className="grid gap-3">
            <h1 id="auth-title" className="auth-display text-[40px] leading-none font-normal">
              Check your email
            </h1>
            <p className="font-mono text-[13px] leading-relaxed text-[#6F6A64]">
              We sent a confirmation link to{" "}
              <strong className="font-medium text-[#1A1A1C]">{checkEmailAddress}</strong>.
              Open the link to verify your account, then log in.
            </p>
          </div>
          <PrimaryButton
            type="button"
            onClick={() => {
              setEmailGate(false);
              if (view !== "signin") router.push(authHref("signin", back, reason));
            }}
          >
            Back to log in
          </PrimaryButton>
        </div>
      )}
    </AuthFrame>
  );
}
