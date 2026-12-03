"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { usePathname, useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth";
import { hasSeenTour, markTourSeen } from "@/lib/onboarding/tourState";
import { TOUR_STEPS, type TourStep } from "@/lib/onboarding/tourSteps";

type TourContextValue = {
  active: boolean;
  step: TourStep | null;
  stepIndex: number;
  totalSteps: number;
  start: () => void;
  next: () => void;
  back: () => void;
  /** Jump straight to a step (the progress dots). */
  goTo: (index: number) => void;
  skip: () => void;
};

const TourContext = createContext<TourContextValue | null>(null);

/** Guarded — every consumer sits under `TourProvider` via `AppProviders`. */
export function useTour(): TourContextValue {
  const ctx = useContext(TourContext);
  if (!ctx) {
    throw new Error("useTour must be used within a TourProvider");
  }
  return ctx;
}

export function TourProvider({ children }: { children: ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const { ready, signedIn } = useAuth();
  const [active, setActive] = useState(false);
  const [stepIndex, setStepIndex] = useState(0);
  const autoStartedRef = useRef(false);

  const start = useCallback(() => {
    setStepIndex(0);
    setActive(true);
  }, []);

  const finish = useCallback(() => {
    markTourSeen();
    setActive(false);
  }, []);

  const next = useCallback(() => {
    if (stepIndex >= TOUR_STEPS.length - 1) {
      finish();
      return;
    }
    setStepIndex(stepIndex + 1);
  }, [stepIndex, finish]);

  const back = useCallback(() => {
    setStepIndex((i) => Math.max(0, i - 1));
  }, []);

  const goTo = useCallback((index: number) => {
    setStepIndex(Math.min(Math.max(0, index), TOUR_STEPS.length - 1));
  }, []);

  // Auto-start once per browser for a signed-in user who hasn't seen it yet.
  // The ref is set when the timer fires, not when it is scheduled: a re-run of
  // this effect (Strict Mode, or auth settling) clears the timer, and a ref set
  // up front would then stop it from ever being scheduled again.
  useEffect(() => {
    if (autoStartedRef.current) return;
    if (!ready || !signedIn) return;
    if (hasSeenTour()) {
      autoStartedRef.current = true;
      return;
    }
    const timer = window.setTimeout(() => {
      autoStartedRef.current = true;
      start();
    }, 700);
    return () => window.clearTimeout(timer);
  }, [ready, signedIn, start]);

  // Drive navigation: each step names the route its target lives on.
  useEffect(() => {
    if (!active) return;
    const step = TOUR_STEPS[stepIndex];
    if (step && pathname !== step.route) {
      router.push(step.route);
    }
  }, [active, stepIndex, pathname, router]);

  const step = active ? TOUR_STEPS[stepIndex] ?? null : null;

  const value = useMemo<TourContextValue>(
    () => ({
      active,
      step,
      stepIndex,
      totalSteps: TOUR_STEPS.length,
      start,
      next,
      back,
      goTo,
      skip: finish,
    }),
    [active, step, stepIndex, start, next, back, goTo, finish],
  );

  return <TourContext.Provider value={value}>{children}</TourContext.Provider>;
}
