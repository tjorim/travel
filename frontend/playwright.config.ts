import { createHash } from "node:crypto";

import { defineConfig, devices } from "@playwright/test";

// Every checkout has its own port (20000-29999, the same on each run), so a run never tests another worktree's app and
// worktrees can run browser tests side by side. PLAYWRIGHT_PORT overrides it.
const checkout = createHash("sha256")
  .update(import.meta.dirname)
  .digest()
  .readUInt32BE(0);
const port = Number(process.env.PLAYWRIGHT_PORT ?? 20_000 + (checkout % 10_000));

// Built once, a page load is a handful of static files; the dev server sends every module separately.
const servers = {
  built: `pnpm exec vite build -c vite.e2e.config.ts && pnpm exec vite preview -c vite.e2e.config.ts --port ${port} --strictPort`,
  dev: `pnpm exec vite --port ${port} --strictPort`,
};

// Browser smoke checks against a build of the app (vite.e2e.config.ts) with the API mocked in the page (see e2e/mock-api.ts), so no owner
// session, database or media is needed. Authenticated runs against a real Keycloak realm are out of scope.
export default defineConfig({
  testDir: "./e2e",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  // Stop repeated matrix failures early on PRs; main/manual runs retain full diagnostics.
  maxFailures: process.env.CI && process.env.GITHUB_EVENT_NAME === "pull_request" ? 3 : undefined,
  reporter: process.env.CI ? "github" : "list",
  use: {
    baseURL: `http://localhost:${port}`,
    // The owner PWA registers a service worker; a cached one would hide the mocked routes.
    serviceWorkers: "block",
    // Layers fade and slide in for visitors who allow motion; the checks run without it so an axe pass never samples a
    // half-transparent dialog. e2e/motion.spec.ts opts back in.
    reducedMotion: "reduce",
    trace: "retain-on-failure",
    launchOptions: {
      // Lets a host with its own Chromium build skip `playwright install`; unset in CI.
      ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH
        ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH }
        : {}),
    },
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    command: process.env.E2E_SERVER === "dev" ? servers.dev : servers.built,
    url: `http://localhost:${port}/admin/`,
    timeout: 120_000,
  },
});
