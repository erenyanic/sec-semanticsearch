// @vitest-environment node
/**
 * The proxy gives every page request its own CSP nonce, hands it to the
 * renderer, and runs only for pages.
 */
import { describe, expect, it } from "vitest";
import { NextRequest } from "next/server";
import { unstable_doesMiddlewareMatch } from "next/experimental/testing/server";

import nextConfig from "../../next.config";
import { config, proxy } from "../proxy";

function nonceOf(policy: string | null): string {
  const match = policy?.match(/'nonce-([^']+)'/);
  expect(match).not.toBeNull();
  return match![1];
}

describe("proxy", () => {
  it("[security] sends the policy with the page and the same nonce to the renderer", () => {
    const response = proxy(new NextRequest("http://localhost/search"));
    const policy = response.headers.get("content-security-policy");
    const nonce = nonceOf(policy);

    // NextResponse.next({ request }) forwards overridden request headers
    // as x-middleware-request-* on the response.
    expect(response.headers.get("x-middleware-request-x-nonce")).toBe(nonce);
    expect(response.headers.get("x-middleware-request-content-security-policy")).toBe(policy);
  });

  it("[security] uses a new nonce for every request", () => {
    const nonces = new Set(
      Array.from({ length: 20 }, () =>
        nonceOf(proxy(new NextRequest("http://localhost/")).headers.get("content-security-policy")),
      ),
    );
    expect(nonces.size).toBe(20);
  });

  it("[security] ignores a nonce the client sends", () => {
    const response = proxy(
      new NextRequest("http://localhost/", { headers: { "x-nonce": "attacker" } }),
    );
    expect(response.headers.get("x-middleware-request-x-nonce")).not.toBe("attacker");
    expect(response.headers.get("content-security-policy")).not.toContain("attacker");
  });

  it.each([
    ["next-router-prefetch", "1"],
    ["next-router-prefetch", "2"],
  ])("[D14][security] removes a client's nonce and policy on a prefetch (%s: %s)", (name, value) => {
    const response = proxy(
      new NextRequest("http://localhost/search", {
        headers: {
          [name]: value,
          "x-nonce": "attacker",
          "content-security-policy": "script-src 'nonce-attacker'",
          accept: "*/*",
        },
      }),
    );
    // The headers the renderer gets; a header missing from the list is removed.
    const kept = response.headers.get("x-middleware-override-headers")!.split(",");
    expect(kept.sort()).toEqual(["accept", name].sort());
    // No nonce and no policy of its own either.
    expect(response.headers.get("content-security-policy")).toBeNull();
    expect(JSON.stringify([...response.headers])).not.toContain("nonce-");
  });

  it.each(["purpose", "sec-purpose"])("[D14][security] gives a page the browser prefetches (%s) its policy", (name) => {
    const response = proxy(
      new NextRequest("http://localhost/search", {
        headers: { [name]: "prefetch", "x-nonce": "attacker" },
      }),
    );
    const nonce = nonceOf(response.headers.get("content-security-policy"));
    expect(nonce).not.toBe("attacker");
    expect(response.headers.get("x-middleware-request-x-nonce")).toBe(nonce);
  });

  it("[D14][security] is allowed to see that a request is a prefetch", () => {
    // Next.js removes `next-router-prefetch` before the proxy runs otherwise.
    expect(nextConfig.skipProxyUrlNormalize).toBe(true);
  });
});

describe("proxy matcher", () => {
  const matches = (url: string, headers: Record<string, string> = {}) =>
    unstable_doesMiddlewareMatch({ config, url, headers });

  it.each(["/", "/search", "/ingest", "/filings", "/admin"])("[security] runs for page %s", (path) => {
    expect(matches(path)).toBe(true);
  });

  it.each([
    "/api/admin/session",
    "/api/search",
    "/_next/static/chunks/main.js",
    "/_next/image?url=x",
    "/favicon.ico",
  ])("[security] skips %s", (path) => {
    expect(matches(path)).toBe(false);
  });

  it("[security] runs for prefetches", () => {
    expect(matches("/search", { "next-router-prefetch": "1" })).toBe(true);
    expect(matches("/search", { purpose: "prefetch" })).toBe(true);
  });
});

describe("Next.js without nginx (development)", () => {
  it("[D27] keeps the slash the API's addresses end in", async () => {
    // Otherwise the API redirects the browser to its own port.
    expect(nextConfig.skipTrailingSlashRedirect).toBe(true);
    const rewrites = await nextConfig.rewrites!();
    expect((rewrites as { source: string; destination: string }[])[0]).toEqual({
      source: "/api/:path*/",
      destination: "http://localhost:8000/api/:path*/",
    });
  });
});
