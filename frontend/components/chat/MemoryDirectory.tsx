"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Loader2, Minimize2, Search, Trash2, X } from "lucide-react";
import {
  deleteGraphEdge,
  deleteGraphNode,
  fetchGraphSchema,
  updateGraphEdge,
  updateGraphNode,
  type GraphMutationPayload,
  type GraphSchema,
} from "@/lib/api";
import {
  loadConsideredFilter,
  subscribeConsideredFilter,
  type ConsideredFilterState,
} from "@/lib/chat/consideredFilter";
import { humanizeRelation, nodeTypeLabel } from "@/lib/chat/memoryFormat";
import type { GraphEdge, GraphNode } from "@/lib/types";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { cn } from "@/lib/utils";

const PAGE_SIZE = 40;
const NODE_SUMMARY_MAX = 500;
const EDGE_FACT_MAX = 250;

type Status = { kind: "ok" | "error" | "info"; message: string } | null;

type MemoryDirectoryProps = {
  graphId: string;
  nodes: GraphNode[];
  edges: GraphEdge[];
  /** A save/delete/create just landed — parent applies it to shared graph state. */
  onMutated: (graph: GraphMutationPayload) => void;
  onClosePanel?: () => void;
};

type AttrRow = { key: string; value: string };

function attrsToRows(attrs: Record<string, unknown> | undefined): AttrRow[] {
  const entries = Object.entries(attrs || {});
  if (!entries.length) return [{ key: "", value: "" }];
  return entries.map(([key, value]) => ({
    key,
    value: value == null ? "" : String(value),
  }));
}

function rowsToAttrs(rows: AttrRow[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const row of rows) {
    const key = row.key.trim();
    if (key) out[key] = row.value;
  }
  return out;
}

function attrsEqual(a: Record<string, string>, b: Record<string, string>): boolean {
  const ak = Object.keys(a).sort();
  const bk = Object.keys(b).sort();
  if (ak.length !== bk.length) return false;
  return ak.every((k, i) => k === bk[i] && a[k] === b[k]);
}

/** Null out attributes the baseline had but the draft removed, so the server clears them. */
function attributesPatch(
  baseline: Record<string, string>,
  draft: Record<string, string>,
): Record<string, string | null> {
  const merged: Record<string, string | null> = { ...draft };
  for (const key of Object.keys(baseline)) {
    if (!(key in merged)) merged[key] = null;
  }
  for (const key of Object.keys(merged)) {
    if (merged[key] === "") merged[key] = null;
  }
  return merged;
}

function AttrEditor({
  rows,
  onChange,
  disabled,
}: {
  rows: AttrRow[];
  onChange: (rows: AttrRow[]) => void;
  disabled?: boolean;
}) {
  return (
    <div className="space-y-1.5">
      {rows.map((row, i) => (
        <div key={i} className="flex items-center gap-1.5">
          <input
            type="text"
            value={row.key}
            disabled={disabled}
            onChange={(e) =>
              onChange(rows.map((r, j) => (j === i ? { ...r, key: e.target.value } : r)))
            }
            placeholder="key"
            className="h-8 w-[38%] rounded-md border border-border bg-[var(--surface-1)] px-2 text-[13px] text-foreground outline-none placeholder:text-muted-foreground focus-visible:border-black/25"
          />
          <input
            type="text"
            value={row.value}
            disabled={disabled}
            onChange={(e) =>
              onChange(rows.map((r, j) => (j === i ? { ...r, value: e.target.value } : r)))
            }
            placeholder="value"
            className="h-8 flex-1 rounded-md border border-border bg-[var(--surface-1)] px-2 text-[13px] text-foreground outline-none placeholder:text-muted-foreground focus-visible:border-black/25"
          />
          <button
            type="button"
            disabled={disabled}
            onClick={() =>
              onChange(
                rows.length <= 1
                  ? [{ key: "", value: "" }]
                  : rows.filter((_, j) => j !== i),
              )
            }
            aria-label="Remove property"
            className="flex size-8 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-black/[0.06] hover:text-foreground disabled:opacity-40"
          >
            <X className="size-3.5" />
          </button>
        </div>
      ))}
      <button
        type="button"
        disabled={disabled}
        onClick={() => onChange([...rows, { key: "", value: "" }])}
        className="text-[12px] font-medium text-muted-foreground hover:text-foreground disabled:opacity-40"
      >
        + Add property
      </button>
    </div>
  );
}

function FieldLabel({ children }: { children: React.ReactNode }) {
  return (
    <p className="mb-1 mt-3 text-[11px] font-medium uppercase tracking-[0.06em] text-[var(--amber)] first:mt-1.5">
      {children}
    </p>
  );
}

