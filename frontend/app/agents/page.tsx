"use client";

import { Suspense } from "react";
import { AgentsConsole } from "@/components/desktop/agents/AgentsConsole";

export default function AgentsPage() {
  return (
    <Suspense fallback={null}>
      <AgentsConsole />
    </Suspense>
  );
}
