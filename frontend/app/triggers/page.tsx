"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect } from "react";
import { AgentsLibrary } from "@/components/desktop/agents/AgentsLibrary";

function TriggersPageInner() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const initialSelectedTriggerId = searchParams.get("id");
  const initialCreating = searchParams.get("new") === "1";

  useEffect(() => {
    if (searchParams.get("new") !== "1") return;
    const id = searchParams.get("id");
    router.replace(id ? `/triggers?id=${encodeURIComponent(id)}` : "/triggers");
  }, [router, searchParams]);

  return (
    <AgentsLibrary
      kind="triggers"
      initialSelectedTriggerId={initialSelectedTriggerId}
      initialCreating={initialCreating}
    />
  );
}

export default function TriggersPage() {
  return (
    <Suspense
      fallback={
        <p className="px-4 py-10 text-sm text-muted-foreground">Loading…</p>
      }
    >
      <TriggersPageInner />
    </Suspense>
  );
}
