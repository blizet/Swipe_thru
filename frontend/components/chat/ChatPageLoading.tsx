"use client";

export function ChatPageLoading({ embedded = false }: { embedded?: boolean }) {
  return (
    <div
      className={`flex h-full min-h-0 w-full flex-1 items-center justify-center bg-white text-[14px] font-medium text-[var(--text-secondary)]${
        embedded ? "" : " rounded-l-[2rem] border border-r-0 border-black/15"
      }`}
      role="status"
      aria-live="polite"
    >
      <span className="log__spinner mr-3" aria-hidden="true" />
      Loading chat…
    </div>
  );
}
