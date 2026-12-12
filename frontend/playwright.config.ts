import { defineConfig } from "@playwright/test";

/**
 * End-to-end tests against the running Compose stack (D34, D129); see
 * `docker-compose.e2e.yml`. Never retried: a test that passes only on the
 * second try is a failure.
 */
export default defineConfig({
  testDir: "./e2e",
  forbidOnly: true,
  retries: 0,
  workers: 1,
  reporter: "list",
  // The first search loads the embedding model on the CPU.
  timeout: 180_000,
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://localhost:8080",
  },
});
