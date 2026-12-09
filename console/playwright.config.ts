import { defineConfig, devices } from "@playwright/test";

/** End-to-end tests run against a live console + gateway (the demo stack). Credentials come
 * from the environment only (E2E_*_TOKEN), never from files in the repository. */
export default defineConfig({
  testDir: "tests/e2e",
  fullyParallel: false,
  workers: 1,
  reporter: [["list"]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://127.0.0.1:3100",
    trace: "off",
    screenshot: "off",
    // The containerised stack serves HTTPS from Caddy's local CA (deploy/proxy/Caddyfile).
    ignoreHTTPSErrors: process.env.E2E_IGNORE_HTTPS_ERRORS === "1",
  },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } } },
  ],
});
