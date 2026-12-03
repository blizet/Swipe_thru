/**
 * Step script for the new-user product tour. Each step names a route (the
 * tour navigates there automatically) and a `[data-tour="..."]` selector to
 * spotlight; the matching attribute lives on the target element itself, e.g.
 * `components/desktop/DesktopSideNav.tsx`'s Desk link carries
 * `data-tour="nav-desk"`. `selector: null` centers the card with no
 * spotlight (welcome-style steps).
 *
 * Sidebar steps run top to bottom in the order the sidebar lists them, and
 * each one opens its own page so the user sees what the link leads to.
 */

import {
  Bot,
  CircleCheck,
  CreditCard,
  Library,
  MessagesSquare,
  Network,
  Sparkles,
  SquarePen,
  Zap,
  type LucideIcon,
} from "lucide-react";

export type TourPlacement = "top" | "bottom" | "left" | "right" | "center";

/** One scannable line: a bold label followed by its explanation. */
export type TourPoint = { label: string; text: string };

export type TourStep = {
  id: string;
  route: string;
  selector: string | null;
  /** Preferred side; the overlay flips to another side when this one doesn't fit. */
  placement: TourPlacement;
  icon: LucideIcon;
  title: string;
  body: string;
  points?: TourPoint[];
  /** A short practical hint, shown in a callout under the body. */
  tip?: string;
  /** Overrides the primary button label ("Next" / "Finish"). */
  cta?: string;
};

export const TOUR_STEPS: TourStep[] = [
  {
    id: "welcome",
    route: "/desk",
    selector: null,
    placement: "center",
    icon: Sparkles,
    title: "Welcome to Conduence",
    body: "Here's a one-minute look at where everything lives, from the Desk where you shape a market view to the agents that can act on it.",
    points: [
      { label: "Desk", text: "chat to capture and stress-test your ideas." },
      { label: "Agents", text: "automated traders that follow your thesis." },
    ],
    tip: "Use the ← and → keys to move between steps. Press Esc to close the tour at any point.",
    cta: "Start the tour",
  },
  {
    id: "nav-desk",
    route: "/desk",
    selector: '[data-tour="nav-desk"]',
    placement: "right",
    icon: SquarePen,
    title: "The Desk is your home base",
    body: "Every idea starts here. Chat to write down a belief about a market, or to pressure-test a thesis. Your recent chats are listed right below this link.",
  },
  {
    id: "composer-mode",
    route: "/desk",
    selector: '[data-tour="composer-mode-toggle"]',
    placement: "top",
    icon: MessagesSquare,
    title: "Choose how you want to chat",
    body: "Pick a mode with this toggle before you send a message. You can switch at any time.",
    points: [
      { label: "Shape", text: "saves your belief straight into memory." },
      {
        label: "Brainstorm",
        text: "stress-tests an idea live, pulling web and social evidence and citing every source it used.",
      },
    ],
  },
  {
    id: "memory-panel",
    route: "/desk",
    selector: '[data-tour="chat-right-panel"]',
    placement: "left",
    icon: Network,
    title: "Memory and evidence",
    body: "This side panel changes with the mode you're in.",
    points: [
      {
        label: "In Shape",
        text: "browse everything you've saved, as entities and the relationships between them.",
      },
      { label: "In Brainstorm", text: "see the live sources behind each answer." },
    ],
  },
  {
    id: "nav-triggers",
    route: "/triggers",
    selector: '[data-tour="nav-triggers"]',
    placement: "right",
    icon: Zap,
    title: "Triggers wake your agents",
    body: "A trigger is a saved watcher for news or a market condition. When it fires, the agents that use it wake up and get to work.",
    tip: "Open any trigger to see its condition and which agents use it.",
  },
  {
    id: "nav-agents",
    route: "/agents",
    selector: '[data-tour="nav-agents"]',
    placement: "right",
    icon: Bot,
    title: "Agents work while you're away",
    body: "Agents are automated traders with their own memory, tools, and triggers. They follow your thesis and keep working while you sleep.",
    tip: "Agents are in early access. If this page shows a Request Access card, send a request and we'll email you once you're approved.",
  },
  {
    id: "nav-library",
    route: "/library",
    selector: '[data-tour="nav-library"]',
    placement: "right",
    icon: Library,
    title: "The tool library",
    body: "Every MCP tool your agents can call, all in one place. Browse what each tool does, separately from any one agent.",
  },
  {
    id: "settings-billing",
    route: "/settings/billing",
    selector: '[data-tour="settings-billing"]',
    placement: "right",
    icon: CreditCard,
    title: "Credits and billing",
    body: "Conduence runs on prepaid credits called CP, and $5 buys 1,000 CP. Check your balance and top up here (minimum $5). Usage, just below, shows where your CP went.",
  },
  {
    id: "nav-account",
    route: "/desk",
    selector: '[data-tour="nav-account"]',
    placement: "right",
    icon: CircleCheck,
    title: "You're all set",
    body: "Billing, Usage, and Settings live in your account menu down here. So does “Take the tour”, if you ever want a refresher.",
    tip: "Next step: type a belief about a market into the Desk and press send.",
    cta: "Start on the Desk",
  },
];
