import { createHash } from "node:crypto";
import { defineConfig, devices } from "@playwright/test";

// Playwright E2E config. The suite drives the real UI against a real API +
// Postgres over the critical flows, on Chromium only.
//
// - The API (uvicorn + Postgres + migrations + a seeded admin) is booted by the
//   orchestration around this config, scripts/run_webui_e2e.sh, which
//   `make webui-e2e` and the e2e workflow both run, because it needs the
//   database up first. globalSetup only asserts the API is reachable, so a
//   misconfigured run fails fast with a clear message instead of a wall of UI
//   timeouts.
// - The UI is the Vite dev server (`npm run dev`), started here as a webServer,
//   so no build is needed. Its proxy (vite.config.ts) forwards the /api prefix
//   (REST + the WebSocket event streams) to the API, keeping the browser
//   same-origin with the API as production does. The proxy target follows
//   MCD_E2E_API_URL via VITE_API_PROXY_TARGET.

const API_URL = process.env.MCD_E2E_API_URL ?? "http://127.0.0.1:8000";
const UI_HOST = "127.0.0.1";
// Default the dev-server port to a value derived from this worktree's absolute
// path, so concurrent worktrees on a shared host rarely share one.
// `reuseExistingServer` (local runs) reuses whatever server already answers on
// `url`: on one shared port that could be a CONCURRENT worktree's dev server,
// which proxies to that worktree's own API, and the run would test the wrong
// stack. The 20000-29999 band stays clear of the API and Postgres bands of
// scripts/run_webui_e2e.sh (15000-19999 and 10000-14999), Vite's own 5173, and
// the Linux ephemeral range (32768+). MCD_E2E_UI_PORT overrides it.
const defaultUiPort =
  20000 +
  (createHash("sha256")
    .update(import.meta.dirname)
    .digest()
    .readUInt32BE(0) %
    10000);
const UI_PORT = Number(process.env.MCD_E2E_UI_PORT ?? defaultUiPort);
const UI_URL = `http://${UI_HOST}:${UI_PORT}`;

export default defineConfig({
  testDir: "./e2e",
  // Four spec files at a time, one for each CPU of CI's runner, and the tests of
  // one file in order. The timeouts leave room for the network-backed version
  // catalog. CI retries once to absorb a transient source blip.
  fullyParallel: false,
  workers: 4,
  retries: process.env.CI ? 1 : 0,
  timeout: 60_000,
  expect: { timeout: 15_000 },
  reporter: process.env.CI ? [["github"], ["list"]] : "list",
  globalSetup: "./e2e/global-setup.ts",
  use: {
    baseURL: UI_URL,
    trace: "on-first-retry",
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
  webServer: {
    // Bind the dev server to the same literal host Playwright probes (UI_URL).
    // Vite defaults to "localhost", which on the CI runner can resolve to IPv6
    // ::1 (Node >=17 keeps the resolver's verbatim order) while `url` is IPv4
    // 127.0.0.1: the probe then never connects and the run dies on the
    // webServer timeout.
    command: `npm run dev -- --host ${UI_HOST} --port ${UI_PORT} --strictPort`,
    url: UI_URL,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
    env: { VITE_API_PROXY_TARGET: API_URL },
  },
});
