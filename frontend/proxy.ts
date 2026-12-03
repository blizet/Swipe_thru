import { NextResponse, type NextRequest } from "next/server";

/** Read by the API in app/chat/guest_access.py (EDGE_SECRET_HEADER). */
const EDGE_HEADER = "x-conduence-edge";

/**
 * Marks guest requests as having come through this frontend.
 *
 * The API tells guests apart by address, which it reads from X-Forwarded-For.
 * Its host also answers the public, and a caller who reaches it directly can
 * write that header; this secret is how the API knows which ones to believe.
 * Whatever the browser sent in the header is always dropped.
 */
export function proxy(request: NextRequest) {
  const headers = new Headers(request.headers);
  headers.delete(EDGE_HEADER);
  const secret = process.env.GUEST_EDGE_SECRET;
  if (secret) headers.set(EDGE_HEADER, secret);
  return NextResponse.next({ request: { headers } });
}

export const config = {
  matcher: "/api/chat/brainstorm/guest/:path*",
};
