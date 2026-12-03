"use client";

import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { normalizeMemoryTemperature, type MemoryTemperature } from "@/lib/agentMemory";

export function MemoryTemperatureSelect({
  value,
  onChange,
  triggerClassName,
  contentClassName,
}: {
  value: MemoryTemperature;
  onChange: (value: MemoryTemperature) => void;
  triggerClassName?: string;
  contentClassName?: string;
}) {
  return (
    <Select value={value} onValueChange={(next) => onChange(normalizeMemoryTemperature(next))}>
      <SelectTrigger className={triggerClassName} aria-label="Memory temperature">
        <SelectValue />
      </SelectTrigger>
      <SelectContent position="popper" align="start" className={contentClassName}>
        <SelectItem value="low">Low (default): 80% grounded in memory</SelectItem>
        <SelectItem value="medium">Medium: 40% grounded in memory</SelectItem>
        <SelectItem value="high">High: reason freely, flag what is outside memory</SelectItem>
      </SelectContent>
    </Select>
  );
}
