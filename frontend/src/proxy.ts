import { NextResponse, type NextRequest } from "next/server";

import { buildContentSecurityPolicy, generateNonce } from "@/lib/csp";

/**
 * Per-request CSP nonce for HTML pages (see `lib/csp.ts`).
 *
 * The nonce travels to the renderer in the request's
 * `Content-Security-Policy` header (Next.js reads it from there and tags
 * its own scripts) and in `x-nonce` for the layout's inline theme script;
 * the browser gets the same policy on the response.
 *
 * A prefetch's payload is used by a page that already has a nonce, so it
 * gets neither; the proxy only removes both headers if the client sent them,
 * or the renderer would take them for its own.
 */
export function proxy(request: NextRequest): NextResponse {
  const requestHeaders = new Headers(request.headers);
  if (isPrefetch(request)) {
    requestHeaders.delete("x-nonce");
    requestHeaders.delete("Content-Security-Policy");
    return NextResponse.next({ request: { headers: requestHeaders } });
  }

  const nonce = generateNonce();
  const policy = buildContentSecurityPolicy(nonce, process.env.NODE_ENV === "development");
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("Content-Security-Policy", policy);

  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", policy);
  return response;
}

/**
 * Only the router's own prefetch, which asks for data. A browser that
 * prefetches a whole page (`Purpose`, `Sec-Purpose`) may show it later, so
 * that page needs its policy.
 *
 * Next.js hides `next-router-prefetch` from the proxy unless
 * `skipProxyUrlNormalize` is set in `next.config.ts`.
 */
function isPrefetch(request: NextRequest): boolean {
  return request.headers.has("next-router-prefetch");
}

export const config = {
  // Pages only: not API routes, build assets or the favicon.
  matcher: ["/((?!api|_next/static|_next/image|favicon.ico).*)"],
};
