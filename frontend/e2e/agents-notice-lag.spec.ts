import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { extendTimeout, ONE_SHOT, openApp } from "./helpers/app";

// Stage 4 HC-lag (docs/briefs/s4-hc-lag-report.md) against the demo server: a working agent writes the store every second,
// so the real stream sends a notice every second. Here every attention answer is held 1.5 s, longer than the time
// between notices. Each notice used to abort the attention fetch on its way and start it again, so nothing new arrived
// until the writes stopped. Now a running fetch is never aborted, and the badge follows the burst while it goes on.

const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const DEMO_HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT };
const badge = (page: Page) => page.getByRole("navigation", { name: "Main" }).getByTestId("agents-badge");
const SLOW_ANSWER_MS = 1500;
const WRITES = 8;

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/agents/reset`, { headers: DEMO_HEADERS });
});

test("with attention answers slower than the notices, the badge follows a burst of store writes while it lasts", async ({
  page,
}) => {
  extendTimeout(WRITES * 1000 + 10_000);
  await openApp(page);
  await expect(badge(page)).toHaveText("3");
  let aborted = 0;
  await page.route("**/api/agents/attention**", async (route) => {
    await new Promise((resolve) => setTimeout(resolve, SLOW_ANSWER_MS));
    try {
      await route.continue();
    } catch {
      aborted += 1; // the page gave the request up meanwhile
    }
  });
  const during: number[] = [];
  for (let i = 0; i < WRITES; i += 1) {
    const answer = await page.request.post(`${DEMO}/api/demo/agents/raise?count=1&kind=approval`, {
      headers: DEMO_HEADERS,
    });
    expect(answer.ok()).toBe(true);
    during.push(Number(await badge(page).textContent()));
    // the writer's pace (one store write a second, as a working agent's), not a wait for the page
    await page.waitForTimeout(1000);
  }
  expect(Math.max(...during)).toBeGreaterThanOrEqual(5); // it moved during the burst, not only after it
  await expect(badge(page)).toHaveText(String(3 + WRITES));
  expect(aborted).toBe(0);
});
