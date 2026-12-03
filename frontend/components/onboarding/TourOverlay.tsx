"use client";

import {
  useEffect,
  useId,
  useRef,
  useState,
  type CSSProperties,
} from "react";
import { ArrowLeft, ArrowRight, Lightbulb, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useTour } from "@/components/onboarding/TourProvider";
import { TOUR_STEPS, type TourPlacement } from "@/lib/onboarding/tourSteps";
import { cn } from "@/lib/utils";

const SPOTLIGHT_PADDING = 8;
/** Space between the spotlight ring and the card; the arrow sits inside it. */
const CARD_GAP = 18;
const CARD_MAX_WIDTH = 400;
const VIEWPORT_MARGIN = 16;
const ARROW_SIZE = 14;
/** Keeps the arrow clear of the card's rounded corners. */
const ARROW_INSET = 24;
/**
 * A step that changes route has to wait for its target to mount. The card
 * stays hidden this long before giving up and centering itself, so it never
 * flashes in the middle of the screen and then jumps to the target.
 */
const TARGET_WAIT_MS = 1200;
const DIM = "rgba(11, 11, 12, 0.6)";

type Rect = { top: number; left: number; width: number; height: number };
type Frame = { selector: string | null; rect: Rect | null; vw: number; vh: number };
type Side = Exclude<TourPlacement, "center">;
type Layout = { top: number; left: number; side: Side | null; arrow: number };

const OPPOSITE: Record<Side, Side> = {
  top: "bottom",
  bottom: "top",
  left: "right",
  right: "left",
};
const CROSS: Record<Side, Side[]> = {
  top: ["right", "left"],
  bottom: ["right", "left"],
  left: ["bottom", "top"],
  right: ["bottom", "top"],
};
/**
 * Which two borders outline the rotated-square arrow. `right` means the card
 * sits right of the target, so the arrow is on the card's left edge.
 */
const ARROW_BORDERS: Record<Side, string> = {
  right: "border-b border-l",
  left: "border-t border-r",
  top: "border-b border-r",
  bottom: "border-t border-l",
};

function measure(selector: string | null): Rect | null {
  if (!selector) return null;
  const el = document.querySelector(selector);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  if (r.width === 0 && r.height === 0) return null;
  return { top: r.top, left: r.left, width: r.width, height: r.height };
}

function sameFrame(a: Frame, b: Frame): boolean {
  if (a.selector !== b.selector || a.vw !== b.vw || a.vh !== b.vh) return false;
  if (!a.rect || !b.rect) return a.rect === b.rect;
  return (
    a.rect.top === b.rect.top &&
    a.rect.left === b.rect.left &&
    a.rect.width === b.rect.width &&
    a.rect.height === b.rect.height
  );
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(value, max));
}

function fitsSide(side: Side, rect: Rect, w: number, h: number, vw: number, vh: number): boolean {
  const reach = SPOTLIGHT_PADDING + CARD_GAP;
  switch (side) {
    case "top":
      return rect.top - reach - h >= VIEWPORT_MARGIN;
    case "bottom":
      return rect.top + rect.height + reach + h <= vh - VIEWPORT_MARGIN;
    case "left":
      return rect.left - reach - w >= VIEWPORT_MARGIN;
    case "right":
      return rect.left + rect.width + reach + w <= vw - VIEWPORT_MARGIN;
  }
}

/**
 * Places the card on the step's preferred side of the target. If that side
 * has no room it tries the opposite side, then the two others, so the card
 * never covers the thing it is describing.
 */
