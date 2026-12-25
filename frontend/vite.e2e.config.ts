import { defineConfig, mergeConfig } from "vite";
import base from "./vite.config";

// The app the Playwright suite runs against (playwright.config.ts): the production build in a directory of its own,
// plus one module a spec imports in the page to seed an offline copy (e2e/offline.spec.ts).
export default defineConfig((env) =>
  mergeConfig(base(env), {
    build: {
      outDir: "node_modules/.e2e-dist",
      rolldownOptions: {
        input: { "offline-store": new URL("./src/lib/offline-store.ts", import.meta.url).pathname },
        // Vite drops the exports of entry modules otherwise.
        preserveEntrySignatures: "exports-only",
        output: {
          entryFileNames: ({ name }: { name: string }) =>
            name === "offline-store" ? "e2e/[name].js" : "assets/[name]-[hash].js",
        },
      },
    },
  }),
);
