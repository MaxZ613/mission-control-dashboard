import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";

// 5.2 TP against the demo server: POST /api/demo/agents/raise-b4?kind=bg-progress (tools/demo_agents.py, demo server
// only) adds one idle run whose background test run started 35 s ago, with three earlier 4, 5 and 6 min runs ("usually
// 5 min") and a live progress file as the pytest recorder writes it: 3,410 of 5,500 done. kind=bg-progress-over: started
// 8 min ago (past its usual 5), 5,200 of 5,500 done, 3 failed: still moving, so its own rate says the time left, never
// "over" (the user, 2026-12-01). kind=bg-progress-early: 8 min in, 200 of 5,500 (under the pace floor): the history's
// words, "3 min over · +60%". The ring fills by the count, the pill says the share, Run details says the counts, at 1280
// and at 360 px, and axe finds nothing serious.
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

type Kind =
  "bg-progress" | "bg-progress-over" | "bg-progress-early" | "bg-progress-new" | "bg-progress-stalled";

async function raise(page: Page, kind: Kind, width: number) {
  const answer = await page.request.post(`${DEMO}/api/demo/agents/raise-b4?kind=${kind}`, {
    headers: DEMO_HEADERS,
  });
  expect(answer.ok()).toBe(true);
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  // the width under test only now: openApp opens at its own size, and at 360 px the nav is behind the menu
  await page.setViewportSize({ width, height: 900 });
  const pill = liveTree(page).locator('[data-background="tests"]');
  await expect(pill).toHaveCount(1);
  return pill;
}

async function openDetail(page: Page) {
  const row = liveTree(page)
    .getByRole("treeitem")
    .filter({ has: page.locator('[data-background="tests"]') })
    .last();
  await row.getByRole("button", { name: "Run details" }).first().click();
  return page.getByRole("region", { name: "Run details" }).locator("[data-run-summary]");
}

async function fitsItsRow(page: Page) {
  const pill = liveTree(page).locator('[data-background="tests"]');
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
  expect(await pill.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
  const pageOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(pageOverflow).toBeLessThanOrEqual(0);
}

for (const width of [1280, 360] as const) {
  test(`a running test run's ring fills by its own count and says the share (${String(width)} px)`, async ({
    page,
  }) => {
    await openApp(page, { theme: "dark" });
    const pill = await raise(page, "bg-progress", width);
    await expect(pill).toHaveText(/^Waiting on tests · 62% · (under|about) 1 min left$/); // its own rate: 33 s x 2,090 / 3,410 = 20 s (the keep-alive moves it on)
    await expect(pill).toHaveAttribute("data-ring", "progress");
    await expect(pill).toHaveAttribute("data-ring-basis", "count");
    expect(await pill.evaluate((el) => el.style.getPropertyValue("--bg-fill"))).toBe("0.620");
    expect(((await pill.getAttribute("title")) ?? "").split("\n")).toContain(
      "Progress: 3,410 of 5,500 tests finished (the run's own count)",
    );
    await fitsItsRow(page);
    expect(await axeProblems(page)).toEqual([]);
    const summary = await openDetail(page);
    await expect(summary.locator('[data-background="tests"]')).toHaveText("Waiting on tests"); // said once
    await expect(summary.locator("[data-run-eta]")).toHaveText(
      /^· 62% · 3,410 of 5,500 · (under|about) 1 min left$/,
    );
    expect(await axeProblems(page)).toEqual([]);
  });

  test(`a test run past its usual time that is still moving reads its own pace, not over (${String(width)} px)`, async ({
    page,
  }) => {
    await openApp(page, { theme: "light" });
    const pill = await raise(page, "bg-progress-over", width);
    await expect(pill).toHaveText(/^Waiting on tests · 94% · (under|about) 1 min left$/); // 8 min x 300 / 5,200
    await expect(pill).toHaveAttribute("data-ring", "progress"); // the count still fills it: not the dashed ring
    expect(await pill.evaluate((el) => el.style.getPropertyValue("--bg-fill"))).toBe("0.945");
    const hover = ((await pill.getAttribute("title")) ?? "").split("\n");
    expect(
      hover.some((line) => /^Time left: (under|about) 1 min at this run's own pace, around \S+$/.test(line)),
    ).toBe(true);
    expect(hover).toContain("Usual time: about 5 min for a full suite here (last 3 runs)"); // the history stays as the basis
    await fitsItsRow(page);
    expect(await axeProblems(page)).toEqual([]);
    const summary = await openDetail(page);
    await expect(summary.locator("[data-run-eta]")).toHaveText(
      /^· 94% · 5,200 of 5,500 · 3 failed · (under|about) 1 min left$/,
    );
    expect(await axeProblems(page)).toEqual([]);
  });

  test(`a test run under the pace floor keeps the history's words: the share over (${String(width)} px)`, async ({
    page,
  }) => {
    await openApp(page, { theme: "dark" });
    const pill = await raise(page, "bg-progress-early", width);
    await expect(pill).toHaveText(/^Waiting on tests · 3% · [3-4] min over · \+[6-8]\d%$/);
    await expect(pill).toHaveAttribute("data-ring-basis", "count");
    await fitsItsRow(page);
    expect(await axeProblems(page)).toEqual([]);
    const summary = await openDetail(page);
    await expect(summary.locator("[data-run-eta]")).toHaveText(
      /^· 3% · 200 of 5,500 · [3-4] min over · \+[6-8]\d%$/,
    );
    expect(await axeProblems(page)).toEqual([]);
  });

  test(`a first-ever test run shows its own share with no history and no guess (${String(width)} px)`, async ({
    page,
  }) => {
    await openApp(page, { theme: "dark" });
    const pill = await raise(page, "bg-progress-new", width);
    await expect(pill).toHaveText("Waiting on tests · 3%"); // under the pace floor: the share alone
    await expect(pill).toHaveAttribute("data-ring-basis", "count");
    const hover = ((await pill.getAttribute("title")) ?? "").split("\n");
    expect(hover).toContain("Usual time: none yet (no earlier runs of this kind here)");
    await fitsItsRow(page);
    expect(await axeProblems(page)).toEqual([]);
    const summary = await openDetail(page);
    await expect(summary.locator("[data-run-eta]")).toHaveText("· 3% · 200 of 5,500");
  });

  test(`a stalled test run loses its pace and keeps the history's words (${String(width)} px)`, async ({
    page,
  }) => {
    await openApp(page, { theme: "light" });
    const pill = await raise(page, "bg-progress-stalled", width);
    await expect(pill).toHaveText(/^Waiting on tests · 36% · [3-4] min over · \+[6-8]\d%$/);
    expect((await pill.getAttribute("title")) ?? "").not.toContain("at this run's own pace");
    await fitsItsRow(page);
  });
}