function computeLayout(
  placement: TourPlacement,
  rect: Rect | null,
  vw: number,
  vh: number,
  w: number,
  h: number,
): Layout {
  const maxTop = vh - h - VIEWPORT_MARGIN;
  const maxLeft = vw - w - VIEWPORT_MARGIN;

  if (!rect || placement === "center") {
    return {
      top: Math.max(VIEWPORT_MARGIN, (vh - h) / 2),
      left: Math.max(VIEWPORT_MARGIN, (vw - w) / 2),
      side: null,
      arrow: 0,
    };
  }

  const cx = rect.left + rect.width / 2;
  const cy = rect.top + rect.height / 2;
  const side = [placement, OPPOSITE[placement], ...CROSS[placement]].find((s) =>
    fitsSide(s, rect, w, h, vw, vh),
  );

  if (!side) {
    // The target fills most of the screen (a wide side panel): float over its middle.
    return {
      top: clamp(cy - h / 2, VIEWPORT_MARGIN, maxTop),
      left: clamp(cx - w / 2, VIEWPORT_MARGIN, maxLeft),
      side: null,
      arrow: 0,
    };
  }

  const reach = SPOTLIGHT_PADDING + CARD_GAP;
  if (side === "top" || side === "bottom") {
    const left = clamp(cx - w / 2, VIEWPORT_MARGIN, maxLeft);
    const top = side === "top" ? rect.top - reach - h : rect.top + rect.height + reach;
    return { top, left, side, arrow: clamp(cx - left, ARROW_INSET, w - ARROW_INSET) };
  }
  const top = clamp(cy - h / 2, VIEWPORT_MARGIN, maxTop);
  const left = side === "left" ? rect.left - reach - w : rect.left + rect.width + reach;
  return { top, left, side, arrow: clamp(cy - top, ARROW_INSET, h - ARROW_INSET) };
}

/** Centers the arrow on the card border facing the target, `offset` px along it. */
function arrowStyle(side: Side, offset: number): CSSProperties {
  const edge = -(ARROW_SIZE / 2) - 1;
  const along = offset - ARROW_SIZE / 2 - 1;
  switch (side) {
    case "right":
      return { left: edge, top: along };
    case "left":
      return { right: edge, top: along };
    case "top":
      return { bottom: edge, left: along };
    case "bottom":
      return { top: edge, left: along };
  }
}

/** Keeps Tab inside the card while the tour is open (it is a modal dialog). */
function trapFocus(e: KeyboardEvent, container: HTMLElement | null) {
  if (!container) return;
  const items = Array.from(
    container.querySelectorAll<HTMLElement>(
      "button:not([disabled]):not([tabindex='-1']), [href], [tabindex]:not([tabindex='-1'])",
    ),
  );
  if (!items.length) return;
  const first = items[0];
  const last = items[items.length - 1];
  const current = document.activeElement;
  if (!container.contains(current)) {
    e.preventDefault();
    first.focus();
  } else if (e.shiftKey && current === first) {
    e.preventDefault();
    last.focus();
  } else if (!e.shiftKey && current === last) {
    e.preventDefault();
    first.focus();
  }
}

function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName);
}

