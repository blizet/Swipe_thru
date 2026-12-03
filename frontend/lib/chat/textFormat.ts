/**
 * Shared chat text formatting helpers (voice streaming + bubble display).
 */

export type AssistantProseBlock =
  | { type: "heading"; text: string }
  | { type: "paragraph"; text: string };

export type AssistantSection = {
  id: string;
  kind: "intro" | "section" | "outro";
  title?: string;
  teaser: string;
  detail: string;
};

/** Body cues must stay case-sensitive so "the obvious" does not split a title. */
const HEADING_BODY_START =
  /\s+(?=(?:You are|You care|You have|You prefer|You want|You think|You like|You track|Your |That |This |If |So your |So the |The ))/;

/**
 * Voice/LLM often emits "## Title Body..." inline with no newlines.
 * Turn those into real heading blocks the section parser can use.
 */
export function expandInlineThesisMarkers(text: string): string {
  let out = String(text || "");
  if (!out) return "";

  // Unwrap **## Title** / ##** forms
  out = out.replace(/\*\*\s*(#{1,3})\s*/g, "$1 ");
  out = out.replace(/(#{1,3})\s*\*\*/g, "$1 ");

  // Force a block boundary before heading markers that are mid-line.
  // Do not match a "#" that is already part of an existing "##" run.
  out = out.replace(/([^\n#])[ \t]*(#{1,3})(?![#])(?=\s+\S)/g, "$1\n\n$2");
  out = out.replace(/^[ \t]*(#{1,3})\s+/gm, "$1 ");

  // "## Title Body glued on same line" → title line + body paragraph.
  out = out
    .split("\n")
    .map((line) => {
      const match = line.match(/^(#{1,3})\s+(.+)$/);
      if (!match) return line;
      const hashes = match[1] || "##";
      const rest = (match[2] || "").trim();
      const { title, body } = splitHeadingFromBody(rest);
      if (!title) return line;
      if (!body) return `${hashes} ${title}`;
      return `${hashes} ${title}\n\n${body}`;
    })
    .join("\n");

  return out;
}

/**
 * Models often glue section labels mid-paragraph:
 *   "**Thesis:** … **Latest news:** … **Twitter discussion:** …"
 * Force a paragraph break before bold "Label:" markers that follow a sentence
 * end (or a citation close). Inline emphasis like "idea of **transmission
 * lag:** …" is left alone because it is not preceded by terminal punctuation.
 */
export function expandInlineSectionLabels(text: string): string {
  let out = String(text || "");
  if (!out) return "";

  // **Latest news:** / **Twitter discussion:**
  out = out.replace(
    /([.!?…]["'”’)\]]?)\s+(\*\*[^*:\n]{1,48}:\*\*)/g,
    "$1\n\n$2",
  );
  // **Latest news**: (colon outside the bold)
  out = out.replace(
    /([.!?…]["'”’)\]]?)\s+(\*\*[^*:\n]{1,48}\*\*:)/g,
    "$1\n\n$2",
  );
  // Bare labels the brainstorm tips commonly emit, even without bold.
  out = out.replace(
    /([.!?…]["'”’)\]]?)\s+((?:Latest news|Twitter discussion)\s*:)/gi,
    "$1\n\n$2",
  );

  return out;
}

function splitHeadingFromBody(rest: string): { title: string; body: string } {
  const trimmed = rest.trim();
  if (!trimmed) return { title: "", body: "" };

  const words = trimmed.split(/\s+/).filter(Boolean);
  const splitMatch = trimmed.match(
    /^(.{8,100}?)(?=\s+(?:You are|You care|You have|You prefer|You want|You think|You like|You track|Your |That |This |If |So your |So the ))/,
  );
  if (splitMatch?.[1] && trimmed.length > splitMatch[1].length + 6) {
    const title = splitMatch[1].trim();
    const titleWords = title.split(/\s+/).length;
    if (titleWords >= 3 && titleWords <= 14) {
      return { title, body: trimmed.slice(splitMatch[1].length).trim() };
    }
  }

  // Fallback when body is glued without a clean cue: first ≤10 words = title.
  if (words.length > 12) {
    return {
      title: words.slice(0, 10).join(" "),
      body: words.slice(10).join(" "),
    };
  }

  const loose = HEADING_BODY_START.exec(trimmed);
  if (loose && loose.index != null && loose.index >= 12) {
    return {
      title: trimmed.slice(0, loose.index).trim(),
      body: trimmed.slice(loose.index).trim(),
    };
  }

  return { title: trimmed, body: "" };
}

/**
 * Models often wrap whole paragraphs in **...**. Keep short emphasis only
 * (labels / short phrases); unwrap long runs and strip leftover markers.
 */
export function sanitizeExcessiveBold(text: string): string {
  let out = String(text || "");
  if (!out) return "";

  // Protect short bold spans, unwrap long ones to plain text.
  const kept: string[] = [];
  out = out.replace(/\*\*([^*\n]+)\*\*/g, (_match, inner: string) => {
    const trimmed = String(inner || "").trim();
    if (!trimmed) return "";
    const words = trimmed.split(/\s+/).filter(Boolean);
    if (words.length <= 8 && trimmed.length <= 72) {
      const token = `\uE000${kept.length}\uE001`;
      kept.push(`**${trimmed}**`);
      return token;
    }
    return trimmed;
  });

  // Unmatched ** left after nested/broken emphasis — never show raw markers.
  out = out.replace(/\*\*/g, "");
  out = out.replace(/\uE000(\d+)\uE001/g, (_m, idx: string) => {
    return kept[Number(idx)] || "";
  });
  return out;
}

/** Soft cleanup for display: keep words intact, fix punctuation spacing. */
export function normalizeAssistantDisplayText(
  text: string | undefined | null,
): string {
  let out = expandInlineThesisMarkers(String(text || ""));
  out = expandInlineSectionLabels(out);
  out = sanitizeExcessiveBold(out);
  if (!out) return "";
  // Preserve paragraph breaks; collapse other whitespace runs.
  out = out.replace(/[^\S\n]+/g, " ");
  out = out.replace(/ *\n */g, "\n");
  out = out.replace(/\n{3,}/g, "\n\n");
  // "thesis ," / "Musk 's" / "end ." → normal prose
  out = out.replace(/\s+([,.;:!?])/g, "$1");
  out = out.replace(/(\w)\s+(['’])(\w)/g, "$1$2$3");
  return out.trim();
}

function stripHeadingDecorators(line: string): string {
  return line
    .replace(/^#{1,6}\s+/, "")
    .replace(/^\*\*(.+)\*\*$/, "$1")
    .replace(/^Thesis:\s*/i, "")
    .replace(/^TITLE:\s*/i, "")
    .replace(/^#+\s*/, "")
    .trim();
}

function isThesisHeadingLine(block: string): boolean {
  if (!block || block.includes("\n")) return false;
  const raw = block.trim();
  if (/^#{1,3}\s+\S/.test(raw)) return true;
  if (/^\*\*.+\*\*$/.test(raw)) return true;
  if (/^Thesis:\s*\S/i.test(raw)) return true;
  if (/^TITLE:\s*\S/i.test(raw)) return true;

  const t = stripHeadingDecorators(raw);
  if (t.length < 8 || t.length > 88) return false;
  if (/[.!?]$/.test(t)) return false;
  const words = t.split(/\s+/).filter(Boolean);
  if (words.length < 2 || words.length > 14) return false;
  if (!/^[A-Z0-9]/.test(t)) return false;
  return true;
}

/**
 * Abbreviations and initials that end in a period without ending a sentence.
 * Tested against the last whitespace-delimited token before the period, so a
 * bare initial ("U.S", "J") is covered by the single-letter branch.
 */
const NON_TERMINAL_ABBREV =
  /(?:^|\s|\.)(?:[A-Za-z]|[A-Z][a-z]?|e\.g|i\.e|vs|etc|approx|est|no|fig|al|Mr|Mrs|Ms|Dr|Prof|Inc|Ltd|Co|Corp|St|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)$/;

/**
 * Split prose into sentences without ever losing a character.
 *
 * The previous implementation ran `.match(/[^.!?]+[.!?]+(?:\s|$)|[^.!?]+$/g)`,
 * which only returns the parts that matched — anything falling in a gap between
 * matches was silently dropped. A decimal did exactly that, because the digits
 * after the point are neither followed by whitespace nor at end of string, so
 * no alternative could match at that offset and the regex resynced further
 * along. "The market prices YES at 0.39. You believe YES is 0.68." came back as
 * ["39.", "68."] — the sentences were deleted down to their decimal tails. In a
 * prediction-market UI where essentially every reply quotes probabilities, that
 * was corrupting the main assistant render path.
 *
 * This version walks boundaries and slices between them, so the pieces always
 * concatenate back to the input. A boundary is terminal punctuation followed by
 * whitespace AND the start of something that looks like a new sentence, which
 * is what keeps "0.39" and "U.S. Treasury" intact.
 */
function splitSentences(text: string): string[] {
  const raw = text.replace(/\s+/g, " ").trim();
  if (!raw) return [];

  const out: string[] = [];
  const boundary = /([.!?]+)\s+(?=["'“‘([]?[A-Z0-9])/g;
  let start = 0;
  let match: RegExpExecArray | null;

  while ((match = boundary.exec(raw)) !== null) {
    const end = match.index + match[1].length;
    if (NON_TERMINAL_ABBREV.test(raw.slice(start, match.index))) continue;
    const piece = raw.slice(start, end).trim();
    if (piece) out.push(piece);
    start = boundary.lastIndex;
  }
  const tail = raw.slice(start).trim();
  if (tail) out.push(tail);

  return out.length ? out : [raw];
}

function firstSentence(text: string): string {
  return splitSentences(text)[0] || text.trim();
}

function restAfterFirstSentence(text: string): string {
  const sentences = splitSentences(text);
  if (sentences.length <= 1) return "";
  return sentences.slice(1).join(" ").trim();
}

const LIST_LINE_RE = /^\s*(?:\d+[.)]|[-•*])\s+\S/;

/** True once a block has enough list-item lines that flattening it to
 * sentences would destroy real list structure (numbered/bulleted steps). */
function hasListMarkers(text: string): boolean {
  const lines = text.split("\n").filter((l) => LIST_LINE_RE.test(l));
  return lines.length >= 2;
}

/** Prefer a scannable teaser; skip tiny openers like "Yes." */
function scannableTeaser(text: string): { teaser: string; detail: string } {
  if (hasListMarkers(text)) {
    const firstLine = text.split("\n").find((l) => l.trim())?.trim() || "";
    return { teaser: firstSentence(firstLine) || firstLine, detail: text.trim() };
  }

  const sentences = splitSentences(text);
  if (!sentences.length) return { teaser: "", detail: "" };
  if (sentences.length === 1) {
    return { teaser: sentences[0]!, detail: sentences[0]! };
  }

  let teaser = sentences[0]!;
  let used = 1;
  while (
    used < sentences.length &&
    (teaser.length < 90 || teaser.split(/\s+/).length < 8)
  ) {
    teaser = `${teaser} ${sentences[used]}`.trim();
    used += 1;
    if (teaser.length >= 180) break;
  }
  const detail = sentences.slice(used).join(" ").trim();
  return { teaser, detail: detail || teaser };
}

function capitalizeHeading(text: string): string {
  const t = text.trim();
  if (!t) return t;
  return t.charAt(0).toUpperCase() + t.slice(1);
}

/**
 * Split assistant prose into heading / paragraph blocks so thesis titles can
 * render above their detail instead of as one wall of text.
 */
export function parseAssistantProse(
  text: string | undefined | null,
): AssistantProseBlock[] {
  const normalized = normalizeAssistantDisplayText(text);
  if (!normalized) return [];

  // Split on blank lines and also on heading lines that start a chunk.
  const chunks = normalized
    .split(/\n{2,}/)
    .flatMap((chunk) => {
      const parts = chunk.split(/(?=^#{1,3}\s+)/m);
      return parts.map((p) => p.trim()).filter(Boolean);
    });
  const blocks: AssistantProseBlock[] = [];

  for (const chunk of chunks) {
    const block = chunk.trim();
    if (!block) continue;

    // Heading + body packed in one chunk (single newline after title).
    const lines = block.split("\n");
    if (lines.length >= 2 && isThesisHeadingLine(lines[0] || "")) {
      const heading = stripHeadingDecorators(lines[0] || "");
      const body = lines.slice(1).join("\n").trim();
      if (heading) blocks.push({ type: "heading", text: heading });
      if (body) blocks.push({ type: "paragraph", text: body });
      continue;
    }

    if (isThesisHeadingLine(block) || /^#{1,3}\s+\S/.test(block)) {
      // "## Title rest of body on one line" after expand should already be
      // split, but keep a final guard.
      const headingMatch = block.match(/^(#{1,3})\s+(.+)$/);
      if (headingMatch) {
        const { title, body } = splitHeadingFromBody(headingMatch[2] || "");
        if (title) blocks.push({ type: "heading", text: title });
        if (body) blocks.push({ type: "paragraph", text: body });
        continue;
      }
      const heading = stripHeadingDecorators(block);
      if (heading) blocks.push({ type: "heading", text: heading });
      continue;
    }

    blocks.push({ type: "paragraph", text: block });
  }

  return blocks;
}

function blocksToSections(blocks: AssistantProseBlock[]): AssistantSection[] {
  const sections: AssistantSection[] = [];
  let introParts: string[] = [];
  let current: { title: string; bodyParts: string[] } | null = null;
  let outroParts: string[] = [];
  let seenSection = false;

  const flushIntro = () => {
    if (!introParts.length) return;
    const text = introParts.join("\n\n").trim();
    introParts = [];
    if (!text) return;
    const { teaser, detail } = scannableTeaser(text);
    sections.push({
      id: `intro-${sections.length}`,
      kind: "intro",
      teaser,
      detail,
    });
  };

  const flushCurrent = () => {
    if (!current) return;
    const body = current.bodyParts.join("\n\n").trim();
    if (hasListMarkers(body)) {
      sections.push({
        id: `section-${sections.length}`,
        kind: "section",
        title: current.title,
        teaser: current.title,
        detail: body,
      });
      current = null;
      return;
    }
    const sentences = splitSentences(body);
    const teaser = sentences[0] || current.title;
    const detail = sentences.slice(1).join(" ").trim();
    sections.push({
      id: `section-${sections.length}`,
      kind: "section",
      title: current.title,
      teaser,
      detail: detail || body,
    });
    current = null;
  };

  for (const block of blocks) {
    if (block.type === "heading") {
      flushIntro();
      flushCurrent();
      seenSection = true;
      current = { title: block.text, bodyParts: [] };
      continue;
    }
    if (current) {
      current.bodyParts.push(block.text);
      continue;
    }
    if (seenSection) {
      outroParts.push(block.text);
    } else {
      introParts.push(block.text);
    }
  }

  flushIntro();
  flushCurrent();

  if (outroParts.length) {
    const text = outroParts.join("\n\n").trim();
    if (text) {
      const { teaser, detail } = scannableTeaser(text);
      sections.push({
        id: `outro-${sections.length}`,
        kind: "outro",
        teaser,
        detail,
      });
    }
  }

  return sections;
}

function titleFromSegment(body: string, index: number): string {
  const sentence = firstSentence(body);
  const words = sentence
    .replace(/^[.!?,\s]+/, "")
    .replace(/[.!?]+$/, "")
    .split(/\s+/)
    .filter(Boolean);
  if (words.length >= 3) {
    const short = words.slice(0, Math.min(8, words.length)).join(" ");
    const clipped =
      short.length > 72 ? `${short.slice(0, 69).trim()}…` : short;
    return capitalizeHeading(clipped);
  }
  return `Piece ${index + 1}`;
}

/**
 * Recover glanceable sections from a wall of text that uses First/Second
 * or numbered cues even when the model omitted ## headings.
 */
function splitEnumeratedWall(text: string): AssistantSection[] | null {
  const normalized = text.replace(/\s+/g, " ").trim();
  if (normalized.length < 220) return null;

  const pattern =
    /(?:^|[.!?]\s+)(?:(First|Second|Third|Fourth|Fifth)\b[:,]?|(\d+)\.)\s+/gi;
  const matches = [...normalized.matchAll(pattern)];
  if (matches.length < 2) return null;

  const cuts: number[] = [];
  for (const match of matches) {
    const absIndex = match.index || 0;
    // Start at the ordinal / number itself, not the preceding punctuation.
    const full = match[0] || "";
    const lead = full.match(/^[.!?]\s+/)?.[0]?.length || 0;
    cuts.push(absIndex + lead);
  }

  // Dedupe nearby cuts.
  const uniqueCuts = cuts.filter(
    (n, i, arr) => i === 0 || n - (arr[i - 1] || 0) > 24,
  );
  if (uniqueCuts.length < 2) return null;

  const sections: AssistantSection[] = [];
  const intro = normalized.slice(0, uniqueCuts[0]).trim();
  if (intro) {
    const { teaser, detail } = scannableTeaser(intro);
    sections.push({
      id: "intro-0",
      kind: "intro",
      teaser,
      detail,
    });
  }

  for (let i = 0; i < uniqueCuts.length; i += 1) {
    const start = uniqueCuts[i]!;
    const end =
      i + 1 < uniqueCuts.length ? uniqueCuts[i + 1]! : normalized.length;
    let body = normalized.slice(start, end).trim();
    body = body
      .replace(
        /^(?:First|Second|Third|Fourth|Fifth)\b[:,]?\s*/i,
        "",
      )
      .replace(/^\d+\.\s+/, "")
      .trim();
    if (!body) continue;

    // Keep a trailing next-step sentence as outro, not inside the last card.
    let outro = "";
    if (i === uniqueCuts.length - 1) {
      const sentences = splitSentences(body);
      const nextStepIdx = sentences.findIndex((s) =>
        /^(?:if you want|want me to|i can |shall i |should i )/i.test(s),
      );
      if (nextStepIdx > 0) {
        outro = sentences.slice(nextStepIdx).join(" ").trim();
        body = sentences.slice(0, nextStepIdx).join(" ").trim();
      }
    }

    const title = titleFromSegment(body, i);
    const teaser = firstSentence(body) || title;
    const detail = restAfterFirstSentence(body) || body;
    sections.push({
      id: `section-${i + 1}`,
      kind: "section",
      title,
      teaser,
      detail,
    });
    if (outro) {
      const parsed = scannableTeaser(outro);
      sections.push({
        id: `outro-${i + 1}`,
        kind: "outro",
        teaser: parsed.teaser,
        detail: parsed.detail,
      });
    }
  }

  return sections.filter((s) => s.kind === "section").length >= 2
    ? sections
    : null;
}

export type RichBlock =
  | { type: "paragraph"; text: string }
  | { type: "list"; ordered: boolean; items: string[] };

const LIST_ITEM_RE = /^(?:(\d+)[.)]|[-•*])\s+(.*)$/;

/**
 * Split a block of text into paragraph / list blocks, one line at a time, so
 * "1. foo\n2. bar" renders as an actual list instead of being flattened into
 * a sentence-wrapped paragraph.
 */
export function parseRichBlocks(text: string): RichBlock[] {
  const lines = String(text || "").split("\n");
  const blocks: RichBlock[] = [];
  let paraBuf: string[] = [];
  let listBuf: string[] = [];
  let listOrdered = false;

  const flushPara = () => {
    if (!paraBuf.length) return;
    const t = paraBuf.join(" ").trim();
    paraBuf = [];
    if (t) blocks.push({ type: "paragraph", text: t });
  };
  const flushList = () => {
    if (!listBuf.length) return;
    blocks.push({ type: "list", ordered: listOrdered, items: [...listBuf] });
    listBuf = [];
  };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      flushPara();
      // Models commonly insert blank lines between numbered items. Preserve
      // the current list until a paragraph or a differently typed list starts,
      // so `1.` does not restart at every visually separated item.
      continue;
    }
    const match = line.match(LIST_ITEM_RE);
    if (match) {
      flushPara();
      const ordered = Boolean(match[1]);
      if (listBuf.length && listOrdered !== ordered) flushList();
      listOrdered = ordered;
      listBuf.push((match[2] || "").trim());
    } else {
      flushList();
      paraBuf.push(line);
    }
  }
  flushPara();
  flushList();
  return blocks;
}

/** Turn a long wall of text into short paragraphs for ChatGPT-like scanning. */
export function paragraphizeProse(text: string, sentencesPerParagraph = 2): string[] {
  const sentences = splitSentences(text);
  if (!sentences.length) return [];
  if (sentences.length <= sentencesPerParagraph) return [sentences.join(" ")];

  const paragraphs: string[] = [];
  for (let i = 0; i < sentences.length; i += sentencesPerParagraph) {
    paragraphs.push(sentences.slice(i, i + sentencesPerParagraph).join(" "));
  }
  return paragraphs;
}

/**
 * Build glanceable assistant sections: titled cards when possible, otherwise
 * a single collapsible prose block for long walls of text.
 */
export function buildAssistantSections(
  text: string | undefined | null,
): AssistantSection[] {
  const normalized = normalizeAssistantDisplayText(text);
  if (!normalized) return [];

  const fromBlocks = blocksToSections(parseAssistantProse(normalized));
  const titled = fromBlocks.filter((s) => s.kind === "section" && s.title);
  if (titled.length >= 1) return fromBlocks;

  // No headings, but a real numbered/bulleted list — keep it intact rather
  // than routing through the sentence-flattening fallbacks below.
  if (hasListMarkers(normalized)) {
    const { teaser, detail } = scannableTeaser(normalized);
    return [{ id: "prose-0", kind: "intro", teaser, detail }];
  }

  // Explicit blank-line paragraphs (including section labels expanded above)
  // must beat sentence-chunking, which collapses newlines.
  const explicitParas = normalized
    .split(/\n\s*\n/)
    .map((p) => p.trim())
    .filter(Boolean);
  if (explicitParas.length >= 2) {
    return [
      {
        id: "prose-0",
        kind: "intro",
        teaser: explicitParas[0],
        detail: explicitParas.slice(1).join("\n\n"),
      },
    ];
  }

  const enumerated = splitEnumeratedWall(normalized);
  if (enumerated) return enumerated;

  const paragraphs = paragraphizeProse(normalized, 2);
  if (paragraphs.length <= 1) {
    return [
      {
        id: "prose-0",
        kind: "intro",
        teaser: firstSentence(normalized),
        detail: restAfterFirstSentence(normalized) || normalized,
      },
    ];
  }

  // Long unstructured answer: first paragraph as teaser, rest as detail.
  return [
    {
      id: "prose-0",
      kind: "intro",
      teaser: paragraphs[0] || normalized,
      detail: paragraphs.slice(1).join("\n\n") || paragraphs[0] || normalized,
    },
  ];
}

/**
 * Append raw LLM token deltas. Tokens already include any leading whitespace;
 * never insert an extra space between chunks or mid-word splits appear
 * ("Shar"+"pen"+"ed" → "Shar pen ed").
 *
 * Avoid `includes()` matching — short repeats like a second " the" are valid
 * and must not be dropped just because the word already appeared earlier.
 */
export function appendLlmTokenChunk(previous: string, incoming: string): string {
  const next = String(incoming ?? "");
  if (!next) return previous || "";
  const prev = previous || "";
  if (!prev) return next;
  if (next === prev) return prev;
  // Cumulative stream: growing snapshot of the full response so far.
  if (next.startsWith(prev)) return next;
  if (prev.startsWith(next)) return prev;

  // Partial tail retransmission — only for longer chunks so tiny tokens
  // like " the" / "ed" are never treated as overlap.
  const overlapMin = 8;
  if (next.length >= overlapMin) {
    const maxOverlap = Math.min(prev.length, next.length);
    for (let i = maxOverlap; i >= overlapMin; i -= 1) {
      if (prev.endsWith(next.slice(0, i))) {
        return `${prev}${next.slice(i)}`;
      }
    }
  }

  return `${prev}${next}`;
}
