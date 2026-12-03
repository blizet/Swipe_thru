import path from "node:path";
import { fileURLToPath } from "node:url";
import type { NextConfig } from "next";

// Prefer 127.0.0.1 over localhost to avoid IPv6 (::1) connection refused
// when uvicorn is bound to IPv4 only.
const API_PROXY_TARGET =
  process.env.API_PROXY_TARGET || "http://127.0.0.1:5000";

const frontendRoot = path.dirname(fileURLToPath(import.meta.url));

const nextConfig: NextConfig = {
  // Parent repo lockfile otherwise makes Turbopack treat the monorepo root
  // as [project], which breaks the agents page client manifest locally.
  turbopack: {
    root: frontendRoot,
  },
  // Hide the Next.js "N" dev badge (still shows on compile/runtime errors).
  devIndicators: false,
  experimental: {
    // The /api rewrite gives up after 30s by default. A blocking chat turn
    // (Shape) can run longer, and the server finishes it anyway: the memory
    // is saved but the reply is dropped as a 500, so a resend saves it twice.
    // Match the server's LLM_REQUEST_TIMEOUT_S.
    proxyTimeout: 120_000,
  },
  async redirects() {
    return [
      { source: "/explore", destination: "/desk", permanent: false },
      { source: "/markets", destination: "/desk", permanent: false },
      {
        source: "/library",
        has: [{ type: "query", key: "kind", value: "triggers" }],
        destination: "/triggers",
        permanent: false,
      },
      {
        source: "/library",
        has: [{ type: "query", key: "kind", value: "strategies" }],
        destination: "/triggers",
        permanent: false,
      },
    ];
  },
  async rewrites() {
    return [
      {
        source: "/api/:path*",
        destination: `${API_PROXY_TARGET}/api/:path*`,
      },
      {
        source: "/ws/:path*",
        destination: `${API_PROXY_TARGET}/ws/:path*`,
      },
      {
        source: "/images/:path*",
        destination: `${API_PROXY_TARGET}/images/:path*`,
      },
    ];
  },
};

export default nextConfig;