export function TourOverlay() {
  const { active, step, stepIndex, totalSteps, next, back, goTo, skip } = useTour();
  const [frame, setFrame] = useState<Frame>(() => ({
    selector: null,
    rect: null,
    vw: window.innerWidth,
    vh: window.innerHeight,
  }));
  const [cardHeight, setCardHeight] = useState(240);
  const [timedOutFor, setTimedOutFor] = useState<string | null>(null);
  const cardRef = useRef<HTMLDivElement | null>(null);
  const primaryRef = useRef<HTMLButtonElement | null>(null);
  const scrolledForRef = useRef<string | null>(null);
  const titleId = useId();
  const bodyId = useId();

  const selector = step?.selector ?? null;
  const stepId = step?.id ?? null;
  const isFirst = stepIndex === 0;
  const isLast = stepIndex === totalSteps - 1;

  // Track the target and the viewport every frame while the tour is open —
  // cheap (one querySelector + getBoundingClientRect) and robust to sidebar
  // collapse animations, route transitions, and window resizes alike. Only an
  // actual change re-renders.
  useEffect(() => {
    if (!active) return;
    let raf = 0;
    const tick = () => {
      const nextFrame: Frame = {
        selector,
        rect: measure(selector),
        vw: window.innerWidth,
        vh: window.innerHeight,
      };
      setFrame((prev) => (sameFrame(prev, nextFrame) ? prev : nextFrame));
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [active, selector]);

  // Stop waiting for a target that never shows up (e.g. a closed panel).
  useEffect(() => {
    if (!active || !stepId) return;
    const timer = window.setTimeout(() => setTimedOutFor(stepId), TARGET_WAIT_MS);
    return () => window.clearTimeout(timer);
  }, [active, stepId]);

  // The card's height changes with each step's copy and with the viewport width.
  useEffect(() => {
    const el = cardRef.current;
    if (!active || !el) return;
    const observer = new ResizeObserver(() => {
      setCardHeight(el.getBoundingClientRect().height);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [active]);

  // Each step hands focus to its primary button, so Enter always advances.
  useEffect(() => {
    if (!active || !stepId) return;
    primaryRef.current?.focus({ preventScroll: true });
  }, [active, stepId]);

  // The tracked frame lags a step change by one animation frame; measure
  // directly in that gap so same-page steps don't blink.
  const rect = frame.selector === selector ? frame.rect : active ? measure(selector) : null;

  // Scroll the target into view once per step, so a spotlighted element that
  // starts off-screen (e.g. behind a collapsed panel) is visible.
  useEffect(() => {
    if (!active || !selector || !rect) return;
    if (scrolledForRef.current === selector) return;
    const el = document.querySelector(selector);
    if (!el) return;
    scrolledForRef.current = selector;
    el.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [active, selector, rect]);

  // ← / → move between steps, Esc closes, Tab stays inside the card. Handled
  // in the capture phase so the app behind the tour doesn't react to them too.
  useEffect(() => {
    if (!active) return;
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        skip();
        return;
      }
      if (e.key === "Tab") {
        trapFocus(e, cardRef.current);
        return;
      }
      if (isTypingTarget(e.target)) return;
      if (e.key === "ArrowRight" && !isLast) {
        e.preventDefault();
        e.stopPropagation();
        next();
      } else if (e.key === "ArrowLeft" && !isFirst) {
        e.preventDefault();
        e.stopPropagation();
        back();
      }
    }
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [active, isFirst, isLast, next, back, skip]);

  if (!active || !step) return null;

  const waiting = Boolean(selector) && !rect && timedOutFor !== step.id;
  const cardWidth = Math.min(CARD_MAX_WIDTH, frame.vw - VIEWPORT_MARGIN * 2);
  const layout = computeLayout(
    rect ? step.placement : "center",
    rect,
    frame.vw,
    frame.vh,
    cardWidth,
    cardHeight,
  );
  const Icon = step.icon;

  return (
    <div
      className="fixed inset-0 z-[300]"
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={bodyId}
    >
      {/* Click shield. With a target on screen the spotlight's shadow does the
          dimming, so the highlighted element itself stays at full brightness. */}
      <div
        className="absolute inset-0"
        style={rect ? undefined : { backgroundColor: DIM }}
      />

      {rect ? (
        <div
          aria-hidden="true"
          className="pointer-events-none absolute rounded-xl ring-2 ring-white transition-[top,left,width,height] duration-200 ease-out motion-reduce:transition-none"
          style={{
            top: rect.top - SPOTLIGHT_PADDING,
            left: rect.left - SPOTLIGHT_PADDING,
            width: rect.width + SPOTLIGHT_PADDING * 2,
            height: rect.height + SPOTLIGHT_PADDING * 2,
            boxShadow: `0 0 0 9999px ${DIM}`,
          }}
        />
      ) : null}

      <div
        ref={cardRef}
        className={cn(
          "absolute rounded-2xl border border-black/10 bg-white text-left shadow-[0_24px_64px_rgba(0,0,0,0.32)] transition-[top,left,opacity] duration-200 ease-out motion-reduce:transition-none",
          waiting && "pointer-events-none opacity-0",
        )}
        style={{ width: cardWidth, top: layout.top, left: layout.left }}
      >
        {layout.side ? (
          <span
            aria-hidden="true"
            className={cn(
              "pointer-events-none absolute rotate-45 border-black/10 bg-white",
              ARROW_BORDERS[layout.side],
            )}
            style={{
              width: ARROW_SIZE,
              height: ARROW_SIZE,
              ...arrowStyle(layout.side, layout.arrow),
            }}
          />
        ) : null}

        <div className="max-h-[calc(100dvh-32px)] overflow-y-auto p-5 sm:p-6">
          <p className="sr-only" aria-live="polite">
            Step {stepIndex + 1} of {totalSteps}: {step.title}
          </p>
          <div
            key={step.id}
            className="animate-in fade-in-0 slide-in-from-bottom-1 duration-200 motion-reduce:animate-none"
          >
            <div className="flex items-start gap-3.5">
              <span
                className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-[var(--surface-2)] text-[var(--ink-heading)]"
                aria-hidden="true"
              >
                <Icon className="size-5" />
              </span>
              <div className="min-w-0 flex-1 pt-0.5">
                <p className="text-[11.5px] font-semibold tracking-[0.08em] text-[var(--ink-muted)] uppercase">
                  Step {stepIndex + 1} of {totalSteps}
                </p>
                <h2
                  id={titleId}
                  className="mt-1 text-[19px] leading-snug font-semibold tracking-[-0.02em] text-[var(--ink-heading)]"
                >
                  {step.title}
                </h2>
              </div>
              <button
                type="button"
                onClick={skip}
                aria-label="Close tour"
                title="Close tour (Esc)"
                className="-mt-1 -mr-1 flex size-8 shrink-0 items-center justify-center rounded-lg text-[var(--ink-muted)] transition-colors hover:bg-black/[0.06] hover:text-[var(--ink-heading)]"
              >
                <X className="size-4" aria-hidden="true" />
              </button>
            </div>

            <p
              id={bodyId}
              className="mt-3.5 text-[15px] leading-[1.6] text-[var(--ink-body)]"
            >
              {step.body}
            </p>

            {step.points?.length ? (
              <ul className="mt-3 flex flex-col gap-2">
                {step.points.map((point) => (
                  <li
                    key={point.label}
                    className="flex gap-2.5 text-[14.5px] leading-[1.55] text-[var(--ink-body)]"
                  >
                    <span
                      className="mt-[0.6em] size-1.5 shrink-0 rounded-full bg-[var(--ink-heading)]"
                      aria-hidden="true"
                    />
                    <span>
                      <span className="font-semibold text-[var(--ink-heading)]">
                        {point.label}
                      </span>{" "}
                      — {point.text}
                    </span>
                  </li>
                ))}
              </ul>
            ) : null}

            {step.tip ? (
              <p className="mt-4 flex gap-2.5 rounded-xl bg-[var(--surface-2)] px-3.5 py-3 text-[13.5px] leading-[1.5] text-[var(--ink-body)]">
                <Lightbulb
                  className="mt-px size-4 shrink-0 text-[var(--ink-heading)]"
                  aria-hidden="true"
                />
                <span>{step.tip}</span>
              </p>
            ) : null}
          </div>

          <div className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-black/[0.07] pt-4">
            {/* Progress — every dot is also a shortcut to its step. Arrow keys
                cover keyboard users, so the dots stay out of the Tab order. */}
            <div className="flex items-center" role="group" aria-label="Tour progress">
              {TOUR_STEPS.map((s, i) => (
                <button
                  key={s.id}
                  type="button"
                  tabIndex={-1}
                  onClick={() => goTo(i)}
                  aria-label={`Step ${i + 1}: ${s.title}`}
                  aria-current={i === stepIndex ? "step" : undefined}
                  title={s.title}
                  className="group/dot flex h-6 items-center px-[3px]"
                >
                  <span
                    className={cn(
                      "block h-1.5 rounded-full transition-all duration-200 motion-reduce:transition-none",
                      i === stepIndex
                        ? "w-5 bg-[var(--ink-heading)]"
                        : i < stepIndex
                          ? "w-1.5 bg-black/45 group-hover/dot:bg-black/70"
                          : "w-1.5 bg-black/15 group-hover/dot:bg-black/35",
                    )}
                  />
                </button>
              ))}
            </div>

            <div className="ml-auto flex items-center gap-2">
              {isFirst ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="lg"
                  className="px-3 text-[var(--ink-muted)] hover:text-[var(--ink-heading)]"
                  onClick={skip}
                >
                  Not now
                </Button>
              ) : (
                <Button
                  type="button"
                  variant="low"
                  size="lg"
                  className="rounded-none border-2 px-3"
                  onClick={back}
                >
                  <ArrowLeft aria-hidden="true" />
                  Back
                </Button>
              )}
              <Button
                ref={primaryRef}
                type="button"
                size="lg"
                className="px-3.5 font-semibold"
                onClick={next}
              >
                {step.cta ?? (isLast ? "Finish" : "Next")}
                <ArrowRight aria-hidden="true" />
              </Button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
