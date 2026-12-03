"use client";

import { FormEvent, useState } from "react";
import { createGraph } from "@/lib/api";
import { useAuthGate } from "@/lib/auth";
import type { AgentGraph } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";

type GraphCreatePanelProps = {
  onCreated: (graph: AgentGraph, pendingGraphId?: string) => void;
  onCreating?: (graph: AgentGraph) => void;
  onCreationFailed?: (pendingGraphId: string) => void;
  onCancel?: () => void;
  /** Compact sidebar layout without outer card chrome */
  embedded?: boolean;
  /** Prefill the Name field (agent-create path uses the in-progress agent name). */
  initialName?: string;
};

export function GraphCreatePanel({
  onCreated,
  onCreating,
  onCreationFailed,
  embedded = false,
  initialName = "",
}: GraphCreatePanelProps) {
  const [name, setName] = useState(initialName);
  const [description, setDescription] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const gate = useAuthGate();

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    const graphName = name.trim();
    if (!graphName) {
      setError("Memory name is required.");
      return;
    }
    gate(() => void create(graphName));
  }

  async function create(graphName: string) {
    const pendingGraphId = `pending:${crypto.randomUUID()}`;
    const graphDescription = description.trim() || undefined;
    onCreating?.({
      graph_id: pendingGraphId,
      name: graphName,
      description: graphDescription,
      kind: "library",
      provisioned: false,
    });
    setSaving(true);
    setError(null);
    try {
      const { graph } = await createGraph({
        name: graphName,
        description: graphDescription,
      });
      onCreated(graph, pendingGraphId);
    } catch (err) {
      onCreationFailed?.(pendingGraphId);
      setError(err instanceof Error ? err.message : "Failed to create memory");
    } finally {
      setSaving(false);
    }
  }

  return (
    <form
      onSubmit={onSubmit}
      className={cn(
        "space-y-3",
        !embedded && "rounded-xl border border-border p-4",
      )}
    >
      {!embedded ? (
        <h2 className="text-sm font-semibold tracking-tight">New memory</h2>
      ) : null}
      <div>
        <label className="text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase">
          Name
        </label>
        <Input
          value={name}
          onChange={(e) => setName(e.target.value)}
          placeholder="e.g. BTC thesis memory"
          maxLength={80}
          className="mt-1.5 h-9 rounded-xl border-black/[0.08] bg-black/[0.03]"
        />
      </div>
      <div>
        <label className="text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase">
          Description
        </label>
        <Textarea
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder="Optional notes about this memory"
          className="mt-1.5 min-h-[72px] resize-none border-black/[0.08] bg-black/[0.03] text-sm"
        />
      </div>
      {error ? <p className="text-xs text-destructive">{error}</p> : null}
      <div className="flex items-center justify-end border-t border-black/[0.06] pt-4">
        <Button
          type="submit"
          disabled={saving}
          className="rounded-xl border border-[var(--amber)]/30 bg-[var(--yellow-wash)] text-[var(--amber)]/90 hover:bg-[var(--amber)]/20 hover:text-[var(--amber)]"
        >
          {saving ? "Creating…" : "Create memory"}
        </Button>
      </div>
    </form>
  );
}
