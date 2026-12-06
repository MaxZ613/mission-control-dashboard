import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.2 FE against the demo server: POST /api/demo/agents/raise-b4?kind=family (tools/demo_agents.py, demo server only)
// adds one idle session with two subagents, one running a test run opened 35 s ago (the repo's earlier test runs took
// 4, 5 and 6 minutes: "usually 5") and one working; kind=waiting-bg adds a session waiting for the user's input while
// its own test run goes on. The session's row says it waits on its helpers and when the next result is due; the
// waiting row keeps "Waiting for you" and adds its test run; axe finds nothing serious in either theme.
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const DEMO_HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT };
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const liveTree = (page: Page) =>
  page.getByRole("region", { name: "Running now" }).getByRole("tree", { name: "Live agents" });

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
});

async function axeProblems(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page }).analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

async function raise(page: Page, kind: string) {
  const answer = await page.request.post(`${DEMO}/api/demo/agents/raise-b4?kind=${kind}`, {
    headers: DEMO_HEADERS,
  });
  expect(answer.ok()).toBe(true);
  const entry = nav(page).getByRole("button", { name: /^Agents/ });
  if (await entry.isVisible()) await entry.click();
  else {
    // 5.2 RW: a narrow window (now really narrow): the sidebar is behind the Menu button
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("menuitem", { name: /^Agents/ }).click();
  }
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
}

for (const theme of ["dark", "light"] as const) {
  test(`an idle session says it waits on its helpers and when the next result is due (${theme})`, async ({
    page,
  }) => {
    await openApp(page, { theme });
    await raise(page, "family");
    const line = liveTree(page).locator("[data-family]");
    await expect(line).toHaveCount(1);
    // the helper's test run started 35 s before the raise and usually takes 5 min: "~4 min" or "~5 min"
    await expect(line).toHaveText(/^, Waiting on 2 helpers · next result in ~[4-5] min$/);
    const title = ((await line.getAttribute("title")) ?? "").split("\n");
    expect(title).toEqual([
      "2 helpers are working or running background work: 1 working, 1 test run open",
      expect.stringMatching(/^Next result due around \d\d:\d\d$/),
    ]);
    // the session's own pill keeps its own words
    const row = liveTree(page)
      .getByRole("treeitem")
      .filter({ has: page.locator("[data-family]") })
      .last(); // the innermost item holding the line: the session's own
    await expect(row.locator("[data-tone]").first()).toHaveText("Idle");
    expect(await axeProblems(page)).toEqual([]);
    await page.screenshot({ path: path.join(shotsDir("s5-2-family-eta"), `family-${theme}.png`) });
  });
}

test("a row waiting for the user keeps its words and adds its own test run", async ({ page }) => {
  await openApp(page, { theme: "dark" });
  await raise(page, "waiting-bg");
  const pill = liveTree(page).locator('[data-tone="warn"][data-background="tests"]');
  await expect(pill).toHaveCount(1);
  await expect(pill).toHaveText(/^Waiting for you · tests running · ~[4-5] min left$/);
  await expect(pill).toHaveAttribute("data-ring", "progress");
  const title = ((await pill.getAttribute("title")) ?? "").split("\n");
  expect(title.slice(0, 2)).toEqual([
    "Status: Waiting for you",
    "Background: A background test run is still going",
  ]);
  expect(await axeProblems(page)).toEqual([]);
  await page.screenshot({ path: path.join(shotsDir("s5-2-family-eta"), "waiting-bg-dark.png") });
});

test("the family line on a narrow window wraps inside its row with all its words", async ({ page }) => {
  // 5.2 RW: the size goes to openApp (a size set before it was replaced by its own 1440 px)
  await openApp(page, { theme: "dark", viewport: { width: 380, height: 800 } });
  expect(await page.evaluate(() => window.innerWidth)).toBe(380); // really that narrow
  await raise(page, "family");
  const line = liveTree(page).locator("[data-family]");
  await expect(line).toHaveText(/Waiting on 2 helpers · next result in ~[4-5] min$/);
  const row = liveTree(page)
    .getByRole("treeitem")
    .filter({ has: page.locator("[data-family]") })
    .last();
  const [lineBox, rowBox] = [await line.boundingBox(), await row.boundingBox()];
  expect(lineBox).not.toBeNull();
  expect(rowBox).not.toBeNull();
  if (lineBox === null || rowBox === null) return;
  expect(lineBox.x + lineBox.width).toBeLessThanOrEqual(rowBox.x + rowBox.width + 1);
  const pageOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(pageOverflow).toBeLessThanOrEqual(0);
});
