import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { openApp } from "./helpers/app";
import { setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// B5 + B6a: the Agents page on the demo data (tools/demo_agents.py). In a browser there is no Rust side, so Open in Claude
// goes to the recording stand-in (`globalThis.__mcSessions`): nothing is ever opened, the spec reads the id it was given.
const SHOTS = shotsDir("s4-b5-b6a");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const agentsEntry = (page: Page) => nav(page).getByRole("button", { name: /^Agents/ });
const board = (page: Page) => page.getByRole("region", { name: "Running now" });
const detail = (page: Page) => page.getByRole("region", { name: "Run details" });
const DESKTOP_RX = /^local_[0-9a-f-]{36}$/;

async function openPage(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme });
  await agentsEntry(page).click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(board(page).getByRole("tree", { name: "Live agents" })).toBeVisible();
}

const opened = (page: Page) => page.evaluate(() => globalThis.__mcSessions?.opened ?? []);

/** s4-ui: opens a fold of the run detail (its heading button is named by its title, then its summary while closed). */
async function openFold(panel: Locator, title: string) {
  const toggle = panel
    .getByRole("region", { name: title, exact: true })
    .getByRole("button", { name: new RegExp(`^${title}`) })
    .first();
  if ((await toggle.getAttribute("aria-expanded")) !== "true") await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
}
const FOLDS = [
  "Status history",
  "Tools",
  "Tokens and cost",
  "Subagents and side sessions",
  "Permission decisions",
] as const;
/** s4-ui: the Older card starts closed; its toggle is named "Older" and its count. */
async function openOlder(page: Page) {
  const toggle = page.getByRole("button", { name: /^Older \d+$/ });
  if ((await toggle.getAttribute("aria-expanded")) !== "true") await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
}

test("the Agents entry opens the page: Needs you, Running now and Older; the grid preset is one click away", async ({
  page,
}) => {
  await openPage(page);
  await expect(agentsEntry(page)).toHaveAttribute("aria-current", "page");
  await openOlder(page); // s4-ui: closed by default
  for (const name of ["Needs you", "Running now", "Older"])
    await expect(page.getByRole("region", { name })).toBeVisible();
  await expect(page.getByRole("region", { name: "Needs you" }).getByRole("listitem")).toHaveCount(3);
  await expect(page.getByRole("button", { name: "Edit layout" })).toHaveCount(0);
  await page.getByRole("button", { name: "Grid layout" }).click();
  for (const name of ["Agents", "Needs attention", "Agent usage"])
    await expect(page.getByRole("region", { name })).toBeVisible();
  await expect(agentsEntry(page)).toHaveAttribute("aria-current", "page");
});

