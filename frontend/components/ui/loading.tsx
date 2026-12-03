"use client";

import { cn } from "@/lib/utils";

type LoadingSize = "sm" | "md" | "lg" | "xl";

interface LoadingProps {
  size?: LoadingSize;
  className?: string;
  text?: string;
  showText?: boolean;
}

const sizeClasses: Record<LoadingSize, string> = {
  sm: "h-8 w-8",
  md: "h-12 w-12",
  lg: "h-16 w-16",
  xl: "h-20 w-20",
};

const textSizeClasses: Record<LoadingSize, string> = {
  sm: "text-xs",
  md: "text-sm",
  lg: "text-base",
  xl: "text-lg",
};

/** A pair of squares that orbit a shared container. */
export function Loading({
  size = "md",
  className,
  text = "Loading…",
  showText = false,
}: LoadingProps) {
  return (
    <div
      className={cn("flex flex-col items-center justify-center gap-3", className)}
      role="status"
      aria-live="polite"
      aria-label={showText ? undefined : text}
    >
      <span
        aria-hidden="true"
        className={cn("conduence-loader", sizeClasses[size])}
      />
      {showText ? (
        <p className={cn("text-center font-medium text-muted-foreground", textSizeClasses[size])}>
          {text}
        </p>
      ) : null}
    </div>
  );
}
