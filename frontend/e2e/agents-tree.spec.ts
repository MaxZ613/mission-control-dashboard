import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openAgentsGrid, openApp } from "./helpers/app";
import { openAllFolds } from "./helpers/folds";
import { expectNoPrivateText, findLeaks, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";
import { CLOSED_TOGGLE } from "./helpers/tree";

// B6b against the demo server (tools/demo_agents.py b6b_events): an ended root with a three-deep subagent chain and a
// side session (all idle), and a pipeline seeded as store events: implementer → second review (changes) → fix round 1 →
// second review, round 1 (running). The run tree on the Agents page and the grid, and the flow strip in Run details.
const SHOTS = shotsDir("s4-b6b");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const PROJECTS = ["DemoProject Orion", "DemoProject Vega", "DemoProject Lyra"];
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const board = (page: Page) => page.getByRole("region", { name: "Running now" });
const liveTree = (page: Page) => board(page).getByRole("tree", { name: "Live agents" });
const detail = (page: Page) => page.getByRole("region", { name: "Run details" });
const strip = (page: Page) => detail(page).getByRole("region", { name: "Pipeline steps, left to right" });

test.afterEach(async ({ request }) => {
  // put the demo store back (and forget any launch), so no later spec sees what this one changed
  expect((await request.post(`${DEMO}/api/demo/agents/reset-launches`, { headers: ORIGIN })).ok()).toBe(true);
  expect((await request.post(`${DEMO}/api/demo/agents/reset`, { headers: ORIGIN })).ok()).toBe(true);
});

async function openPage(
  page: Page,
  theme: "dark" | "light" = "dark",
  viewport?: { width: number; height: number },
) {
  await openApp(page, viewport === undefined ? { theme } : { theme, viewport });
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(liveTree(page)).toBeVisible();
}

/** The pipeline's group: the tree item headed by the implementer (the head's own row names its step). */
const pipelineGroup = (page: Page) =>
  liveTree(page).getByRole("treeitem").filter({ hasText: "implementer · " }).first();
/** The innermost tree item whose row holds `text`. */
const itemWith = (scope: Locator, text: string) =>
  scope.getByRole("treeitem").filter({ hasText: text }).last();

async function openStep(page: Page, label: string) {
  const item = itemWith(pipelineGroup(page), label);
  await item.getByRole("button", { name: "Run details" }).first().click();
  await expect(strip(page)).toBeVisible();
}

async function axeProblems(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page }).analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

test("the pipeline is one group under its implementer, its steps in launch order, each named", async ({
  page,
}) => {
  await openPage(page);
  const group = pipelineGroup(page);
  await expect(group).toHaveAttribute("aria-level", "1");
  await expect(group).toHaveAttribute("aria-expanded", "true"); // a running step under it: open on the page
  const steps = group.getByRole("group").first().getByRole("treeitem");
  // each item's own row names (the first in it), which start with its step
  const labels = await steps.evaluateAll((els) =>
    els.map((el) => el.querySelector("[data-tree-names]")?.textContent ?? ""),
  );
  const order = ["second review · ", "fix round 1 · ", "second review, round 1 · "];
  const at = order.map((label) => labels.findIndex((text) => text.includes(label)));
  expect(at.every((i) => i >= 0)).toBe(true);
  expect([...at].sort((a, b) => a - b)).toEqual(at); // in launch order
});

test("the ended root stays, dimmed, above its idle subagent chain and side session; families close and stay closed", async ({
  page,
}) => {
  await openPage(page);
  const found = liveTree(page)
    .getByRole("treeitem")
    .filter({ has: page.getByText("claude-code-guide", { exact: true }) })
    .first();
  // pinned by its run id: once closed, the text the filter matched is gone
  const rootId = await found.getAttribute("data-tree-id");
  expect(rootId).toBeTruthy();
  const chain = liveTree(page).locator(`[role="treeitem"][data-tree-id="${String(rootId)}"]`);
  await expect(chain).toHaveAttribute("aria-level", "1");
  await expect(chain).toHaveAttribute("data-dimmed", "true");
  await expect(chain).toContainText("side session · ");
  const deepest = itemWith(chain, "claude-code-guide");
  await expect(deepest).toHaveAttribute("aria-level", "4"); // root → Plan → general-purpose → claude-code-guide
  // close the family: its runs leave the tree and its row says how many are inside
  const toggle = chain.locator('button[data-tree-toggle][aria-label="Hide the runs under it"]').first();
  await toggle.click();
  await expect(chain).toHaveAttribute("aria-expanded", "false");
  await expect(chain).toContainText("4 inside");
  await expect(chain.getByText("claude-code-guide", { exact: true })).toHaveCount(0);
  // remembered on this device: still closed after a reload
  await page.reload();
  await expect(liveTree(page)).toBeVisible();
  await expect(chain).toHaveAttribute("aria-expanded", "false");
  await chain.locator(CLOSED_TOGGLE).first().click();
  await expect(chain.getByText("claude-code-guide", { exact: true })).toBeVisible();
});

