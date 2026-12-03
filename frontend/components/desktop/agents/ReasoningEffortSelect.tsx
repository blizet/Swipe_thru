"use client";

import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  AGENT_EFFORT_LABELS,
  AGENT_EFFORT_LEVELS,
  type AgentEffort,
  effortOptionHint,
  offeredEfforts,
} from "@/lib/agentModel";
import type { AgentDeploySchema } from "@/lib/types";

type ReasoningEffortSelectProps = {
  value: AgentEffort;
  model: string;
  schema: AgentDeploySchema | null;
  onChange: (value: AgentEffort) => void;
  triggerClassName?: string;
  contentClassName?: string;
};

/**
 * Reasoning effort for one agent. Levels the selected model does not offer
 * are shown disabled; each offered level names its thinking-token cap.
 */
export function ReasoningEffortSelect({
  value,
  model,
  schema,
  onChange,
  triggerClassName,
  contentClassName,
}: ReasoningEffortSelectProps) {
  const offered = offeredEfforts(schema, model);
  return (
    <Select value={value} onValueChange={(next) => onChange(next as AgentEffort)}>
      <SelectTrigger className={triggerClassName} aria-label="Reasoning effort">
        <SelectValue />
      </SelectTrigger>
      <SelectContent
        position="popper"
        align="start"
        className={contentClassName}
      >
        {AGENT_EFFORT_LEVELS.map((level) => (
          <SelectItem
            key={level}
            value={level}
            disabled={!offered.includes(level)}
          >
            {AGENT_EFFORT_LABELS[level]} · {effortOptionHint(schema, model, level)}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

export default ReasoningEffortSelect;
