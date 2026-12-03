"use client";

import type { ReactNode } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { Activity, CreditCard, LockKeyhole, UserRound } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";

type SettingsWorkspaceProps = {
  title: string;
  description?: string;
  children: ReactNode;
};

const NAV = [
  {
    href: "/settings",
    label: "Account",
    description: "Profile & connections",
    icon: UserRound,
    id: "account" as const,
  },
  {
    href: "/settings/billing",
    label: "Billing",
    description: "Credits & payments",
    icon: CreditCard,
    id: "billing" as const,
    tourId: "settings-billing",
  },
  {
    href: "/settings/usage",
    label: "Usage",
    description: "Activity & spend",
    icon: Activity,
    id: "usage" as const,
  },
];

export function SettingsWorkspace({
  title,
  description,
  children,
}: SettingsWorkspaceProps) {
  const pathname = usePathname() || "/settings";
  const onSettingsRoot = pathname === "/settings" || pathname === "/settings/";

  return (
    <div className="settings-frame box-border flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--bg)] pl-3">
      <section className="settings-shell relative flex min-h-0 w-full flex-1 flex-col overflow-hidden rounded-l-[2rem] border border-r-0 border-black/15 bg-white">
        <header className="shrink-0 border-b border-black/[0.08] px-5 py-5 sm:px-8 sm:py-7 lg:px-10">
          <h1 className="text-[24px] leading-tight font-semibold tracking-[-0.035em] text-[var(--ink-heading)] sm:text-[28px]">
            {title}
          </h1>
          {description ? (
            <p className="mt-1.5 max-w-2xl text-[13px] leading-relaxed text-muted-foreground sm:text-sm">
              {description}
            </p>
          ) : null}
        </header>

        <div className="grid min-h-0 flex-1 grid-cols-1 grid-rows-[auto_minmax(0,1fr)] lg:grid-cols-[220px_minmax(0,1fr)] lg:grid-rows-1">
          <nav
            aria-label="Settings sections"
            className="flex shrink-0 gap-1 overflow-x-auto border-b border-black/[0.08] bg-[var(--bg)] px-4 py-3 lg:flex-col lg:gap-1.5 lg:overflow-visible lg:border-r lg:border-b-0 lg:px-3 lg:py-7"
          >
            <p className="hidden px-3 pb-2 text-[10px] font-semibold tracking-[0.16em] text-muted-foreground uppercase lg:block">
              General
            </p>
            {NAV.map((item) => {
              const Icon = item.icon;
              const active =
                item.id === "billing"
                  ? pathname.startsWith("/settings/billing")
                  : item.id === "usage"
                    ? pathname.startsWith("/settings/usage")
                    : item.id === "account" && onSettingsRoot;
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  data-tour={item.tourId}
                  aria-current={active ? "page" : undefined}
                  className={cn(
                    "group inline-flex shrink-0 items-center gap-2.5 rounded-xl border px-3 py-2.5 text-[13px] font-medium transition-colors focus-visible:ring-2 focus-visible:ring-black/25 lg:w-full lg:gap-3 lg:py-3",
                    active
                      ? "border-black/[0.09] bg-white text-[var(--ink-heading)] shadow-sm"
                      : "border-transparent text-muted-foreground hover:bg-white/80 hover:text-foreground",
                  )}
                >
                  <Icon
                    className={cn(
                      "size-[17px] shrink-0",
                      active ? "text-[var(--ink-heading)]" : "text-muted-foreground group-hover:text-foreground",
                    )}
                    aria-hidden="true"
                  />
                  <span className="min-w-0">
                    <span className="block leading-tight">{item.label}</span>
                    <span className="mt-1 hidden text-[11px] leading-tight font-normal text-muted-foreground lg:block">
                      {item.description}
                    </span>
                  </span>
                </Link>
              );
            })}
          </nav>

          <div className="min-h-0 min-w-0 overflow-y-auto bg-white">
            {children}
          </div>
        </div>
      </section>
    </div>
  );
}

export function SettingsHeading({
  id,
  title,
  description,
}: {
  id?: string;
  title: string;
  description?: string;
}) {
  return (
    <div id={id} className="scroll-mt-6">
      <h2 className="text-[18px] leading-snug font-semibold tracking-[-0.025em] text-[var(--ink-heading)]">
        {title}
      </h2>
      {description ? (
        <p className="mt-1 max-w-2xl text-[13px] leading-relaxed text-muted-foreground">
          {description}
        </p>
      ) : null}
    </div>
  );
}

export function SettingsAccessNotice({ area }: { area: "billing" | "usage" }) {
  const { enabled, openAuth } = useAuth();

  return (
    <div className="mx-auto w-full max-w-5xl px-5 py-7 sm:px-8 sm:py-9 lg:px-10 lg:py-10">
      <div className="flex flex-col items-start gap-5 rounded-2xl border border-black/[0.09] bg-white p-6 shadow-[0_1px_3px_rgba(0,0,0,0.03)] sm:flex-row sm:items-center sm:p-7">
        <div className="flex size-12 shrink-0 items-center justify-center rounded-xl bg-[var(--bg)] text-foreground">
          <LockKeyhole className="size-5" aria-hidden="true" />
        </div>
        <div className="min-w-0 flex-1">
          <h2 className="text-[17px] font-semibold tracking-tight text-foreground">
            {enabled ? `Sign in to view ${area}` : `${area === "billing" ? "Billing" : "Usage"} is unavailable`}
          </h2>
          <p className="mt-1 text-[13px] leading-relaxed text-muted-foreground">
            {enabled
              ? area === "billing"
                ? "Your credit balance, recharge options, and payment history are tied to your account."
                : "Your service breakdown and activity are tied to your account."
              : "Account sign-in is unavailable in this environment."}
          </p>
        </div>
        {enabled ? (
          <Button type="button" size="sm" onClick={() => openAuth("signin", `Sign in to view ${area}.`)}>
            Sign in
          </Button>
        ) : null}
      </div>
    </div>
  );
}

export function SettingsGroup({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "divide-y divide-black/[0.07] overflow-hidden rounded-2xl border border-black/[0.09] bg-white shadow-[0_1px_3px_rgba(0,0,0,0.03)]",
        className,
      )}
    >
      {children}
    </div>
  );
}

export function SettingsRow({
  label,
  hint,
  children,
  stacked = false,
}: {
  label: ReactNode;
  hint?: ReactNode;
  children?: ReactNode;
  stacked?: boolean;
}) {
  return (
    <div className={cn("flex flex-col gap-3 px-5 py-4 sm:px-6 sm:py-5", !stacked && "lg:flex-row lg:items-center lg:justify-between lg:gap-8")}>
      <div className={cn("min-w-0", !stacked && "lg:max-w-[46%]")}>
        <div className="text-[13px] font-medium text-foreground">{label}</div>
        {hint ? (
          <div className="mt-1 text-[12px] leading-relaxed text-muted-foreground">
            {hint}
          </div>
        ) : null}
      </div>
      {children ? (
        <div className={cn("min-w-0", !stacked && "lg:max-w-[54%] lg:text-right")}>{children}</div>
      ) : null}
    </div>
  );
}
