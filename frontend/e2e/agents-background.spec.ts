import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";

// 5.2 BG against the demo server: POST /api/demo/agents/raise-b4?kind=bg-tests|bg-other (tools/demo_agents.py, demo
// server only) adds one late run whose turn ended while a background test run (or other background work) is still
// going. Running now shows it idle with the words and the ring, it is not "your turn", and axe finds nothing serious.
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const DEMO_HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT };
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const board = (page: Page) => page.getByRole("region", { name: "Running now" });
const liveTree = (page: Page) => board(page).getByRole("tree", { name: "Live agents" });

async function raise(page: Page, kind: "bg-tests" | "bg-other") {
  const answer = await page.request.post(`${DEMO}/api/demo/agents/raise-b4?kind=${kind}`, {
    headers: DEMO_HEADERS,
  });
  expect(answer.ok()).toBe(true);
}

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
  test(`an idle run with a background test run says so, is not your turn, and passes axe (${theme})`, async ({
    page,
  }) => {
    await openApp(page, { theme });
    await raise(page, "bg-tests");
    await raise(page, "bg-other");
    await nav(page)
      .getByRole("button", { name: /^Agents/ })
      .click();
    await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
    const tests = liveTree(page).locator('[data-background="tests"]');
    const other = liveTree(page).locator('[data-background="other"]');
    await expect(tests).toHaveCount(1);
    await expect(tests).toHaveText("Waiting on tests");
    await expect(tests).toHaveAttribute("title", "A background test run is still going");
    await expect(other).toHaveCount(1);
    await expect(other).toHaveText("Idle · background");
    await expect(other).toHaveAttribute("title", "Background work is still going");
    // the ring is drawn (a round border on the dot's ::after layer), and the two rings differ
    const ring = (el: typeof tests) =>
      el.evaluate((node) => {
        const dot = node.firstElementChild;
        if (dot === null) return "";
        const after = getComputedStyle(dot, "::after");
        return `${after.borderTopStyle} ${after.borderTopColor} ${after.animationName === "none" ? "still" : "turning"}`;
      });
    const [testsRing, otherRing] = [await ring(tests), await ring(other)];
    expect(testsRing).toMatch(/^dashed .* turning$/); // ETA fix round: the test-run ring is dashed (and blue), and turns
    expect(otherRing).toMatch(/^solid .* still$/);
    expect(testsRing).not.toBe(otherRing);
    await expect(board(page).getByLabel("Live agents by status")).toContainText("(2 background)");
    // neither waits on the user: a finished turn with background work open is not "your turn"
    await expect(page.getByRole("list", { name: "Your turn, newest first" })).toHaveCount(0);
    expect(await axeProblems(page)).toEqual([]);
    // Run details says the same (fix round, planner B), and passes axe too
    const row = liveTree(page)
      .getByRole("treeitem")
      .filter({ has: page.locator('[data-background="tests"]') })
      .last();
    await row.getByRole("button", { name: "Run details" }).first().click();
    const detail = page.getByRole("region", { name: "Run details" });
    const summary = detail.locator("[data-run-summary]");
    await expect(summary.locator('[data-background="tests"]')).toHaveText("Waiting on tests");
    await expect(summary.locator("p").first()).toContainText("Waiting on tests for");
    expect(await axeProblems(page)).toEqual([]);
  });
}
