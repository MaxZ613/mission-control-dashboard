import { chromium, type FullConfig } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";

/**
 * HC-flake (a): load the app once before the first test. The first page load of a run is the cold one: Vite transforms
 * every module on first request (and may re-optimize its dependencies), seconds more under load. Without this, the run's
 * first test paid it inside its own 30 s budget. In agents-alerts that test also waits out the 10 s toast grouping
 * window after the start-up summary, so a cold start pushed it past 30 s ("Test timeout of 30000ms exceeded" while
 * the toast was still on its way, every time it failed as the run's first test). The web servers are up before this runs.
 * A context of its own, closed after: no test sees its storage, and it changes nothing on the demo server.
 */
export default async function globalSetup(config: FullConfig): Promise<void> {
  const baseURL = config.projects[0]?.use.baseURL ?? `http://localhost:${String(ports().vitePort)}`;
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    // the cold transforms happen during the navigation (module scripts hold the load event), so the budget is on both;
    // the Main navigation is the working shell's (an h1 alone would also match the backend-error and crash screens)
    await page.goto(baseURL, { timeout: 120_000 });
    await page.getByRole("navigation", { name: "Main" }).waitFor({ timeout: 120_000 });
  } finally {
    await browser.close();
  }
}
