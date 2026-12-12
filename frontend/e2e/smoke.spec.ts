/**
 * The end-to-end smoke test on the Compose stack (D34, D129).
 *
 * It grows with the build steps: sign-in and sign-out at step 2, ingest of
 * a local sample filing at step 4, live progress at step 6.
 */

import { expect, test } from "@playwright/test";
import type {
  GPUStatusResponse,
  SearchRequest,
  SearchResponseWire,
  StatusResponse,
} from "../src/lib/types";

test("[D34][D129] opens the app and runs one search on an empty store", async ({ page }) => {
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") pageErrors.push(message.text());
  });

  const statusCall = page.waitForResponse(
    (response) => new URL(response.url()).pathname === "/api/status/",
  );
  await page.goto("/search");

  const statusResponse = await statusCall;
  expect(statusResponse.status()).toBe(200);
  const status: StatusResponse = await statusResponse.json();
  expect(status.filing_count, "the stack must start with an empty store").toBe(0);
  // Rendered from the API's answer, so the page also hydrated.
  await expect(page.getByText("No filings to search")).toBeVisible();

  // With no filings the page offers no search box, so the search goes out
  // from the page itself: same origin, same CSP, through nginx.
  const request: SearchRequest = { query: "supply chain risk", top_k: 5 };
  const search = await page.evaluate(async (body) => {
    const response = await fetch("/api/search/", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return {
      status: response.status,
      cacheControl: response.headers.get("cache-control"),
      body: await response.json(),
    };
  }, request);

  expect(search.status, JSON.stringify(search.body)).toBe(200);
  // The whole body: an added field, such as an echo of the query, fails too.
  expect(search.body).toEqual({
    results: [],
    total_results: 0,
    search_time_ms: expect.any(Number),
  } satisfies Record<keyof SearchResponseWire, unknown>);
  expect(search.cacheControl).toBe("no-store");

  // The query went through the real model, on the CPU.
  const gpu = await page.request.get("/api/resources/gpu");
  const model: GPUStatusResponse = await gpu.json();
  expect(model.model_loaded).toBe(true);
  expect(model.device).toBe("cpu");

  expect(pageErrors).toEqual([]);
});