function EditorActions({
  dirty,
  busy,
  status,
  onSave,
  onDiscard,
  onDelete,
  saveLabel = "Save",
}: {
  dirty: boolean;
  busy: boolean;
  status: Status;
  onSave: () => void;
  onDiscard?: () => void;
  onDelete?: () => void;
  saveLabel?: string;
}) {
  return (
    <div className="shrink-0 border-t border-border/70 px-3 py-3">
      {status ? (
        <p
          className={cn(
            "mb-2 text-[12px] leading-snug",
            status.kind === "error"
              ? "text-destructive"
              : status.kind === "ok"
                ? "text-[var(--green)]"
                : "text-muted-foreground",
          )}
        >
          {status.message}
        </p>
      ) : null}
      <div className="grid grid-cols-3 gap-2">
        <button
          type="button"
          disabled={!dirty || busy}
          onClick={onSave}
          className="inline-flex h-9 w-full items-center justify-center gap-1.5 rounded-none border-[2px] border-solid border-[#0B0B0C] bg-[#48A8D0] px-2 text-[13px] font-semibold text-[#0B0B0C] shadow-none transition-colors hover:bg-[#3A96BC] disabled:cursor-default disabled:opacity-35"
        >
          {busy ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
          {saveLabel}
        </button>
        {onDiscard ? (
          <button
            type="button"
            disabled={!dirty || busy}
            onClick={onDiscard}
            className="inline-flex h-9 w-full items-center justify-center rounded-none border-[2px] border-solid border-[#0B0B0C] bg-[#48A8D0] px-2 text-[13px] font-medium text-[#0B0B0C] shadow-none transition-colors hover:bg-[#3A96BC] disabled:cursor-default disabled:opacity-35"
          >
            Discard
          </button>
        ) : (
          <span aria-hidden="true" />
        )}
        {onDelete ? (
          <button
            type="button"
            disabled={busy}
            onClick={onDelete}
            aria-label="Delete"
            className="inline-flex h-9 w-full items-center justify-center gap-1.5 rounded-none border-[2px] border-solid border-[var(--red)] bg-white px-2 text-[13px] font-medium text-[var(--red)] shadow-none transition-colors hover:bg-white disabled:cursor-default disabled:opacity-35"
          >
            <Trash2 className="size-3.5" aria-hidden="true" />
            Delete
          </button>
        ) : (
          <span aria-hidden="true" />
        )}
      </div>
    </div>
  );
}

function NodeEditorForm({
  draft,
  onDraftChange,
  busy,
  status,
  dirty,
  onSave,
  onDiscard,
  onDelete,
}: {
  draft: { name: string; summary: string; attrRows: AttrRow[] };
  onDraftChange: (draft: { name: string; summary: string; attrRows: AttrRow[] }) => void;
  busy: boolean;
  status: Status;
  dirty: boolean;
  onSave: () => void;
  onDiscard: () => void;
  onDelete: () => void;
}) {
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1 overflow-y-auto px-3 py-3">
        <FieldLabel>Name</FieldLabel>
        <input
          type="text"
          value={draft.name}
          disabled={busy}
          onChange={(e) => onDraftChange({ ...draft, name: e.target.value })}
          className="h-9 w-full rounded-md border border-border bg-[var(--surface-1)] px-2.5 text-[14px] text-foreground outline-none focus-visible:border-black/25"
        />
        <FieldLabel>Summary</FieldLabel>
        <textarea
          value={draft.summary}
          disabled={busy}
          onChange={(e) => onDraftChange({ ...draft, summary: e.target.value })}
          maxLength={NODE_SUMMARY_MAX}
          rows={4}
          className="w-full resize-none rounded-md border border-border bg-[var(--surface-1)] px-2.5 py-2 text-[13.5px] leading-relaxed text-foreground outline-none focus-visible:border-black/25"
        />
        <p className="mt-1 text-right text-[11px] text-muted-foreground">
          {draft.summary.length} / {NODE_SUMMARY_MAX}
        </p>
        <FieldLabel>Properties</FieldLabel>
        <AttrEditor
          rows={draft.attrRows}
          disabled={busy}
          onChange={(rows) => onDraftChange({ ...draft, attrRows: rows })}
        />
      </div>
      <EditorActions
        dirty={dirty}
        busy={busy}
        status={status}
        onSave={onSave}
        onDiscard={onDiscard}
        onDelete={onDelete}
      />
    </div>
  );
}

