import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";

// 5.2 ETA against the demo server: POST /api/demo/agents/raise-b4?kind=bg-eta (tools/demo_agents.py, demo server only)
// adds one late run whose turn ended while a background test run is still going, after three earlier test runs of 4, 5
// and 6 minutes in the same repo. Running now and Run details say when it should finish, and axe finds nothing serious.
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const DEMO_HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT };
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const liveTree = (page: Page) =>
  page.getByRole("region", { name: "Running now" }).getByRole("tree", { name: "Live agents" });
// started about 35 s before the raise: "~5 min left" (5 min less the time passed, in whole minutes). 5.2 TL: short
// words, a filling ring (data-ring progress) and the detail on hover; kind=bg-eta-over started 8 min ago: 3 min over
// (5.2 TP: "3 min over · +60%").
const WORDS = /^Waiting on tests · ~[1-5] min left$/;
const BASIS = "Usual time: about 5 min for a full suite here (last 3 runs)"; // 5.2 RW: each hover line has its lead

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
});

async function axeProblems(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page }).analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

for (const theme of ["dark", "light"] as const) {
  test(`an idle run's background test run says when it should finish, and passes axe (${theme})`, async ({
    page,
  }) => {
    await openApp(page, { theme });
    const answer = await page.request.post(`${DEMO}/api/demo/agents/raise-b4?kind=bg-eta`, {
      headers: DEMO_HEADERS,
    });
    expect(answer.ok()).toBe(true);
    await nav(page)
      .getByRole("button", { name: /^Agents/ })
      .click();
    await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
    const pill = liveTree(page).locator('[data-background="tests"]');
    await expect(pill).toHaveCount(1);
    await expect(pill).toHaveText(WORDS);
    await expect(pill).toHaveAttribute("data-ring", "progress");
    const title = ((await pill.getAttribute("title")) ?? "").split("\n");
    expect(title.slice(0, 4)).toEqual([
      "Status: A background test run is still going",
      expect.stringMatching(/^Run: Full suite, (under 1|1) min so far$/),
      expect.stringMatching(/^Expected: done around \d\d:\d\d, from past runs$/),
      BASIS,
    ]);
    expect(title[4]).toMatch(
      /^Recent runs: [4-6] min at \d\d:\d\d, [4-6] min at \d\d:\d\d, [4-6] min at \d\d:\d\d$/,
    );
    expect(await axeProblems(page)).toEqual([]);
    const row = liveTree(page)
      .getByRole("treeitem")
      .filter({ has: page.locator('[data-background="tests"]') })
      .last();
    await row.getByRole("button", { name: "Run details" }).first().click();
    const summary = page.getByRole("region", { name: "Run details" }).locator("[data-run-summary]");
    await expect(summary.locator('[data-background="tests"]')).toHaveText("Waiting on tests"); // said once
    const line = summary.locator("[data-run-eta]");
    await expect(line).toHaveText(/^· ~[1-5] min left$/);
    // 5.2 RW: Run details' hover has the same lead words as the Running card's (Run:, Expected:, Usual time:, ...)
    expect(((await line.getAttribute("title")) ?? "").split("\n").slice(0, 3)).toEqual([
      expect.stringMatching(/^Run: Full suite, (under 1|1) min so far$/),
      expect.stringMatching(/^Expected: done around \d\d:\d\d, from past runs$/),
      BASIS,
    ]);
    await expect(summary.locator('[data-background="tests"]')).toHaveAttribute("data-ring", "progress");
    expect(await axeProblems(page)).toEqual([]);
  });
}

// 5.2 TL: past its usual time the pill says how far over, and the ring is the dashed turning one again.
test("a test run past its usual time says how far over, with the dashed ring", async ({ page }) => {
  await openApp(page, { theme: "dark" });
  const answer = await page.request.post(`${DEMO}/api/demo/agents/raise-b4?kind=bg-eta-over`, {
    headers: DEMO_HEADERS,
  });
  expect(answer.ok()).toBe(true);
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  const pill = liveTree(page).locator('[data-background="tests"]');
  await expect(pill).toHaveCount(1);
  await expect(pill).toHaveText(/^Waiting on tests · [3-4] min over · \+[6-8]\d%$/); // 5.2 TP: + the share over
  await expect(pill).toHaveAttribute("data-ring", "over");
  const title = ((await pill.getAttribute("title")) ?? "").split("\n");
  expect(title.slice(1, 3)).toEqual([
    "Run: Full suite, 8 min so far",
    expect.stringMatching(/^Expected: was due around \d\d:\d\d, from past runs$/),
  ]);
  expect(await axeProblems(page)).toEqual([]);
});

// ETA fix round (review finding 8): the longest pill on a narrow window wraps inside its row, never overflows it or the
// page, and keeps all its words (nothing is cut, so nothing needs a title to be read in full).
test("a long estimate pill on a narrow window wraps inside its row with all its words", async ({ page }) => {
  // 5.2 RW: the size goes to openApp (a size set before it was replaced by its own 1440 px)
  await openApp(page, { theme: "dark", viewport: { width: 380, height: 800 } });
  expect(await page.evaluate(() => window.innerWidth)).toBe(380); // really that narrow
  const answer = await page.request.post(`${DEMO}/api/demo/agents/raise-b4?kind=bg-eta`, {
    headers: DEMO_HEADERS,
  });
  expect(answer.ok()).toBe(true);
  // at this width the sidebar is behind the Menu button
  await page.getByRole("button", { name: "Menu" }).click();
  await page.getByRole("menuitem", { name: /^Agents/ }).click();
  const pill = liveTree(page).locator('[data-background="tests"]');
  await expect(pill).toHaveText(WORDS);
  const row = liveTree(page)
    .getByRole("treeitem")
    .filter({ has: page.locator('[data-background="tests"]') })
    .last();
  const [pillBox, rowBox] = [await pill.boundingBox(), await row.boundingBox()];
  expect(pillBox).not.toBeNull();
  expect(rowBox).not.toBeNull();
  if (pillBox === null || rowBox === null) return;
  expect(pillBox.x).toBeGreaterThanOrEqual(rowBox.x - 1);
  expect(pillBox.x + pillBox.width).toBeLessThanOrEqual(rowBox.x + rowBox.width + 1);
  const overflow = await pill.evaluate((el) => ({
    own: el.scrollWidth - el.clientWidth,
    cut: getComputedStyle(el).textOverflow,
  }));
  expect(overflow.own).toBeLessThanOrEqual(1);
  expect(overflow.cut).not.toBe("ellipsis");
  const pageOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(pageOverflow).toBeLessThanOrEqual(0);
});
