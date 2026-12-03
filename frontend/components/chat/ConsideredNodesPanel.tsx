"use client";

export type ConsideredNode = {
  name: string;
  labels?: string[];
  summary?: string;
};

type ConsideredNodesPanelProps = {
  nodes: ConsideredNode[];
  selected?: boolean;
  onSelect?: (nodes: ConsideredNode[]) => void;
  onClear?: () => void;
};

export function ConsideredNodesPanel({
  nodes,
  selected = false,
  onSelect,
  onClear,
}: ConsideredNodesPanelProps) {
  const list = (nodes || []).filter((n) => String(n?.name || "").trim());
  if (!list.length) return null;

  return (
    <div className="considered-nodes-bar">
      <button
        type="button"
        className={`considered-nodes-toggle${
          selected ? " considered-nodes-toggle--active" : ""
        }`}
        aria-pressed={selected}
        onClick={() => {
          if (selected) onClear?.();
          else onSelect?.(list);
        }}
      >
        {selected ? "Clear selection" : "Show in memory"}
      </button>
    </div>
  );
}

export default ConsideredNodesPanel;
