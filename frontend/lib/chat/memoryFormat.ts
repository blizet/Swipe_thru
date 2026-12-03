/**
 * Tiny display-formatting helpers shared by the Desk Overview panel and its
 * memory editing directory, so the two stay visually consistent without
 * duplicating string logic.
 */

import type { GraphNode } from "@/lib/types";

type NodeWithLabel = GraphNode & { label?: string };

/** Backend sometimes sends a singular `label`, sometimes only `labels[]`. */
export function nodeTypeLabel(node: GraphNode): string {
  const withLabel = node as NodeWithLabel;
  return withLabel.label || node.labels?.[0] || "Entity";
}

export function humanizeRelation(name: string | undefined): string {
  const raw = String(name || "").trim();
  if (!raw) return "Related";
  return raw
    .toLowerCase()
    .split("_")
    .filter(Boolean)
    .map((w) => w[0].toUpperCase() + w.slice(1))
    .join(" ");
}
