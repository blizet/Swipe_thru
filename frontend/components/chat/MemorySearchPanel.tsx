"use client";

import { useId, useMemo, useState, type ReactNode } from "react";
import { ChevronDown } from "lucide-react";
import type {
  MemorySearch,
  MemorySearchEdge,
  MemorySearchNode,
} from "@/lib/types";

type MemorySearchPanelProps = {
  search: MemorySearch;
  /** "evidence": collapsible Brainstorm section. "inline": always open, for a tool-call detail. */
  variant?: "evidence" | "inline";
  onShowOnGraph?: (nodes: MemorySearchNode[]) => void;
};

/** True when a search ran: a query was sent or Zep returned hits. */
export function hasMemorySearch(
  search: MemorySearch | null | undefined,
): search is MemorySearch {
  if (!search || typeof search !== "object") return false;
  return Boolean(
    String(search.query || "").trim() ||
      search.edges?.length ||
      search.nodes?.length,
  );
}

/** Reader-facing heading for each edge type in app/graph/ontology.py. */
const KIND_TITLES: Record<string, string> = {
  STANCE: "Views",
  REQUIRES: "Conditions",
  INVALIDATES: "What would change a view",
  MONITORS: "Watching",
  INFLUENCES: "How things connect",
  CO_RELATES: "How things connect",
  DEFINES: "Definitions",
};
const OTHER_TITLE = "Other notes";

type Fact = { text: string; rank: number; kind: string; topics: Map<string, string> };
type FactGroup = { key: string; title: string; facts: Fact[] };
type Related = { name: string; summary: string };

function clean(value?: string): string {
  return String(value || "").trim();
}

function capitalize(value: string): string {
  return value ? value[0].toUpperCase() + value.slice(1) : value;
}

/** The trader's own node: Zep names it after the graph's user id, or "User". */
function isUserName(name: string): boolean {
  return /^user$/i.test(name) || /-orchestrator-graph-/.test(name) || name.startsWith("sb-");
}

/**
 * Turns Zep's ranked hits into a few readable groups:
 * facts about the same subject sit together under that subject's name,
 * the rest sit under what kind of note they are (a view, a watch, ...).
 * Groups keep Zep's order: the group holding the best-ranked fact comes first.
 */
function groupMemory(
  edges: MemorySearchEdge[],
  nodes: MemorySearchNode[],
): { groups: FactGroup[]; related: Related[]; factCount: number } {
  // STANCE and MONITORS always start at the user (ontology constraint).
  const userKeys = new Set<string>();
  for (const edge of edges) {
    const kind = clean(edge.name).toUpperCase();
    const source = clean(edge.source_name);
    if (source && (kind === "STANCE" || kind === "MONITORS")) userKeys.add(source.toLowerCase());
  }
  const isUser = (name: string) => isUserName(name) || userKeys.has(name.toLowerCase());

  // Zep stores one edge per entity pair, so one fact can come back several times.
  const facts: Fact[] = [];
  const byText = new Map<string, Fact>();
  edges.forEach((edge, index) => {
    const text = clean(edge.fact);
    if (!text) return;
    let fact = byText.get(text);
    if (!fact) {
      fact = { text, rank: index + 1, kind: clean(edge.name).toUpperCase(), topics: new Map() };
      byText.set(text, fact);
      facts.push(fact);
    }
    for (const name of [clean(edge.target_name), clean(edge.source_name)]) {
      if (name && !isUser(name) && !fact.topics.has(name.toLowerCase())) {
        fact.topics.set(name.toLowerCase(), name);
      }
    }
  });

  // A subject two or more facts share becomes its own group.
  const touching = new Map<string, Fact[]>();
  for (const fact of facts) {
    for (const key of fact.topics.keys()) {
      touching.set(key, [...(touching.get(key) || []), fact]);
    }
  }
  const subjects = [...touching.entries()]
    .filter(([, list]) => list.length > 1)
    .sort(([, a], [, b]) => b.length - a.length || a[0].rank - b[0].rank);

  const claimed = new Set<Fact>();
  const groups: FactGroup[] = [];
  for (const [key, list] of subjects) {
    const free = list.filter((fact) => !claimed.has(fact));
    if (free.length < 2) continue;
    free.forEach((fact) => claimed.add(fact));
    groups.push({ key: `topic:${key}`, title: capitalize(free[0].topics.get(key) || key), facts: free });
  }

  const byKind = new Map<string, FactGroup>();
  for (const fact of facts) {
    if (claimed.has(fact)) continue;
    const title = KIND_TITLES[fact.kind] || OTHER_TITLE;
    let group = byKind.get(title);
    if (!group) {
      group = { key: `kind:${title}`, title, facts: [] };
      byKind.set(title, group);
      groups.push(group);
    }
    group.facts.push(fact);
  }

  groups.sort((a, b) => a.facts[0].rank - b.facts[0].rank);

  // Entities that no fact mentions still say something through their summary.
  const mentioned = new Set(facts.flatMap((fact) => [...fact.topics.keys()]));
  const related: Related[] = [];
  for (const node of nodes) {
    const name = clean(node.name);
    const summary = clean(node.summary);
    if (!name || !summary || isUser(name) || mentioned.has(name.toLowerCase())) continue;
    mentioned.add(name.toLowerCase());
    related.push({ name, summary });
  }

  return { groups, related, factCount: facts.length };
}

