# End-to-end checks

Run `pnpm test:e2e` from `frontend/` against the mocked API. Playwright builds the app with
`vite.e2e.config.ts` into `node_modules/.e2e-dist` and serves that build. The build also holds
`/admin/e2e/offline-store.js`, the one application module a spec imports in the page.

Every checkout gets its own port, derived from its path, and a run always starts its own server, so
worktrees can run the checks side by side without testing each other's code. `PLAYWRIGHT_PORT` overrides the port.
To debug against the dev server, run `E2E_SERVER=dev pnpm test:e2e`; `offline.spec.ts` and the failed-chunk tests in
`smoke.spec.ts` need the build.

## CI sharding

The CI workflow runs all tests in two parallel shards (`--shard=N/2`) of four workers, with
fail-fast disabled. Workers pay off because the build is served as static files: the dev server
sent hundreds of separate modules per page and kept a CPU busy.

The aggregate retains the `Frontend end-to-end` check name and feeds `CI gate`.
It rejects failed, cancelled or unexpectedly skipped shards. When component
detection skips frontend checks, the aggregate is also skipped.
The headless Chromium is cached by OS, architecture and installed Playwright version;
system dependencies are installed only when the runner lacks one.

Failed shards upload `playwright-failure-N` containing retained failure traces
and a blob report. Open traces with `pnpm exec playwright show-trace <trace.zip>`;
use `pnpm exec playwright merge-reports --reporter=html <blob-directory>` for
an HTML report. Artifacts expire after seven days.

Measurements: PR #93 baseline run 41194924495 passed unsharded in 9m04s
(job wall time, 2026-10-31); the reported historical range is 8–13 minutes.
PR-specific baseline and sharded-run measurements are recorded in the PR once
the runs finish; no speedup is claimed from pending CI.
