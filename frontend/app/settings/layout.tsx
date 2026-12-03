"use client";

import { useEffect, type ReactNode } from "react";
import { usePathname, useRouter } from "next/navigation";
import { authHref } from "@/lib/auth-routes";
import { useAuth } from "@/lib/auth";

/**
 * Settings are account pages. A signed-out visitor is sent to sign-in and
 * returned to the settings page they asked for once they are in.
 */
export default function SettingsLayout({ children }: { children: ReactNode }) {
  const { ready, enabled, session } = useAuth();
  const router = useRouter();
  const pathname = usePathname() || "/settings";
  const mustSignIn = ready && enabled && !session;

  useEffect(() => {
    if (!mustSignIn) return;
    router.replace(authHref("signin", pathname, "Sign in to manage your settings."));
  }, [mustSignIn, pathname, router]);

  // Show nothing for the account UI while the redirect is on its way.
  if (mustSignIn) return null;
  return <>{children}</>;
}
