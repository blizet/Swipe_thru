"use client";

import { Fragment, useMemo } from "react";
import {
  buildAssistantSections,
  parseRichBlocks,
  type AssistantSection,
} from "@/lib/chat/textFormat";
import {
  liveSourceHref,
  type LiveSourceGroup,
  type LiveSourceItem,
} from "@/components/chat/LiveSourcesPanel";
import type { EvidenceDetailSelection } from "@/components/chat/BrainstormEvidenceDetailContext";

type EvidenceById = Map<string, EvidenceDetailSelection>;

function evidenceTitle(item: LiveSourceItem, fallback: string): string {
  return String(item.title || item.summary || item.text || fallback).trim();
}

/** Render the safe inline Markdown emphasis allowed in assistant replies. */
function renderEmphasis(text: string, keyPrefix: string) {
  const parts = text.split(/(\*\*[^*\n]+\*\*|\*[^*\n]+\*)/g);
  if (parts.length === 1) return text;
  return parts.map((part, i) => {
    const bold = part.match(/^\*\*([^*\n]+)\*\*$/);
    if (bold) return <strong key={`${keyPrefix}-${i}`}>{bold[1]}</strong>;
    const italic = part.match(/^\*([^*\n]+)\*$/);
    if (italic) return <em key={`${keyPrefix}-${i}`}>{italic[1]}</em>;
    return <Fragment key={`${keyPrefix}-${i}`}>{part}</Fragment>;
  });
}

function CitedText({
  text,
  evidenceById,
}: {
  text: string;
  evidenceById: EvidenceById;
}) {
  const parts = text.split(/(\[\[source:[a-z_]+:\d+\|[\s\S]*?\]\])/g);
  return (
    <>
      {parts.map((part, index) => {
        const match = part.match(/^\[\[source:([a-z_]+:\d+)\|([\s\S]*?)\]\]$/);
        if (!match) {
          return <Fragment key={index}>{renderEmphasis(part, `t${index}`)}</Fragment>;
        }
        const [, evidenceId, claim] = match;
        const source = evidenceById.get(evidenceId);
        if (!source?.href) return <span key={index}>{claim}</span>;
        return (
          <a
            key={index}
            className="msg__evidence-link"
            href={source.href}
            target="_blank"
            rel="noopener noreferrer"
            title={source.href}
          >
            {claim}
          </a>
        );
      })}
    </>
  );
}

/** Renders paragraph / numbered-list / bulleted-list blocks, not just prose. */
function RichBlocks({
  text,
  evidenceById,
}: {
  text: string;
  evidenceById: EvidenceById;
}) {
  const blocks = useMemo(() => parseRichBlocks(text), [text]);

  return (
    <>
      {blocks.map((block, i) => {
        if (block.type === "list") {
          const ListTag = block.ordered ? "ol" : "ul";
          return (
            <ListTag
              key={i}
              className={`msg-list ${
                block.ordered ? "msg-list--ordered" : "msg-list--bullet"
              }`}
            >
              {block.items.map((item, j) => (
                <li key={j} className="msg-list__item">
                  <CitedText text={item} evidenceById={evidenceById} />
                </li>
              ))}
            </ListTag>
          );
        }
        return (
          <p key={i} className="msg__thesis-body">
            <CitedText text={block.text} evidenceById={evidenceById} />
          </p>
        );
      })}
    </>
  );
}

function SectionCard({
  section,
  evidenceById,
}: {
  section: AssistantSection;
  evidenceById: EvidenceById;
}) {
  const detail =
    section.detail && section.detail !== section.teaser ? section.detail : "";

  if (section.kind === "section" && section.title) {
    return (
      <article className="msg-section">
        <div className="msg-section__header">
          <span className="msg-section__title">{section.title}</span>
        </div>
        <p className="msg-section__teaser">
          <CitedText text={section.teaser} evidenceById={evidenceById} />
        </p>
        {detail ? (
          <div className="msg-section__detail">
            <RichBlocks text={detail} evidenceById={evidenceById} />
          </div>
        ) : null}
      </article>
    );
  }

  // Intro / outro / unstructured prose
  return (
    <div className="msg-prose-block">
      <p className="msg__thesis-body">
        <CitedText text={section.teaser} evidenceById={evidenceById} />
      </p>
      {detail ? (
        <RichBlocks text={detail} evidenceById={evidenceById} />
      ) : null}
    </div>
  );
}

/** Shape mode: plain paragraphs/lists, no bordered section cards. */
export function PlainAssistantText({ text }: { text: string }) {
  const evidenceById = useMemo(
    () => new Map<string, EvidenceDetailSelection>(),
    [],
  );
  if (!text) return null;
  // `--prose` is what supplies the inter-block gap and turns off pre-wrap.
  // Without it these paragraphs render flush against each other, because
  // .msg__thesis-body has margin:0 and relies on the parent's flex gap.
  return (
    <div className="msg__content msg__content--prose">
      <RichBlocks text={text} evidenceById={evidenceById} />
    </div>
  );
}

export function AssistantMessageContent({
  text,
  liveSources = [],
  streaming = false,
}: {
  text: string;
  liveSources?: LiveSourceGroup[];
  /** True while deltas are still arriving — appends a caret to the last block. */
  streaming?: boolean;
}) {
  // Streaming calls this on every delta. Section-building scans the whole
  // reply, so leaving it unmemoized re-parsed the full text dozens of times a
  // second and made long answers visibly stutter as they arrived.
  const sections = useMemo(() => buildAssistantSections(text), [text]);
  const evidenceById = useMemo(() => {
    const sourceMap: EvidenceById = new Map();
    for (const group of liveSources) {
      for (const item of group.items || []) {
        if (!item.evidence_id) continue;
        const href = liveSourceHref(item);
        if (!href) continue;
        sourceMap.set(item.evidence_id, {
          tool: group.tool || "source",
          label: group.label || group.tool || "Source",
          item,
          title: evidenceTitle(item, item.evidence_id),
          href,
        });
      }
    }
    return sourceMap;
  }, [liveSources]);
  if (!sections.length) return null;

  const hasCards = sections.some((s) => s.kind === "section" && s.title);

  return (
    <div
      className={`msg__content msg__content--prose${
        hasCards ? " msg__content--sections" : ""
      }${streaming ? " msg__content--streaming" : ""}`}
    >
      {sections.map((section) => (
        <SectionCard
          key={section.id}
          section={section}
          evidenceById={evidenceById}
        />
      ))}
    </div>
  );
}

export default AssistantMessageContent;