function GroupBlock({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="min-w-0">
      <p className="text-[11.5px] font-semibold text-foreground/75">{title}</p>
      <ul className="mt-1 space-y-1.5">{children}</ul>
    </section>
  );
}

function Line({ children }: { children: ReactNode }) {
  return (
    <li className="flex gap-2 text-[12.5px] leading-relaxed text-foreground/90">
      <span aria-hidden="true" className="mt-[0.55em] size-1 shrink-0 rounded-full bg-foreground/35" />
      <span className="min-w-0 whitespace-pre-wrap break-words">{children}</span>
    </li>
  );
}

function SearchBody({
  search,
  onShowOnGraph,
}: {
  search: MemorySearch;
  onShowOnGraph?: (nodes: MemorySearchNode[]) => void;
}) {
  const edges = useMemo(() => search.edges || [], [search.edges]);
  const nodes = useMemo(
    () => (search.nodes || []).filter((n) => clean(n?.name)),
    [search.nodes],
  );
  const { groups, related } = useMemo(() => groupMemory(edges, nodes), [edges, nodes]);
  const graphNodes = useMemo(() => {
    // The graph highlight takes entities: the hits plus every fact's two ends.
    const seen = new Set(nodes.map((n) => n.name));
    const ends: MemorySearchNode[] = [];
    for (const edge of edges) {
      for (const name of [edge.source_name, edge.target_name]) {
        const value = clean(name);
        if (value && !seen.has(value)) {
          seen.add(value);
          ends.push({ name: value });
        }
      }
    }
    return [...nodes, ...ends];
  }, [nodes, edges]);

  const canShowOnGraph = Boolean(onShowOnGraph && graphNodes.length);

  return (
    <div className="space-y-3.5">
      {groups.length || related.length ? (
        <>
          {groups.map((group) => (
            <GroupBlock key={group.key} title={group.title}>
              {group.facts.map((fact) => (
                <Line key={fact.rank}>{fact.text}</Line>
              ))}
            </GroupBlock>
          ))}
          {related.length ? (
            <GroupBlock title="Related">
              {related.map((item) => (
                <Line key={item.name}>
                  <span className="font-medium">{item.name}</span>
                  {" — "}
                  {item.summary}
                </Line>
              ))}
            </GroupBlock>
          ) : null}
        </>
      ) : (
        <p className="text-xs text-muted-foreground">Nothing in memory matched this.</p>
      )}
      {canShowOnGraph ? (
        <button
          type="button"
          onClick={() => onShowOnGraph?.(graphNodes)}
          className="text-[11px] font-medium text-[var(--amber)] hover:underline"
        >
          Show on graph
        </button>
      ) : null}
    </div>
  );
}

function headerCount(facts: number, entities: number): string {
  if (facts) return facts === 1 ? "1 thing remembered" : `${facts} things remembered`;
  if (entities) return entities === 1 ? "1 related topic" : `${entities} related topics`;
  return "nothing found";
}

/** The trader's memory a reply or an agent actually read, as plain grouped sentences. */
export function MemorySearchPanel({
  search,
  variant = "evidence",
  onShowOnGraph,
}: MemorySearchPanelProps) {
  const bodyId = useId();
  const [expanded, setExpanded] = useState(false);
  const factCount = useMemo(
    () => new Set((search.edges || []).map((e) => clean(e.fact)).filter(Boolean)).size,
    [search.edges],
  );

  if (variant === "inline") {
    return <SearchBody search={search} onShowOnGraph={onShowOnGraph} />;
  }

  return (
    <div className="live-sources-wrap">
      <button
        type="button"
        className="live-sources__header"
        aria-expanded={expanded}
        aria-controls={bodyId}
        onClick={() => setExpanded((open) => !open)}
        title={expanded ? "Hide memory" : "Show memory"}
      >
        <span className="live-sources__title">Memory</span>
        <span className="min-w-0 flex-1 truncate text-right text-[11px] text-muted-foreground">
          {headerCount(factCount, search.nodes?.length ?? 0)}
        </span>
        <ChevronDown className="live-sources__chevron" aria-hidden="true" />
      </button>
      {expanded ? (
        <div id={bodyId} className="pb-1">
          <SearchBody search={search} onShowOnGraph={onShowOnGraph} />
        </div>
      ) : null}
    </div>
  );
}

export default MemorySearchPanel;
