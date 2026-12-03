"use client";

import { ArrowLeft, ExternalLink } from "lucide-react";
import type { EvidenceDetailSelection } from "@/components/chat/BrainstormEvidenceDetailContext";

function detailText(selection: EvidenceDetailSelection): string {
  const { item, title } = selection;
  const candidates = [item.detail_text, item.text, item.summary, item.title];
  for (const candidate of candidates) {
    const value = String(candidate || "").trim();
    if (value) return value;
  }
  return title;
}

function detailMeta(selection: EvidenceDetailSelection): string[] {
  const { item, label } = selection;
  const score =
    item.score != null && item.score !== ""
      ? `Impact ${item.score}${item.grade ? ` ${item.grade}` : ""}`
      : "";
  return [
    label,
    String(item.source || item.user || ""),
    String(item.engine || ""),
    score,
    String(item.signal || ""),
    String(item.created_at || item.retrieved_at || ""),
  ].filter(Boolean);
}

export function EvidenceDetailPanel({
  selection,
  onBack,
}: {
  selection: EvidenceDetailSelection;
  onBack: () => void;
}) {
  const meta = detailMeta(selection);
  const body = detailText(selection);

  return (
    <section className="evidence-detail-panel" aria-label="Evidence detail">
      <header className="evidence-detail-panel__header">
        <button
          type="button"
          className="evidence-detail-panel__back"
          onClick={onBack}
        >
          <ArrowLeft className="size-4" aria-hidden="true" />
          Back
        </button>
        <span className="evidence-detail-panel__eyebrow">Research detail</span>
      </header>

      <div className="evidence-detail-panel__content">
        <h2>{selection.title}</h2>
        {meta.length ? (
          <p className="evidence-detail-panel__meta">{meta.join(" · ")}</p>
        ) : null}
        <p className="evidence-detail-panel__body">{body}</p>
      </div>

      {selection.href ? (
        <footer className="evidence-detail-panel__footer">
          <a
            href={selection.href}
            target="_blank"
            rel="noopener noreferrer"
            className="evidence-detail-panel__source-link"
          >
            Open original
            <ExternalLink className="size-3.5" aria-hidden="true" />
          </a>
        </footer>
      ) : null}
    </section>
  );
}
