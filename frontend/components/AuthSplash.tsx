"use client";

import { Loading } from "@/components/ui/loading";

export function AuthSplash({ error }: { error?: string | null }) {
  if (!error) {
    return (
      <div className="auth-screen flex min-h-svh items-center justify-center">
        <Loading size="xl" text="Checking your session…" />
      </div>
    );
  }

  return (
    <div className="auth-screen flex min-h-svh items-center justify-center px-6">
      <div className="flex w-full max-w-sm flex-col items-center gap-4 text-center">
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src="/images/conduence-wordmark.png" alt="Conduence" className="h-[16px] w-auto object-contain" />
        <h2 className="auth-display text-[40px] leading-none">Can&apos;t sign in</h2>
        <p className="font-mono text-[13px] text-[#6F6A64]">{error}</p>
        <button
          type="button"
          onClick={() => window.location.reload()}
          className="h-10 w-full cursor-pointer rounded-none border border-[#0B0B0C] bg-[#48A8D0] px-4 py-2 font-mono text-[13px] tracking-[0.12em] text-[#0B0B0C] uppercase shadow-[4px_4px_0_0_#0B0B0C] hover:bg-[#3A96BC]"
        >
          Retry
        </button>
      </div>
    </div>
  );
}
