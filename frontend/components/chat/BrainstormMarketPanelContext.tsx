"use client";

import { createContext, useContext } from "react";

/**
 * Desk Brainstorm owns a right column that matches Explore's docked market
 * panel. ChatApp portals the detail into `host` and tells the workspace when
 * that column should be on screen.
 */
export type BrainstormMarketPanelController = {
  host: HTMLElement | null;
  setOpen: (open: boolean) => void;
};

export const BrainstormMarketPanelContext =
  createContext<BrainstormMarketPanelController | null>(null);

export function useBrainstormMarketPanel(): BrainstormMarketPanelController | null {
  return useContext(BrainstormMarketPanelContext);
}
