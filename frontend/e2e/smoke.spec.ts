/**
 * The end-to-end smoke test on the Compose stack (D34, D129).
 *
 * It grows with the build steps: ingest of a local sample filing at step 4,
 * live progress at step 6. `E2E_ENROLMENT_LINK` is the link that the server
 * command `create-first-admin` printed.
 */

import { expect, test } from "@playwright/test";
import type {
  GPUStatusResponse,
  SearchRequest,
  SearchResponseWire,
  StatusResponse,
} from "../src/lib/types";

const USERNAME = "e2e-admin";
const PASSWORD = "end to end passphrase";
const EDGAR_NAME = "End to End Test";
const EDGAR_EMAIL = "e2e@example.com";

test("[D34][D129] the first admin enrols, signs in, sets an EDGAR identity, searches an empty store and signs out", async ({
  page,
}) => {
  const link = process.env.E2E_ENROLMENT_LINK;
  if (!link) throw new Error("E2E_ENROLMENT_LINK is not set");
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    // The browser reports a refused request as an error; being asked who is
    // signed in before anyone is, is the one expected.
    const { pathname } = new URL(message.location().url || "about:blank");
    if (pathname === "/api/auth/session" && message.text().includes("401")) return;
    pageErrors.push(message.text());
  });

  // Until the first admin has a password there is only the setup notice.
  await page.goto("/search");
  await expect(page.getByRole("heading", { name: "Set up this installation" })).toBeVisible();
  const refused = await page.request.get("/api/filings/");
  expect(refused.status()).toBe(401);
  // Through nginx: the one error envelope (D27), and each header once (D14).
  expect(await refused.json()).toEqual({
    error: "setup_required",
    message: expect.any(String),
    details: null,
    hint: expect.any(String),
  });
  const names = refused.headersArray().map(({ name }) => name.toLowerCase());
  for (const name of ["content-security-policy", "x-content-type-options", "x-frame-options"]) {
    expect(names.filter((sent) => sent === name), name).toHaveLength(1);
  }

  await page.goto(link);
  await page.getByLabel("New password").fill(PASSWORD);
  await page.getByLabel("Repeat the password").fill(PASSWORD);
  await page.getByRole("button", { name: "Set password" }).click();
  await expect(page.getByText(USERNAME)).toBeVisible();
  await page.getByRole("link", { name: "Go to sign-in" }).click();
  await page.getByLabel("Username").fill(USERNAME);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("button", { name: `Sign out ${USERNAME}` })).toBeVisible();

  // Over plain HTTP the browser keeps the `Secure` cookie on localhost (D132).
  const cookies = await page.context().cookies();
  const session = cookies.find((cookie) => cookie.name === "sec_search_session");
  expect(session).toMatchObject({ secure: true, httpOnly: true, sameSite: "Strict" });

  // An ingest needs an EDGAR identity on the profile (D68). The server stores
  // it encrypted; the browser keeps none of it.
  await page.goto("/ingest");
  await page.getByRole("link", { name: "Set your EDGAR identity" }).click();
  await page.getByLabel("Full name").fill(EDGAR_NAME);
  await page.getByLabel("Email address").fill(EDGAR_EMAIL);
  await page.getByRole("button", { name: "Save identity" }).click();
  await expect(page.getByText("EDGAR identity saved.")).toBeVisible();
  await page.goto("/ingest");
  await expect(page.getByRole("button", { name: "Start Ingestion" })).toBeVisible();
  await page.goto("/account");
  await expect(page.getByLabel("Full name")).toHaveValue(EDGAR_NAME);
  const kept = await page.evaluate(() => JSON.stringify([{ ...localStorage }, { ...sessionStorage }]));
  expect(kept).not.toContain(EDGAR_NAME);
  expect(kept).not.toContain(EDGAR_EMAIL);

  const statusCall = page.waitForResponse(
    // Not the dashboard's, which may still be under way after the sign-in.
    (response) =>
      new URL(response.url()).pathname === "/api/status/" &&
      response.request().headers()["referer"]?.endsWith("/search") === true,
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

  await page.getByRole("button", { name: `Sign out ${USERNAME}` }).click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  expect((await page.context().cookies()).map((cookie) => cookie.name)).not.toContain(
    "sec_search_session",
  );
  // The kept token opens nothing: the session is gone on the server too.
  const replay = await page.request.get("/api/filings/", {
    headers: { Cookie: `sec_search_session=${session!.value}` },
  });
  expect(replay.status()).toBe(401);

  expect(pageErrors).toEqual([]);
});
