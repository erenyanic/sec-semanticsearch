import { afterEach, describe, expect, it, vi } from "vitest";

import * as api from "../api";

describe("the API client", () => {
  afterEach(() => vi.restoreAllMocks());

  it("[D52][security] sends no credential of its own, and admin calls straight to the API", async () => {
    const sent: { method: string; url: string }[] = [];
    const headers: string[] = [];
    const prototype = XMLHttpRequest.prototype;
    vi.spyOn(prototype, "open").mockImplementation((method: string, url: string | URL) => {
      sent.push({ method, url: String(url) });
    });
    vi.spyOn(prototype, "setRequestHeader").mockImplementation((name) => {
      headers.push(name.toLowerCase());
    });
    vi.spyOn(prototype, "send").mockImplementation(function (this: XMLHttpRequest) {
      for (const [key, value] of Object.entries({ status: 200, readyState: 4, responseText: "{}" })) {
        Object.defineProperty(this, key, { value, configurable: true });
      }
      this.dispatchEvent(new Event("loadend"));
    });

    await api.clearAllFilings();
    await api.deleteFiling("0000320193-24-000001");
    await api.getStatus();
    await api.getTasks();

    expect(sent).toEqual([
      { method: "DELETE", url: "/api/filings/?confirm=true" },
      { method: "DELETE", url: "/api/filings/0000320193-24-000001" },
      { method: "GET", url: "/api/status/" },
      { method: "GET", url: "/api/ingest/tasks" },
    ]);
    expect(headers.length).toBeGreaterThan(0);
    expect(headers.filter((name) => !["accept", "content-type"].includes(name))).toEqual([]);
  });
});
