/**
 * Hand a market from a chat card to the desk.
 *
 * "Brainstorm this" opens Brainstorm with a market prompt in the composer,
 * unsent. "Take to chat" drops a shorter market draft into the current mode.
 * Several markets can be taken in; each is appended.
 */
import type { MarketCard } from "@/components/chat/ChatMessage";

function marketTitle(market: MarketCard): string {
  return String(market.question || market.title || "").trim() || "this market";
}

function linkSuffix(url: string | null | undefined): string {
  return url ? ` (${url})` : "";
}

export function marketBrainstormPrompt(
  market: MarketCard,
  url?: string | null,
): string {
  return `Let's brainstorm the market "${marketTitle(market)}"${linkSuffix(url)}. What is it pricing in, what could move it, and which related markets should I watch?`;
}

export function marketChatDraft(market: MarketCard, url?: string | null): string {
  return `About the market "${marketTitle(market)}"${linkSuffix(url)}: `;
}


/** Composer text with a market appended, so taking in several keeps them all. */
export function appendToComposer(current: string, addition: string): string {
  const head = current.trimEnd();
  return head ? `${head}\n${addition}` : addition;
}

function deskHref(params: Record<string, string>): string {
  return `/desk?${new URLSearchParams(params).toString()}`;
}


/** Open the desk with this market in the composer, unsent. */
export function takeMarketToDesk(
  push: (href: string) => void,
  market: MarketCard,
  url: string | null | undefined,
): void {
  push(deskHref({ draft: marketChatDraft(market, url) }));
}
