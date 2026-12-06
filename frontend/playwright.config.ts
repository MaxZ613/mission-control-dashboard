import path from "node:path";
import { defineConfig, devices } from "@playwright/test";
import { demoServerEnv, findPython, ports, repoRoot, viteEnv } from "./scripts/lib.mjs";
import {
  CONFIG_WORKERS,
  isHeavyPlaywright,
  lowerPriority,
  playwrightCores,
  takeSlot,
} from "./scripts/test-queue.mjs";

// 5.2 TQ: a heavy pass (anything but one spec file) waits here for the one heavy-run slot, before the web servers start
// (a second pass would otherwise fight the first for its ports). Workers load this file too: they inherit the slot's
// environment variable, so they never wait.
lowerPriority(); // below-normal priority for it, its browsers and its servers: the user's own apps first
// 5.3 E4 fix 1: it asks for its workers plus one core for the servers and the browser, not the whole budget.
if (isHeavyPlaywright(process.argv)) takeSlot("playwright", { cores: playwrightCores(process.argv) });

const p = ports();
const python = findPython();
const strEnv = (env: NodeJS.ProcessEnv) =>
  Object.fromEntries(
    Object.entries(env).filter((entry): entry is [string, string] => entry[1] !== undefined),
  );

export default defineConfig({
  workers: CONFIG_WORKERS, // restart.spec.ts kills and replaces the shared demo server (F3 review)
  testDir: "e2e",
  globalSetup: "./e2e/global-setup.ts", // HC-flake: the app's cold first load happens here, not in the first test
  outputDir: "test-results",
  reporter: [["list"], ["html", { open: "never" }], ["./test-reporters/playwright-record.ts"]], // wi-d: the test-run record (prints nothing)
  use: {
    baseURL: `http://localhost:${String(p.vitePort)}`,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"] }, testIgnore: /restart\.spec\.ts/ },
    // Last: it kills and replaces the shared demo server (F3 review).
    {
      name: "restart",
      use: { ...devices["Desktop Chrome"] },
      testMatch: /restart\.spec\.ts/,
      dependencies: ["chromium"],
    },
  ],
  webServer: [
    {
      // The demo backend: fake data, CORS for the Vite origins. Playwright stops it with its whole process tree.
      command: `"${python.path}" tools/demo_server.py`,
      cwd: repoRoot,
      env: strEnv(demoServerEnv(p)),
      url: `http://127.0.0.1:${String(p.demoPort)}/api/health`,
      reuseExistingServer: false,
      timeout: 60_000,
    },
    {
      command: `node ${path.join("node_modules", "vite", "bin", "vite.js")}`,
      env: strEnv(viteEnv(p)),
      url: `http://localhost:${String(p.vitePort)}`,
      reuseExistingServer: false,
      timeout: 60_000,
    },
  ],
});
