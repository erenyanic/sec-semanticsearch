import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Standalone output bundles only the necessary node_modules into
  // .next/standalone — required for the Docker multi-stage build.
  // The standalone server.js replaces `next start` in production.
  output: "standalone",

  // Without this, Next.js removes `next-router-prefetch` from the request
  // before `src/proxy.ts` sees it, and the proxy could not tell a prefetch
  // from a page. The proxy reads no URL, which is what else this changes.
  skipProxyUrlNormalize: true,

  // Proxy API and WebSocket requests to the FastAPI backend during
  // development.  In production the frontend is either served by FastAPI
  // itself or placed behind a reverse proxy — so these rewrites are
  // dev-only.
  async rewrites() {
    return [
      {
        // REST API calls: /api/* → FastAPI
        source: "/api/:path*",
        destination: "http://localhost:8000/api/:path*",
      },
      {
        // WebSocket connections: /ws/* → FastAPI
        source: "/ws/:path*",
        destination: "http://localhost:8000/ws/:path*",
      },
    ];
  },
};

export default nextConfig;