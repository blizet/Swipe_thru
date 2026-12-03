"use client";

import { createContext, useContext } from "react";
import type { LiveSourceItem } from "@/components/chat/LiveSourcesPanel";

export type EvidenceDetailSelection = {
  tool: string;
  label: string;
  item: LiveSourceItem;
  title: string;
  href: string | null;
};

export type BrainstormEvidenceDetailController = {
  openEvidence: (selection: EvidenceDetailSelection) => void;
};

export const BrainstormEvidenceDetailContext =
  createContext<BrainstormEvidenceDetailController | null>(null);

export function useBrainstormEvidenceDetail(): BrainstormEvidenceDetailController | null {
  return useContext(BrainstormEvidenceDetailContext);
}
