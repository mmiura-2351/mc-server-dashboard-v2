/// <reference types="vitest/config" />
import os from "node:os";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Local API the dev server proxies to. The browser only ever talks to the dev
// server, so the UI stays same-origin with the API and no CORS is added
// anywhere (WEBUI_SPEC.md 7.7). Override with VITE_API_PROXY_TARGET to point at
// an API on another host/port; the default matches the API's http_port.
const API_TARGET = process.env.VITE_API_PROXY_TARGET ?? "http://localhost:8000";

export default defineConfig({
  plugins: [react()],
  build: {
    rollupOptions: {
      output: {
        // Split the React ecosystem (react, react-dom, react-router,
        // react-query) into a long-lived `vendor` chunk. These libraries change
        // far less often than app code, so isolating them keeps the app chunk
        // small and lets the browser cache the vendor bundle across app
        // deploys. Route-level React.lazy in App.tsx handles the per-page
        // splitting. The function form is used because rolldown types
        // `manualChunks` only as a function, not as the rollup id→chunk record.
        manualChunks(id) {
          if (
            /\/node_modules\/(react|react-dom|react-router|@tanstack)\//.test(
              id,
            )
          ) {
            return "vendor";
          }
        },
      },
    },
  },
  server: {
    // The entire HTTP API (REST + WebSocket) lives under /api, so a single
    // prefix is forwarded to the local API and every other path falls through
    // to the SPA for client-side routing. ws:true upgrades the event streams.
    proxy: {
      "/api": {
        target: API_TARGET,
        changeOrigin: true,
        ws: true,
      },
    },
  },
  test: {
    globals: true,
    // happy-dom is the global DOM environment: its per-file setup is far cheaper
    // than jsdom's. A test file that depends on jsdom-specific behavior pins
    // itself back to jsdom with a `// @vitest-environment jsdom` docblock, so
    // the docblocks are the list (`grep -rl '@vitest-environment jsdom' src`).
    environment: "happy-dom",
    setupFiles: ["./src/test/setup.ts"],
    // Unit tests live under src/; the Playwright E2E specs under e2e/ are run by
    // Playwright (npm run e2e), not Vitest — scope the include so Vitest does
    // not try to load e2e/*.spec.ts (which import @playwright/test).
    include: ["src/**/*.{test,spec}.{ts,tsx}"],
    // Raised per-test/hook timeouts, so CPU starvation on a loaded box
    // (multiple concurrent agent worktrees, load average 20+) doesn't fail
    // otherwise-green tests, while a genuine hang still fails.
    testTimeout: 60_000,
    hookTimeout: 60_000,
    // Cap the worker pool at half of the logical CPUs so a loaded machine
    // degrades gracefully rather than thrashing.
    maxWorkers: Math.max(1, Math.floor(os.cpus().length / 2)),
  },
});
