/** Dedicated auth routes. The page underneath is carried in `next`. */

export const AUTH_LOGIN_PATH = "/auth/login";
export const AUTH_SIGN_UP_PATH = "/auth/sign-up";

const FALLBACK = "/desk";

/** Same-app relative path only. Anything else falls back to the desk. */
export function safeNextPath(value: string | null | undefined): string {
  if (!value) return FALLBACK;
  const path = value.trim();
  if (!path.startsWith("/") || path.startsWith("//") || path.includes("\\")) {
    return FALLBACK;
  }
  if (path.includes("://")) return FALLBACK;
  let url: URL;
  try {
    url = new URL(path, "http://local");
  } catch {
    return FALLBACK;
  }
  if (url.origin !== "http://local") return FALLBACK;
  const next = `${url.pathname}${url.search}${url.hash}`;
  if (!next.startsWith("/") || next.startsWith("//") || next.startsWith("/auth")) {
    return FALLBACK;
  }
  return next;
}

/**
 * Where "Continue as guest" lands: the page underneath, except Agents and
 * Settings. Both stay locked until sign-in, so returning a guest there is a
 * dead end (Settings would send them straight back to sign-in).
 */
export function guestPath(next: string | null | undefined): string {
  const path = safeNextPath(next);
  if (/^\/mobile(?:[/?#]|$)/.test(path)) return "/mobile?guest=1";
  return /^\/(?:agents|settings)(?:[/?#]|$)/.test(path) ? FALLBACK : path;
}

export function authHref(
  view: "signin" | "signup",
  next: string | null | undefined,
  reason = "",
): string {
  const base = view === "signin" ? AUTH_LOGIN_PATH : AUTH_SIGN_UP_PATH;
  const qs = new URLSearchParams();
  qs.set("next", safeNextPath(next));
  const note = reason.trim().slice(0, 240);
  if (note) qs.set("reason", note);
  return `${base}?${qs}`;
}

/** Where to return after auth. On an auth URL, keep the `next` already in the query. */
export function returnPathFromLocation(): string {
  if (typeof window === "undefined") return FALLBACK;
  const path = window.location.pathname;
  if (path.startsWith("/auth")) {
    return safeNextPath(new URLSearchParams(window.location.search).get("next"));
  }
  return safeNextPath(`${path}${window.location.search}${window.location.hash}`);
}
