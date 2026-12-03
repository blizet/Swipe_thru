"use client";

import type { ReactNode } from "react";
import { Info } from "lucide-react";

import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";

const FIELD_LABEL_CLASS =
  "text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase";

/** Info icon that shows a field's explanation on hover or focus. */
export function InfoTip({
  children,
  label = "More info",
}: {
  children: ReactNode;
  label?: string;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          className="inline-flex shrink-0 text-muted-foreground/60 transition-colors hover:text-muted-foreground focus-visible:text-muted-foreground"
          aria-label={label}
        >
          <Info className="size-3" />
        </button>
      </TooltipTrigger>
      {/* Above the agent panels' popper layers (z-[120]). */}
      <TooltipContent side="top" sideOffset={4} className="z-[130]">
        <p className="max-w-[260px] text-xs leading-snug">{children}</p>
      </TooltipContent>
    </Tooltip>
  );
}

/**
 * A form field's heading. Its explanation, when given, sits behind an info
 * icon on the same line instead of as text under the field.
 */
export function FieldLabel({
  children,
  hint,
  className = FIELD_LABEL_CLASS,
}: {
  children: ReactNode;
  hint?: ReactNode;
  className?: string;
}) {
  return (
    <div className="flex items-center gap-1">
      <label className={className}>{children}</label>
      {hint ? (
        <InfoTip
          label={typeof children === "string" ? `About ${children}` : undefined}
        >
          {hint}
        </InfoTip>
      ) : null}
    </div>
  );
}
