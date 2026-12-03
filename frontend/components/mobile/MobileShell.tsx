"use client";

import Link from "next/link";
import Image from "next/image";
import { usePathname, useRouter } from "next/navigation";
import { Bell, Compass, Home, Layers3, UserRound } from "lucide-react";
import { useEffect, type ReactNode } from "react";
import { useAuth } from "@/lib/auth";
import { authHref } from "@/lib/auth-routes";
import tokens from "./tokens.module.css";
import styles from "./MobileShell.module.css";

const tabs = [
  { href: "/mobile", label: "Home", Icon: Home },
  { href: "/mobile/explore", label: "Explore", Icon: Compass },
  { href: "/mobile/baskets", label: "Baskets", Icon: Layers3 },
  { href: "/mobile/profile", label: "Profile", Icon: UserRound },
];

export function MobileShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const { ready, enabled, signedIn } = useAuth();
  useEffect(() => {
    if (!ready || !enabled || signedIn) return;
    if (new URLSearchParams(window.location.search).get("guest") === "1") return;
    router.replace(authHref("signin", `${window.location.pathname}${window.location.search}`, "Sign in to manage your settings."));
  }, [ready, enabled, signedIn, pathname, router]);
  const isProfile = pathname === "/mobile/profile" || pathname.startsWith("/mobile/u/");
  const isExplore = pathname === "/mobile/explore";
  return <div className={`${tokens.root} ${styles.shell} ${isProfile ? styles.profileShell : ""} ${isExplore ? styles.exploreShell : ""}`}>
    {!isProfile && <header className={styles.header}>
      <Link href="/mobile" className={styles.brand} aria-label="Conduence home"><Image src="/favicon-dark.png" width={24} height={24} alt="" aria-hidden="true" /><Image src="/images/mobile-wordmark.png" width={166} height={33} alt="Conduence" priority /></Link>
      <Link href="/mobile/notifications" className={styles.notification} aria-label="Notifications"><Bell size={21} /></Link>
    </header>}
    <main className={styles.content}>{children}</main>
    <nav className={styles.nav} aria-label="Main navigation">{tabs.map(({ href, label, Icon }) =>
      <Link key={href} href={href} aria-current={pathname === href ? "page" : undefined}><Icon size={20} />{label}</Link>)}</nav>
  </div>;
}