function EdgeEditorForm({
  sourceName,
  targetName,
  draft,
  onDraftChange,
  edgeTypes,
  busy,
  status,
  dirty,
  onSave,
  onDiscard,
  onDelete,
}: {
  sourceName: string;
  targetName: string;
  draft: { name: string; fact: string; attrRows: AttrRow[] };
  onDraftChange: (draft: { name: string; fact: string; attrRows: AttrRow[] }) => void;
  edgeTypes: string[];
  busy: boolean;
  status: Status;
  dirty: boolean;
  onSave: () => void;
  onDiscard: () => void;
  onDelete: () => void;
}) {
  const options = edgeTypes.includes(draft.name)
    ? edgeTypes
    : [draft.name, ...edgeTypes].filter(Boolean);
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1 overflow-y-auto px-3 py-3">
        <FieldLabel>Type</FieldLabel>
        <Select
          value={draft.name}
          disabled={busy}
          onValueChange={(value) => onDraftChange({ ...draft, name: value })}
        >
          <SelectTrigger
            aria-label="Relationship type"
            className="h-9 w-full border-border bg-[var(--surface-1)] px-2.5 text-[13.5px] dark:bg-[var(--surface-1)] dark:hover:bg-[var(--surface-1)] focus-visible:border-black/25"
          >
            <SelectValue placeholder="Select type" />
          </SelectTrigger>
          <SelectContent
            position="popper"
            side="bottom"
            align="start"
            sideOffset={6}
            className="z-[140] border border-border bg-[var(--bg)]"
          >
            {options.map((t) => (
              <SelectItem key={t} value={t} className="text-[13px]">
                {humanizeRelation(t)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <p className="mt-1.5 text-[12px] text-muted-foreground">
          {sourceName} → {targetName}
        </p>

        <FieldLabel>Fact</FieldLabel>
        <textarea
          value={draft.fact}
          disabled={busy}
          onChange={(e) => onDraftChange({ ...draft, fact: e.target.value })}
          maxLength={EDGE_FACT_MAX}
          rows={4}
          className="w-full resize-none rounded-md border border-border bg-[var(--surface-1)] px-2.5 py-2 text-[13.5px] leading-relaxed text-foreground outline-none focus-visible:border-black/25"
        />
        <p className="mt-1 text-right text-[11px] text-muted-foreground">
          {draft.fact.length} / {EDGE_FACT_MAX}
        </p>

        <FieldLabel>Attributes</FieldLabel>
        <AttrEditor
          rows={draft.attrRows}
          disabled={busy}
          onChange={(rows) => onDraftChange({ ...draft, attrRows: rows })}
        />
      </div>
      <EditorActions
        dirty={dirty}
        busy={busy}
        status={status}
        onSave={onSave}
        onDiscard={onDiscard}
        onDelete={onDelete}
      />
    </div>
  );
}

export function MemoryDirectory({
  graphId,
  nodes,
  edges,
  onMutated,
  onClosePanel,
}: MemoryDirectoryProps) {
  const [listScope, setListScope] = useState<"entities" | "relationships">(
    "entities",
  );
  const [search, setSearch] = useState("");
  const [entityFilter, setEntityFilter] = useState("");
  const [edgeFilter, setEdgeFilter] = useState("");
  const [visibleEntityCount, setVisibleEntityCount] = useState(PAGE_SIZE);
  const [visibleEdgeCount, setVisibleEdgeCount] = useState(PAGE_SIZE);
  const [schema, setSchema] = useState<GraphSchema | null>(null);

  const [editingNodeId, setEditingNodeId] = useState<string | null>(null);
  const [nodeDraft, setNodeDraft] = useState<{
    name: string;
    summary: string;
    attrRows: AttrRow[];
  } | null>(null);
  const [nodeBusy, setNodeBusy] = useState(false);
  const [nodeStatus, setNodeStatus] = useState<Status>(null);

  const [editingEdgeId, setEditingEdgeId] = useState<string | null>(null);
  const [edgeDraft, setEdgeDraft] = useState<{
    name: string;
    fact: string;
    attrRows: AttrRow[];
  } | null>(null);
  const [edgeBusy, setEdgeBusy] = useState(false);
  const [edgeStatus, setEdgeStatus] = useState<Status>(null);
  const autoOpenedScopeRef = useRef<"entities" | "relationships" | null>(null);

  const [considered, setConsidered] = useState<ConsideredFilterState>(() =>
    loadConsideredFilter(),
  );

  useEffect(() => {
    fetchGraphSchema()
      .then(setSchema)
      .catch(() => {
        // Editors fall back to the edge's current type only.
      });
  }, []);

  useEffect(() => {
    return subscribeConsideredFilter(setConsidered);
  }, []);

  const nodeById = useMemo(() => {
    const map = new Map<string, GraphNode>();
    for (const node of nodes) if (node.id) map.set(node.id, node);
    return map;
  }, [nodes]);

  // Brainstorm: only the session's cumulative considered evidence (same set
  // the Matrix "Considered" toggle uses). Shape keeps the full memory.
  const brainstormScoped = considered.mode === "brainstorm";

  const consideredNodeNames = useMemo(() => {
    const set = new Set<string>();
    for (const name of [
      ...considered.nodeNames,
      ...considered.consideredNodes.map((node) => node.name),
    ]) {
      const key = String(name || "").trim().toLowerCase();
      if (key) set.add(key);
    }
    return set;
  }, [considered.consideredNodes, considered.nodeNames]);

  const consideredEdgeIds = useMemo(() => {
    const set = new Set<string>();
    for (const id of [
      ...considered.edgeIds,
      ...considered.consideredEdges.map((edge) => edge.id),
    ]) {
      const key = String(id || "").trim();
      if (key) set.add(key);
    }
    return set;
  }, [considered.consideredEdges, considered.edgeIds]);

  const scopedNodes = useMemo(() => {
    if (!brainstormScoped) return nodes;
    const endpointIds = new Set<string>();
    for (const edge of edges) {
      if (!consideredEdgeIds.has(edge.id)) continue;
      if (edge.source) endpointIds.add(edge.source);
      if (edge.target) endpointIds.add(edge.target);
    }
    return nodes.filter(
      (node) =>
        consideredNodeNames.has(String(node.name || "").trim().toLowerCase()) ||
        endpointIds.has(node.id),
    );
  }, [brainstormScoped, nodes, edges, consideredNodeNames, consideredEdgeIds]);

  const scopedEdges = useMemo(() => {
    if (!brainstormScoped) return edges;
    return edges.filter((edge) => consideredEdgeIds.has(edge.id));
  }, [brainstormScoped, edges, consideredEdgeIds]);

  const entityTypeOptions = useMemo(() => {
    const counts = new Map<string, number>();
    for (const node of scopedNodes) {
      const label = nodeTypeLabel(node);
      counts.set(label, (counts.get(label) || 0) + 1);
    }
    return Array.from(counts.entries())
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([label, count]) => ({ label, count }));
  }, [scopedNodes]);

  const edgeTypeOptions = useMemo(() => {
    const counts = new Map<string, number>();
    for (const edge of scopedEdges) {
      const name = String(edge.name || "").trim();
      if (!name) continue;
      counts.set(name, (counts.get(name) || 0) + 1);
    }
    return Array.from(counts.entries())
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([name, count]) => ({ name, count }));
  }, [scopedEdges]);

  const filteredNodes = useMemo(() => {
    const q = search.trim().toLowerCase();
    return scopedNodes
      .filter((node) => {
        if (entityFilter && nodeTypeLabel(node) !== entityFilter) return false;
        if (!q) return true;
        const name = String(node.name || "").toLowerCase();
        const summary = String(node.summary || "").toLowerCase();
        return (
          name.includes(q) ||
          summary.includes(q) ||
          nodeTypeLabel(node).toLowerCase().includes(q)
        );
      })
      .sort((a, b) => String(a.name || "").localeCompare(String(b.name || "")));
  }, [scopedNodes, search, entityFilter]);

  const filteredEdges = useMemo(() => {
    const q = search.trim().toLowerCase();
    return scopedEdges
      .filter((edge) => {
        if (edgeFilter && edge.name !== edgeFilter) return false;
        if (!q) return true;
        const fact = String(edge.fact || "").toLowerCase();
        const relation = humanizeRelation(edge.name).toLowerCase();
        const source = edge.source ? nodeById.get(edge.source)?.name || "" : "";
        const target = edge.target ? nodeById.get(edge.target)?.name || "" : "";
        return (
          fact.includes(q) ||
          relation.includes(q) ||
          String(edge.name || "").toLowerCase().includes(q) ||
          source.toLowerCase().includes(q) ||
          target.toLowerCase().includes(q)
        );
      })
      .sort((a, b) => {
        const af = String(a.fact || a.name || "");
        const bf = String(b.fact || b.name || "");
        return af.localeCompare(bf);
      });
  }, [scopedEdges, search, edgeFilter, nodeById]);

  // Opening the panel (and changing scopes) should immediately present the
  // first visible record in the side-by-side editor. A manual close remains
  // closed because that scope has already been auto-opened.
  useEffect(() => {
    if (
      autoOpenedScopeRef.current === listScope ||
      editingNodeId ||
      editingEdgeId ||
      nodeBusy ||
      edgeBusy
    ) {
      return;
    }

    if (listScope === "entities") {
      const node = filteredNodes[0];
      if (!node) return;
      const frame = window.requestAnimationFrame(() => {
        autoOpenedScopeRef.current = listScope;
        setEditingEdgeId(null);
        setEdgeDraft(null);
        setEdgeStatus(null);
        setEditingNodeId(node.id);
        setNodeStatus(null);
        setNodeDraft({
          name: node.name || "",
          summary: node.summary || "",
          attrRows: attrsToRows(node.attributes),
        });
      });
      return () => window.cancelAnimationFrame(frame);
    }

    const edge = filteredEdges[0];
    if (!edge) return;
    const frame = window.requestAnimationFrame(() => {
      autoOpenedScopeRef.current = listScope;
      setEditingNodeId(null);
      setNodeDraft(null);
      setNodeStatus(null);
      setEditingEdgeId(edge.id);
      setEdgeStatus(null);
      setEdgeDraft({
        name: edge.name || "",
        fact: edge.fact || "",
        attrRows: attrsToRows(edge.attributes),
      });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [
    edgeBusy,
    editingEdgeId,
    editingNodeId,
    filteredEdges,
    filteredNodes,
    listScope,
    nodeBusy,
  ]);

  const visibleNodes = filteredNodes.slice(0, visibleEntityCount);
  const hasMoreNodes = filteredNodes.length > visibleNodes.length;
  const visibleEdges = filteredEdges.slice(0, visibleEdgeCount);
  const hasMoreEdges = filteredEdges.length > visibleEdges.length;

  function closeNodeEditor() {
    setEditingNodeId(null);
    setNodeDraft(null);
    setNodeStatus(null);
  }

  function closeEdgeEditor() {
    setEditingEdgeId(null);
    setEdgeDraft(null);
    setEdgeStatus(null);
  }

  function openNode(node: GraphNode) {
    if (nodeBusy || edgeBusy) return;
    closeEdgeEditor();
    if (editingNodeId === node.id) return;
    setEditingNodeId(node.id);
    setNodeStatus(null);
    setNodeDraft({
      name: node.name || "",
      summary: node.summary || "",
      attrRows: attrsToRows(node.attributes),
    });
  }

  function openEdge(edge: GraphEdge) {
    if (nodeBusy || edgeBusy) return;
    closeNodeEditor();
    if (editingEdgeId === edge.id) return;
    setEditingEdgeId(edge.id);
    setEdgeStatus(null);
    setEdgeDraft({
      name: edge.name || "",
      fact: edge.fact || "",
      attrRows: attrsToRows(edge.attributes),
    });
  }

  const editingNode =
    listScope === "entities"
      ? filteredNodes.find((n) => n.id === editingNodeId) || null
      : null;
  const editingEdge =
    listScope === "relationships"
      ? filteredEdges.find((e) => e.id === editingEdgeId) || null
      : null;

  const nodeBaselineAttrs = useMemo(
    () => rowsToAttrs(attrsToRows(editingNode?.attributes)),
    [editingNode],
  );
  const nodeDirty = Boolean(
    editingNode &&
      nodeDraft &&
      (nodeDraft.name !== (editingNode.name || "") ||
        nodeDraft.summary !== (editingNode.summary || "") ||
        !attrsEqual(rowsToAttrs(nodeDraft.attrRows), nodeBaselineAttrs)),
  );

  const edgeBaselineAttrs = useMemo(
    () => rowsToAttrs(attrsToRows(editingEdge?.attributes)),
    [editingEdge],
  );
  const edgeDirty = Boolean(
    editingEdge &&
      edgeDraft &&
      (edgeDraft.name !== (editingEdge.name || "") ||
        edgeDraft.fact !== (editingEdge.fact || "") ||
        !attrsEqual(rowsToAttrs(edgeDraft.attrRows), edgeBaselineAttrs)),
  );

  async function saveNode() {
    if (!editingNode || !nodeDraft || nodeBusy) return;
    const name = nodeDraft.name.trim();
    if (!name) {
      setNodeStatus({ kind: "error", message: "Name is required." });
      return;
    }
    const summary = nodeDraft.summary.slice(0, NODE_SUMMARY_MAX);
    setNodeBusy(true);
    setNodeStatus({ kind: "info", message: "Saving…" });
    try {
      const draftAttrs = rowsToAttrs(nodeDraft.attrRows);
      const { graph } = await updateGraphNode(
        editingNode.id,
        { name, summary, attributes: attributesPatch(nodeBaselineAttrs, draftAttrs) },
        graphId,
      );
      onMutated(graph);
      setNodeDraft({ name, summary, attrRows: attrsToRows(draftAttrs) });
      setNodeStatus({ kind: "ok", message: "Saved." });
    } catch (err) {
      setNodeStatus({
        kind: "error",
        message: err instanceof Error ? err.message : "Save failed.",
      });
    } finally {
      setNodeBusy(false);
    }
  }

  function discardNode() {
    if (!editingNode) return;
    setNodeDraft({
      name: editingNode.name || "",
      summary: editingNode.summary || "",
      attrRows: attrsToRows(editingNode.attributes),
    });
    setNodeStatus(null);
  }

  async function deleteNode() {
    if (!editingNode || nodeBusy) return;
    if (
      !window.confirm(
        `Delete "${editingNode.name}"? Connected relationships will also be removed.`,
      )
    ) {
      return;
    }
    setNodeBusy(true);
    setNodeStatus({ kind: "info", message: "Deleting…" });
    try {
      const graph = await deleteGraphNode(editingNode.id, graphId);
      onMutated(graph);
      closeNodeEditor();
      closeEdgeEditor();
    } catch (err) {
      setNodeStatus({
        kind: "error",
        message: err instanceof Error ? err.message : "Delete failed.",
      });
    } finally {
      setNodeBusy(false);
    }
  }

  async function saveEdge() {
    if (!editingEdge || !edgeDraft || edgeBusy) return;
    const name = edgeDraft.name.trim();
    if (!name) {
      setEdgeStatus({ kind: "error", message: "Relation type is required." });
      return;
    }
    const fact = edgeDraft.fact.trim();
    if (fact.length > EDGE_FACT_MAX) {
      setEdgeStatus({
        kind: "error",
        message: `Fact must be ${EDGE_FACT_MAX} characters or fewer (currently ${fact.length}).`,
      });
      return;
    }
    setEdgeBusy(true);
    setEdgeStatus({ kind: "info", message: "Saving…" });
    try {
      const draftAttrs = rowsToAttrs(edgeDraft.attrRows);
      const attributes = attributesPatch(edgeBaselineAttrs, draftAttrs);
      if ("fact" in edgeBaselineAttrs || "fact" in draftAttrs) {
        attributes.fact = fact;
      }
      const { graph } = await updateGraphEdge(
        editingEdge.id,
        { name, fact, attributes },
        graphId,
      );
      onMutated(graph);
      setEdgeDraft({ name, fact, attrRows: attrsToRows(draftAttrs) });
      setEdgeStatus({ kind: "ok", message: "Saved." });
    } catch (err) {
      setEdgeStatus({
        kind: "error",
        message: err instanceof Error ? err.message : "Save failed.",
      });
    } finally {
      setEdgeBusy(false);
    }
  }

  function discardEdge() {
    if (!editingEdge) return;
    setEdgeDraft({
      name: editingEdge.name || "",
      fact: editingEdge.fact || "",
      attrRows: attrsToRows(editingEdge.attributes),
    });
    setEdgeStatus(null);
  }

  async function deleteEdge() {
    if (!editingEdge || edgeBusy) return;
    if (!window.confirm("Delete this relationship?")) return;
    setEdgeBusy(true);
    setEdgeStatus({ kind: "info", message: "Deleting…" });
    try {
      const graph = await deleteGraphEdge(editingEdge.id, graphId);
      onMutated(graph);
      closeEdgeEditor();
    } catch (err) {
      setEdgeStatus({
        kind: "error",
        message: err instanceof Error ? err.message : "Delete failed.",
      });
    } finally {
      setEdgeBusy(false);
    }
  }

  function resetVisibleCounts() {
    setVisibleEntityCount(PAGE_SIZE);
    setVisibleEdgeCount(PAGE_SIZE);
  }

  const showingEntities = listScope === "entities";
  function switchScope(next: "entities" | "relationships") {
    if (next === listScope) return;
    setListScope(next);
    setSearch("");
    resetVisibleCounts();
    closeNodeEditor();
    closeEdgeEditor();
  }

  const editingEdgeSource =
    (editingEdge?.source ? nodeById.get(editingEdge.source)?.name : "") || "…";
  const editingEdgeTarget =
    (editingEdge?.target ? nodeById.get(editingEdge.target)?.name : "") || "…";
  const editorOpen = Boolean(
    (editingNode && nodeDraft) || (editingEdge && edgeDraft),
  );

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-1 flex-col">
      <div className="flex shrink-0 items-center gap-1 border-b border-black/10 px-4 pb-0.5 pt-2.5">
        <div
          className="flex min-w-0 flex-1 items-center gap-1"
          role="tablist"
          aria-label="Memory list scope"
        >
          <button
            type="button"
            role="tab"
            aria-selected={showingEntities}
            onClick={() => switchScope("entities")}
            className={cn(
              "inline-flex items-center px-3 py-2.5 text-[13.5px] font-medium transition-colors",
              showingEntities
                ? "text-[var(--amber)]"
                : "text-[var(--text-tertiary)] hover:text-[var(--text-secondary)]",
            )}
          >
            Entities
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={!showingEntities}
            onClick={() => switchScope("relationships")}
            className={cn(
              "inline-flex items-center px-3 py-2.5 text-[13.5px] font-medium transition-colors",
              !showingEntities
                ? "text-[var(--amber)]"
                : "text-[var(--text-tertiary)] hover:text-[var(--text-secondary)]",
            )}
          >
            Relations
          </button>
        </div>
        {onClosePanel ? (
          <button
            type="button"
            className="ml-auto inline-flex size-8 shrink-0 -translate-y-1 items-center justify-center bg-transparent text-[var(--muted)] transition-colors hover:text-black"
            aria-label="Collapse entities and relations"
            title="Collapse entities and relations"
            onClick={onClosePanel}
          >
            <Minimize2 className="size-4" aria-hidden="true" />
          </button>
        ) : null}
      </div>

      <div className="flex min-h-0 flex-1 overflow-hidden">
        <section
          className={cn(
            "flex min-h-0 min-w-0 flex-col overflow-hidden",
            editorOpen ? "flex-[0_0_50%] border-r border-border" : "flex-1",
          )}
          aria-label="Entities and relations"
        >
      <div className="flex shrink-0 items-center gap-1.5 border-b border-black/[0.06] px-3 py-2.5">
        {showingEntities ? (
          <Select
            value={entityFilter || "all"}
            onValueChange={(value) => {
              setEntityFilter(value === "all" ? "" : value);
              resetVisibleCounts();
            }}
          >
            <SelectTrigger
              aria-label="Filter by entity type"
              className="!h-8 w-[42%] shrink-0 border-border bg-transparent px-2 py-0 text-[13px] dark:bg-transparent dark:hover:bg-transparent focus-visible:border-[var(--amber)]/40 [&_svg:not([class*='size-'])]:size-3.5"
            >
              <SelectValue placeholder="All entities" />
            </SelectTrigger>
            <SelectContent
              position="popper"
              side="bottom"
              align="start"
              sideOffset={6}
              className="z-[120] border border-border bg-[var(--bg)]"
            >
              <SelectItem value="all" className="text-[13px]">
                All entities
              </SelectItem>
              {entityTypeOptions.map(({ label, count }) => (
                <SelectItem key={label} value={label} className="text-[13px]">
                  {label} ({count})
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        ) : (
          <Select
            value={edgeFilter || "all"}
            onValueChange={(value) => {
              setEdgeFilter(value === "all" ? "" : value);
              resetVisibleCounts();
            }}
          >
            <SelectTrigger
              aria-label="Filter by relationship type"
              className="!h-8 w-[42%] shrink-0 border-border bg-transparent px-2 py-0 text-[13px] dark:bg-transparent dark:hover:bg-transparent focus-visible:border-[var(--amber)]/40 [&_svg:not([class*='size-'])]:size-3.5"
            >
              <SelectValue placeholder="All relations" />
            </SelectTrigger>
            <SelectContent
              position="popper"
              side="bottom"
              align="start"
              sideOffset={6}
              className="z-[120] border border-border bg-[var(--bg)]"
            >
              <SelectItem value="all" className="text-[13px]">
                All relations
              </SelectItem>
              {edgeTypeOptions.map(({ name, count }) => (
                <SelectItem key={name} value={name} className="text-[13px]">
                  {humanizeRelation(name)} ({count})
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <div className="relative min-w-0 flex-1">
          <Search className="pointer-events-none absolute left-2 top-1/2 size-3.5 -translate-y-1/2 text-[var(--amber)]/65" />
          <input
            type="search"
            value={search}
            onChange={(e) => {
              setSearch(e.target.value);
              resetVisibleCounts();
            }}
            placeholder={showingEntities ? "Search entities…" : "Search relations…"}
            className="h-8 w-full rounded-lg border border-border bg-transparent pl-7 pr-7 text-[13px] text-foreground outline-none placeholder:text-muted-foreground focus-visible:border-[var(--amber)]/40"
          />
          {search ? (
            <button
              type="button"
              onClick={() => setSearch("")}
              aria-label="Clear search"
              className="absolute right-1.5 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-[var(--amber)]/80"
            >
              <X className="size-3.5" />
            </button>
          ) : null}
        </div>
      </div>

      <div className="flex min-h-0 flex-1">
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto px-1 py-1">
          {showingEntities ? (
            <>
              {filteredNodes.length ? (
                <div>
                  {visibleNodes.map((node) => {
                    const selected = editingNode?.id === node.id;
                    const type = nodeTypeLabel(node);
                    return (
                      <button
                        key={node.id}
                        type="button"
                        onClick={() => openNode(node)}
                        aria-pressed={selected}
                        className={cn(
                          "relative flex w-full min-w-0 flex-col gap-1 border-b border-border/40 py-2.5 pl-2.5 pr-1 text-left transition-colors last:border-b-0",
                          selected
                            ? "bg-[var(--yellow-wash)] before:absolute before:left-0 before:top-1/2 before:h-[55%] before:w-[2px] before:-translate-y-1/2 before:rounded-full before:bg-[var(--amber)]"
                            : "hover:bg-black/[0.03]",
                        )}
                      >
                        <span className="inline-flex w-fit max-w-full truncate text-[10px] font-medium uppercase tracking-normal text-muted-foreground">
                          {type}
                        </span>
                        <p className="truncate text-[15px] text-foreground/90">
                          {String(node.name || "Untitled").trim()}
                        </p>
                      </button>
                    );
                  })}
                </div>
              ) : (
                <p className="px-1 py-2 text-[13px] text-muted-foreground">
                  {brainstormScoped && !scopedNodes.length
                    ? "Ask a question — I'll show entities considered in this session."
                    : scopedNodes.length
                      ? "No matching entities."
                      : "No entities yet."}
                </p>
              )}
              {hasMoreNodes ? (
                <button
                  type="button"
                  onClick={() => setVisibleEntityCount((c) => c + PAGE_SIZE)}
                  className="mt-2 self-center rounded-full border border-border/60 px-3 py-1 text-[13px] font-medium text-muted-foreground hover:bg-black/[0.03] hover:text-foreground"
                >
                  Show more ({filteredNodes.length - visibleNodes.length} left)
                </button>
              ) : null}
            </>
          ) : (
            <>
              {filteredEdges.length ? (
                <div>
                  {visibleEdges.map((edge) => {
                    const selected = editingEdge?.id === edge.id;
                    const sourceName =
                      (edge.source ? nodeById.get(edge.source)?.name : "") || "…";
                    const targetName =
                      (edge.target ? nodeById.get(edge.target)?.name : "") || "…";
                    const relation = humanizeRelation(edge.name);
                    return (
                      <button
                        key={edge.id}
                        type="button"
                        onClick={() => openEdge(edge)}
                        aria-pressed={selected}
                        className={cn(
                          "relative flex w-full min-w-0 flex-col gap-1 border-b border-border/40 py-2.5 pl-2.5 pr-1 text-left transition-colors last:border-b-0",
                          selected
                            ? "bg-[var(--yellow-wash)] before:absolute before:left-0 before:top-1/2 before:h-[55%] before:w-[2px] before:-translate-y-1/2 before:rounded-full before:bg-[var(--amber)]"
                            : "hover:bg-black/[0.03]",
                        )}
                      >
                        <span className="inline-flex w-fit max-w-full truncate text-[10px] font-medium uppercase tracking-normal text-muted-foreground">
                          {relation}
                        </span>
                        <p className="truncate text-[15px] text-foreground/90">
                          {sourceName} → {targetName}
                        </p>
                      </button>
                    );
                  })}
                </div>
              ) : (
                <p className="px-1 py-2 text-[13px] text-muted-foreground">
                  {brainstormScoped && !scopedEdges.length
                    ? "Ask a question — I'll show relationships considered in this session."
                    : scopedEdges.length
                      ? "No matching relationships."
                      : "No relationships yet."}
                </p>
              )}
              {hasMoreEdges ? (
                <button
                  type="button"
                  onClick={() => setVisibleEdgeCount((c) => c + PAGE_SIZE)}
                  className="mt-2 self-center rounded-full border border-border/60 px-3 py-1 text-[13px] font-medium text-muted-foreground hover:bg-black/[0.03] hover:text-foreground"
                >
                  Show more ({filteredEdges.length - visibleEdges.length} left)
                </button>
              ) : null}
            </>
          )}
        </div>
      </div>
      </section>
      {editingNode && nodeDraft ? (
        <aside
          aria-labelledby="memory-editor-title"
          className="flex min-h-0 min-w-0 flex-[0_0_50%] flex-col overflow-hidden bg-[var(--bg)]"
        >
          <header className="flex shrink-0 items-center justify-between gap-3 border-b border-border px-3 py-2.5">
            <h2
              id="memory-editor-title"
              className="min-w-0 truncate text-[14px] font-medium tracking-normal normal-case text-muted-foreground"
            >
              {nodeTypeLabel(editingNode)}
            </h2>
            <button
              type="button"
              aria-label="Close entity editor"
              onClick={closeNodeEditor}
              className="inline-flex size-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-black/[0.08] hover:text-foreground"
            >
              <X className="size-4" aria-hidden="true" />
            </button>
          </header>
          <NodeEditorForm
            draft={nodeDraft}
            onDraftChange={setNodeDraft}
            busy={nodeBusy}
            status={nodeStatus}
            dirty={nodeDirty}
            onSave={saveNode}
            onDiscard={discardNode}
            onDelete={deleteNode}
          />
        </aside>
      ) : editingEdge && edgeDraft ? (
        <aside
          aria-labelledby="memory-editor-title"
          className="flex min-h-0 min-w-0 flex-[0_0_50%] flex-col overflow-hidden bg-[var(--bg)]"
        >
          <header className="flex shrink-0 items-center justify-between gap-3 border-b border-border px-3 py-2.5">
            <h2
              id="memory-editor-title"
              className="min-w-0 truncate text-[14px] font-medium tracking-normal normal-case text-muted-foreground"
            >
              {humanizeRelation(editingEdge.name)}
            </h2>
            <button
              type="button"
              aria-label="Close relationship editor"
              onClick={closeEdgeEditor}
              className="inline-flex size-8 shrink-0 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-black/[0.08] hover:text-foreground"
            >
              <X className="size-4" aria-hidden="true" />
            </button>
          </header>
          <EdgeEditorForm
            sourceName={editingEdgeSource}
            targetName={editingEdgeTarget}
            draft={edgeDraft}
            onDraftChange={setEdgeDraft}
            edgeTypes={schema?.edge_types || []}
            busy={edgeBusy}
            status={edgeStatus}
            dirty={edgeDirty}
            onSave={saveEdge}
            onDiscard={discardEdge}
            onDelete={deleteEdge}
          />
        </aside>
      ) : null}
      </div>
    </div>
  );
}

export default MemoryDirectory;
