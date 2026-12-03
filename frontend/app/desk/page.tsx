"use client";

import { Suspense } from "react";
import dynamic from "next/dynamic";
import { ChatWorkspace } from "@/components/desktop/ChatWorkspace";
import { ChatPageLoading } from "@/components/chat/ChatPageLoading";

const ChatApp = dynamic(
  () => import("@/components/chat/ChatApp").then((module) => module.ChatApp),
  { ssr: false, loading: () => <ChatPageLoading embedded /> },
);

export default function ChatPage() {
  return (
    <Suspense fallback={<ChatPageLoading />}>
      <ChatWorkspace brainstormEvidencePanel hideMemoryPane>
        <ChatApp />
      </ChatWorkspace>
    </Suspense>
  );
}
