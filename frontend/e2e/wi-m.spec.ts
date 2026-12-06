import { createHash, createHmac } from "node:crypto";
import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page, type Route } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, extendTimeout, ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// wi-m against the demo server: after a restart the server reads its store from the start over several refreshes, and
// until it reaches the head its live, attention and usage answers say `warmup: "loading"`. Here `page.route` turns the
// demo's real answers into warming ones (their rows and alerts left in, to show the client never renders them), then
// lets the real ones through: the page, the widgets and the badge show "Loading agents…", then the settled rows, with no
// "Needs you" in between.

const SHOTS = shotsDir("wi-m");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const agentsEntry = (page: Page) => nav(page).getByRole("button", { name: /^Agents/ });
const badge = (page: Page) => nav(page).getByTestId("agents-badge");
const LOADING = "Loading agents…";
const DEMO_HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO_URL}/api/demo/agents/reset`, { headers: DEMO_HEADERS }); // the raised approval
});

/** The demo signer's public key (frontend/src/api/agentsSigner.ts DEMO_KEY_HEX; never a real secret). */
const DEMO_KEY = Buffer.from(
  "2ee9135b562ba25607ed6c1a" + "ac4af2a38cbf49c42648" + "d2e1ac705d69995d4fae",
  "hex",
);
const WARMING = new Set(["/api/agents/live", "/api/agents/attention", "/api/agents/usage"]);

/** Answers with the upstream body plus `patch`, signed with the demo key the way the demo server signs. */
async function patched(route: Route, patch: Record<string, unknown>) {
  const upstream = await route.fetch();
  const text = JSON.stringify({ ...((await upstream.json()) as Record<string, unknown>), ...patch });
  const nonce = (route.request().headers()["x-mc-auth"] ?? "").split(".")[2] ?? "";
  const digest = createHash("sha256").update(text).digest("hex");
  const proof = createHmac("sha256", DEMO_KEY)
    .update(["mc-api-resp-v1", nonce, "200", digest].join("\0"))
    .digest("hex");
  await route.fulfill({
    status: 200,
    headers: { ...upstream.headers(), "content-type": "application/json", "x-mc-auth-response": proof },
    body: text,
  });
}

/** Serves warming answers until `done()` is called, then the demo's own. */
async function warmUp(page: Page) {
  const state = { warming: true, served: 0 };
  await page.route(
    (url) => WARMING.has(url.pathname),
    async (route) => {
      if (!state.warming) {
        await route.continue();
        return;
      }
      state.served += 1;
      await patched(route, { warmup: "loading", partial: true });
    },
  );
  return {
    served: () => state.served,
    done: async () => {
      state.warming = false;
      // the server is caught up: its next change notice refetches the answers (one store write, as a working agent's)
      const answer = await page.request.post(`${DEMO_URL}/api/demo/agents/raise?count=1&kind=approval`, {
        headers: DEMO_HEADERS,
      });
      expect(answer.ok()).toBe(true);
    },
  };
}

async function expectLoadingPage(page: Page) {
  for (const name of ["Needs you", "Running now"]) {
    const region = page.getByRole("region", { name });
    await expect(region.getByText(LOADING)).toBeVisible();
    await expect(region).toHaveAttribute("aria-busy", "true");
  }
  await expect(page.getByRole("tree", { name: "Live agents" })).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Needs you" }).getByRole("listitem")).toHaveCount(0);
  await expect(badge(page)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Needs you", exact: true })).toBeVisible(); // no count yet
}

for (const theme of ["light", "dark"] as const) {
  test(`${theme}: the Agents page shows Loading agents… until the server is caught up, then the settled rows`, async ({
    page,
  }) => {
    extendTimeout(20_000);
    const warm = await warmUp(page);
    await openApp(page, { theme });
    await agentsEntry(page).click();
    await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
    await expectLoadingPage(page);
    expect(warm.served()).toBeGreaterThan(0);
    const results = await new AxeBuilder({ page }).analyze();
    expect(results.violations).toEqual([]);
    await shot(page, `page-loading-${theme}-1440`);

    // what the page shows at every change from here on: a row inside a section that still says Loading, or a badge other
    // than the settled one (the demo's 3, then 4 with the one raised), would be a transient "Needs you"
    await page.evaluate(() => {
      const seen: string[] = [];
      (globalThis as { __wiM?: string[] }).__wiM = seen;
      const check = () => {
        for (const region of document.querySelectorAll('section[aria-busy="true"]'))
          if (region.querySelector('[role="listitem"], [role="treeitem"]') !== null)
            seen.push("rows while loading");
        const shown = document.querySelector('[data-testid="agents-badge"]')?.textContent ?? null;
        if (shown !== null && shown !== "3" && shown !== "4") seen.push(`badge ${shown}`);
      };
      new MutationObserver(check).observe(document.body, {
        subtree: true,
        childList: true,
        attributes: true,
      });
    });
    await warm.done();
    const board = page.getByRole("region", { name: "Running now" });
    await expect(board.getByRole("tree", { name: "Live agents" })).toBeVisible({ timeout: 20_000 });
    await expect(page.getByRole("region", { name: "Needs you" }).getByRole("listitem")).toHaveCount(4); // the demo's 3 and the one raised
    await expect(page.getByText(LOADING)).toHaveCount(0);
    await expect(badge(page)).toHaveText("4");
    expect(await page.evaluate(() => (globalThis as { __wiM?: string[] }).__wiM)).toEqual([]);
  });
}

test("the Agents grid's widgets show Loading agents… while warming, then their content", async ({ page }) => {
  const warm = await warmUp(page);
  await openApp(page, { theme: "dark" });
  await agentsEntry(page).click();
  const grid = page.getByRole("button", { name: "Grid layout" });
  await grid.click();
  const attention = page.getByRole("region", { name: "Needs attention" });
  await expect(attention.getByText(LOADING)).toBeVisible();
  for (const name of ["Needs attention", "Agents", "Agent usage"]) {
    const region = page.getByRole("region", { name, exact: true });
    if ((await region.count()) === 0) continue; // a preset without this widget
    await expect(region.getByText(LOADING)).toBeVisible();
    await expect(region).toHaveAttribute("aria-busy", "true");
  }
  await expect(badge(page)).toHaveCount(0);
  const results = await new AxeBuilder({ page }).analyze();
  expect(results.violations).toEqual([]);
  await warm.done();
  await expect(attention.getByRole("list", { name: "Needs attention, oldest first" })).toBeVisible({
    timeout: 20_000,
  });
  await expect(page.getByText(LOADING)).toHaveCount(0);
  await expect(badge(page)).toHaveText("4");
});