test("a run's details: its history, tools, cost, subagents and decisions; Escape closes them", async ({
  page,
}) => {
  await openPage(page);
  const row = board(page).getByRole("treeitem").filter({ hasText: "Refactor the demo parser" }).first();
  await row.getByRole("button", { name: "Run details" }).first().click();
  const panel = detail(page);
  await expect(panel).toBeVisible();
  for (const name of FOLDS) {
    await openFold(panel, name); // s4-ui: the sections are folds now
    await expect(panel.getByRole("region", { name })).toBeVisible();
  }
  await expect(panel.getByRole("region", { name: "Tools" })).toContainText("Read");
  await expect(panel.getByRole("region", { name: "Tools" })).toContainText(/Tool #[0-9a-f]{6}/);
  await expect(
    panel.getByRole("region", { name: "Subagents and side sessions" }).getByRole("listitem"),
  ).not.toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(row.getByRole("button", { name: "Run details" }).first()).toBeFocused();
});

test("the arrows move between runs and Enter opens one", async ({ page }) => {
  await openPage(page);
  // B6b: Running now is a tree (a roving tabindex on its items; the row buttons are out of the tab order)
  const items = board(page).getByRole("treeitem");
  await items.first().focus();
  await page.keyboard.press("ArrowDown");
  await expect(items.nth(1)).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(detail(page)).toBeVisible();
});

test("Open in Claude hands the row's desktop id to the opener; the CLI run has no button", async ({
  page,
}) => {
  await openPage(page);
  const row = board(page).getByRole("treeitem").filter({ hasText: "Refactor the demo parser" }).first();
  await row.getByRole("button", { name: "Open in Claude" }).first().click();
  const ids = await opened(page);
  expect(ids).toHaveLength(1);
  expect(ids[0]).toMatch(DESKTOP_RX);
  // every Open button is on a row with a desktop id: fewer buttons than runs (the CLI and Antigravity runs have none)
  const opens = await board(page).getByRole("button", { name: "Open in Claude" }).count();
  const runs = await page.locator("[data-run-details]").count();
  expect(opens).toBeGreaterThan(0);
  expect(opens).toBeLessThan(runs);
});

test("without the claude:// handler the button becomes Copy session name, with the note", async ({
  page,
  context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await openPage(page);
  await page.evaluate(() => {
    globalThis.__mcSessions = { opened: [], answer: "unsupported" };
  });
  const row = board(page).getByRole("treeitem").filter({ hasText: "Refactor the demo parser" }).first();
  await row.getByRole("button", { name: "Open in Claude" }).first().click();
  const copy = row.getByRole("button", { name: "Copy session name" }).first();
  await expect(copy).toBeVisible();
  await copy.click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("Refactor the demo parser");
});

test("at privacy full the detail names no tool and offers no jump", async ({ page }) => {
  await openPage(page);
  await setPrivacy(page, "full");
  await page.locator("[data-run-details]").first().click();
  const panel = detail(page);
  await openFold(panel, "Tools");
  await expect(panel.getByRole("region", { name: "Tools" })).toContainText("All tools (names hidden)");
  await expect(panel.getByRole("button", { name: "Open in Claude" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Open in Claude" })).toHaveCount(0);
});

test("HC-app: the page and the grid switch both ways, the entry opens the last choice, and a reload keeps it", async ({
  page,
}) => {
  await openPage(page);
  const grid = page.getByRole("button", { name: "Grid layout" });
  const back = page.getByRole("button", { name: "Agents page" });
  await grid.click();
  await expect(page.getByRole("region", { name: "Needs attention" })).toBeVisible();
  await expect(back).toBeVisible();
  await expect(back).toBeFocused(); // the focus moves to the counterpart switch, not to <body>
  await expect(grid).toHaveCount(0);
  // another layout and back: the grid; a reload on the grid stays on it (the active layout is remembered)
  await nav(page).getByRole("button", { name: "Focus", exact: true }).click();
  await agentsEntry(page).click();
  await expect(back).toBeVisible();
  await page.reload();
  await expect(back).toBeVisible();
  await expect(agentsEntry(page)).toHaveAttribute("aria-current", "page");
  expect(await axeProblems(page)).toEqual([]);
  // the keyboard: focus the switch and press Enter
  await back.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(grid).toBeFocused();
  // another layout and back: the page; a reload on the page comes back to it
  await nav(page).getByRole("button", { name: "Focus", exact: true }).click();
  await agentsEntry(page).click();
  await expect(grid).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(grid).toBeVisible();
  // a reload anywhere else is not the page
  await nav(page).getByRole("button", { name: "Focus", exact: true }).click();
  await page.reload();
  await expect(page.getByRole("heading", { level: 1, name: "Focus" })).toBeVisible();
});

/** What axe finds serious or critical on the page now (as shell.spec.ts checks the other views). */
async function axeProblems(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page }).analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

for (const theme of ["dark", "light"] as const) {
  test(`axe finds nothing serious or critical on the Agents page and an open run detail (${theme})`, async ({
    page,
  }) => {
    await openPage(page, theme);
    await expect(page.getByRole("region", { name: "Needs you" }).getByRole("listitem")).toHaveCount(3);
    await openOlder(page); // s4-ui: the Older card (its list shows once the card is open)
    await expect(page.getByRole("region", { name: "Older" }).getByRole("tree")).toBeVisible();
    expect(await axeProblems(page)).toEqual([]);
    const row = board(page).getByRole("treeitem").filter({ hasText: "Refactor the demo parser" }).first();
    await row.getByRole("button", { name: "Run details" }).first().click();
    await expect(detail(page).getByRole("region", { name: "Subagents and side sessions" })).toBeVisible();
    expect(await axeProblems(page)).toEqual([]); // the folds closed (the default)
    for (const name of FOLDS) await openFold(detail(page), name);
    expect(await axeProblems(page)).toEqual([]); // and every fold open
  });
}

for (const theme of ["dark", "light"] as const) {
  test(`shots: the Agents page and a run's details (${theme})`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 1000 });
    await openPage(page, theme);
    await page.waitForTimeout(600); // the number animations settle
    await shot(page, `agents-page-${theme}`);
    const row = board(page).getByRole("treeitem").filter({ hasText: "Refactor the demo parser" }).first();
    await row.getByRole("button", { name: "Run details" }).first().click();
    await expect(detail(page).getByRole("region", { name: "Permission decisions" })).toBeVisible();
    await page.waitForTimeout(300);
    await shot(page, `run-detail-${theme}`);
  });
}