test("the keyboard: one tab stop per tree, the arrows move, Left and Right close and open, Enter opens the details", async ({
  page,
}) => {
  await openPage(page);
  const items = liveTree(page).getByRole("treeitem");
  const first = items.first();
  await expect(first).toHaveAttribute("tabindex", "0");
  expect(await liveTree(page).locator('[role="treeitem"][tabindex="0"]').count()).toBe(1);
  await first.focus();
  await page.keyboard.press("ArrowDown");
  await expect(items.nth(1)).toBeFocused();
  await page.keyboard.press("Home");
  await expect(first).toBeFocused();
  const open = await first.getAttribute("aria-expanded");
  if (open === "true") {
    await page.keyboard.press("ArrowLeft");
    await expect(first).toHaveAttribute("aria-expanded", "false");
    await page.keyboard.press("ArrowRight");
    await expect(first).toHaveAttribute("aria-expanded", "true");
  }
  await page.keyboard.press("Enter");
  await expect(detail(page)).toBeVisible();
  await expect(first).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(detail(page)).toBeHidden();
  await expect(first).toBeFocused();
});

test("the flow strip: the steps left to right, the open run marked, the verdict as the agent's claim; a step opens its run", async ({
  page,
}) => {
  await openPage(page);
  await openStep(page, "second review, round 1 · ");
  const steps = strip(page).getByRole("listitem");
  await expect(steps).toHaveCount(4);
  await expect(steps.nth(0)).toContainText("implementer");
  await expect(steps.nth(0)).toContainText("Finished");
  await expect(steps.nth(0)).toContainText("20m");
  await expect(steps.nth(1)).toContainText("verdict: changes (the agent's claim)");
  await expect(steps.nth(2)).toContainText("fix round 1");
  await expect(steps.nth(3)).toContainText("Running");
  await expect(steps.nth(3)).toHaveAttribute("aria-current", "step");
  // the implementer's card opens its run: the strip stays, the mark moves
  await steps.nth(0).getByRole("button").click();
  await expect(strip(page).getByRole("listitem").nth(0)).toHaveAttribute("aria-current", "step");
  await expect(strip(page).getByRole("listitem").nth(3)).not.toHaveAttribute("aria-current", "step");
  await expect(strip(page).getByRole("listitem").nth(3).getByRole("button")).toBeVisible();
});

test("no project name at semi or full in the tree or the strip, in text or attributes", async ({ page }) => {
  await openPage(page);
  await openStep(page, "second review, round 1 · ");
  await openAllFolds(page.getByRole("region", { name: "Run details" })); // s4-ui: the scan sees every section again
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    await expect(liveTree(page).getByRole("img", { name: "hidden" }).first()).toBeVisible();
    await expect(strip(page)).toBeVisible();
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, PROJECTS)).toEqual([]);
  }
  await setPrivacy(page, "off");
});

test("the grid's tree starts closed and opens by its toggle", async ({ page }) => {
  await openApp(page);
  await openAgentsGrid(page);
  const tree = page.getByRole("tree", { name: "Live agents" });
  await expect(tree).toBeVisible();
  await expect(tree.locator('[role="treeitem"][aria-expanded="true"]')).toHaveCount(0);
  const closed = tree.locator(CLOSED_TOGGLE).first();
  await closed.click();
  await expect(tree.locator('[role="treeitem"][aria-expanded="true"]')).toHaveCount(1);
});

for (const theme of ["dark", "light"] as const) {
  test(`axe finds nothing serious or critical with the tree and the strip (${theme})`, async ({ page }) => {
    await openPage(page, theme);
    expect(await axeProblems(page)).toEqual([]);
    await openStep(page, "second review, round 1 · ");
    expect(await axeProblems(page)).toEqual([]);
  });

  test(`shots: the tree and the strip (${theme})`, async ({ page }) => {
    await openPage(page, theme, { width: 1440, height: 1000 });
    await page.waitForTimeout(600); // the number animations settle
    await board(page).screenshot({ path: path.join(SHOTS, `tree-${theme}.png`), animations: "disabled" });
    await openStep(page, "second review, round 1 · ");
    await page.waitForTimeout(300);
    await shot(page, `strip-${theme}`);
  });
}

test("at phone width the page never scrolls sideways; the strip scrolls in its own box", async ({ page }) => {
  await openPage(page); // (at phone width the sidebar is a menu: open the page first, then narrow it)
  await page.setViewportSize({ width: 375, height: 812 });
  await expect(liveTree(page)).toBeVisible();
  expect(page.viewportSize()?.width).toBe(375);
  const sideways = () =>
    page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth);
  expect(await sideways()).toBe(false);
  await page.waitForTimeout(300);
  await board(page).screenshot({ path: path.join(SHOTS, "tree-phone.png"), animations: "disabled" });
  await openStep(page, "second review, round 1 · ");
  await strip(page).scrollIntoViewIfNeeded();
  expect(await sideways()).toBe(false);
  const box = await strip(page).evaluate((el) => ({ scroll: el.scrollWidth, client: el.clientWidth }));
  expect(box.scroll).toBeGreaterThan(box.client); // four steps do not fit 375 px: the box scrolls, not the page
  await page.waitForTimeout(300);
  await shot(page, "strip-phone");
});
