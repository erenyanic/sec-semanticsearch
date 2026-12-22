// @vitest-environment node
/**
 * Until WI-2.8 deletes them, the admin handlers pass the browser's session
 * cookie on, and check the origin first: the API sees their request, not
 * the browser's.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

import { DELETE as clearAll } from "../filings/route";
import { POST as bulkDelete } from "../filings/bulk-delete/route";
import { DELETE as unload } from "../resources/gpu/route";

const HANDLERS = [
  ["clear-all", clearAll, "DELETE"],
  ["bulk delete", bulkDelete, "POST"],
  ["GPU unload", unload, "DELETE"],
] as const;

function request(method: string, origin: string | null): NextRequest {
  const headers = new Headers({
    host: "localhost:8080",
    cookie: "other=1; sec_search_session=the-token",
  });
  if (origin !== null) headers.set("origin", origin);
  return new NextRequest("http://localhost:8080/api/admin/x", { method, headers });
}

describe.each(HANDLERS)("%s", (_name, handler, method) => {
  const backend = vi.fn();

  beforeEach(() => {
    backend.mockResolvedValue(Response.json({}));
    vi.stubGlobal("fetch", backend);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    backend.mockReset();
  });

  it("[D2][security] passes only the session cookie on", async () => {
    await handler(request(method, "http://localhost:8080"));
    const headers = backend.mock.calls[0][1].headers as Headers;
    expect(headers.get("cookie")).toBe("sec_search_session=the-token");
  });

  it("[D2][security] refuses another origin, or none", async () => {
    for (const origin of ["http://evil.example", "http://localhost:3000", "null", null]) {
      const response = await handler(request(method, origin));
      expect(response.status, String(origin)).toBe(403);
    }
    expect(backend).not.toHaveBeenCalled();
  });
});
