import { cn } from "@/lib/utils";

/** Paper-plane mark for a trigger that sends to Telegram. */
export function TelegramMark({ className }: { className?: string }) {
  return (
    <span title="Telegram enabled" className="inline-flex shrink-0">
      <svg
        viewBox="0 0 24 24"
        aria-hidden="true"
        className={cn("size-3.5 text-[#0B0B0C]", className)}
        fill="currentColor"
      >
        <path d="M12 0C5.4 0 0 5.4 0 12s5.4 12 12 12 12-5.4 12-12S18.6 0 12 0zm5.6 8.2c-.2 1.9-1 6.5-1.4 8.6-.2.9-.5 1.2-.8 1.2-.7.1-1.2-.5-1.9-.9-1-.7-1.6-1.1-2.7-1.8-1.2-.8-.4-1.2.3-1.9.2-.2 3.2-3 3.3-3.2 0 0 0-.2-.1-.2s-.2 0-.2 0c-.1 0-1.8 1.1-5.1 3.3-.5.3-.9.5-1.3.5-.4 0-1.3-.2-1.9-.4-.7-.2-1.3-.4-1.3-.8 0-.2.3-.4.9-.7 3.5-1.5 5.8-2.5 7-3 3.3-1.4 4-1.6 4.5-1.6z" />
      </svg>
    </span>
  );
}
