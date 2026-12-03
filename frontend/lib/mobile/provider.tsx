"use client";

import { createContext, useContext, type ReactNode } from "react";
import { mockSource } from "./mock/source";
import { liveSource } from "./liveSource";
import type { MobileDataSource } from "./source";

const MobileDataContext = createContext<MobileDataSource | null>(null);

export function MobileDataProvider({ children }: { children: ReactNode }) {
  const source = process.env.NEXT_PUBLIC_MOBILE_DATA === "live" ? liveSource() : mockSource;
  return <MobileDataContext.Provider value={source}>{children}</MobileDataContext.Provider>;
}

export function useMobileDataSource() {
  const source = useContext(MobileDataContext);
  if (!source) throw new Error("MobileDataProvider is missing");
  return source;
}
