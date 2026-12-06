import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { openAllFolds } from "./helpers/folds";
import { expectNoPrivateText, findLeaks, setPrivacy } from "./helpers/privacy";
import { openSettingsTab, type SettingsTabName } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// s4-ui (docs/briefs/s4-ui-tidy.md) against the demo server: Run details as a summary card plus folds, Launched grouped
// and folded, Settings in tabs (a dropdown on a phone), and the Agents page's cards with counts and the jump row.
//
// Launched needs many launches to show its grouping. Its list is the demo LAUNCHER's records, not store events (and the
// answer is signed, so a test cannot swap it), so the demo plants them: POST /api/demo/agents/plant-launches puts 50
// records in the demo launcher (tools/demo_agents.py s4ui_records), and the launch reset after each test forgets them.
// No Details, Stop or Resume button of those launches is pressed (their runs are not in the demo store).
const SHOTS = shotsDir("s4-ui");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const board = (page: Page) => page.getByRole("region", { name: "Running now" });
const detail = (page: Page) => page.getByRole("region", { name: "Run details" });
const launched = (page: Page) => page.getByRole("region", { name: "Launched", exact: true });
const PHONE = { width: 375, height: 812 };
const RUN = "Refactor the demo parser";
const TABS: SettingsTabName[] = ["General", "Data sources", "Agents", "Notifications", "Launch & approvals"];
/** The planted launches (tools/demo_agents.py S4UI_COUNTS): 50 in all. */
const COUNTS = { live: 1, newPipe: 3, oldPipe: 2, smoke: 34, implementer: 10 };

async function plantLaunches(page: Page): Promise<void> {
  const answer = await page.request.post(`${DEMO}/api/demo/agents/plant-launches`, { headers: ORIGIN });
  expect(await answer.json()).toEqual({ ok: true, planted: 50 });
}

test.afterEach(async ({ request }) => {
  // forget the planted launches, so no later spec sees them (tools/demo_agents.py demo_reset_launches)
  const reset = await request.post(`${DEMO}/api/demo/agents/reset-launches`, { headers: ORIGIN });
  expect(reset.ok()).toBe(true);
});

/** A template group inside Earlier launches (a fold whose heading button is named "<template> (<n>)"); the last match
 * is the innermost (the Earlier fold holds it too). */
const templateGroup = (region: Locator, title: string) =>
  region
    .locator("[data-fold]")
    .filter({ has: region.page().getByRole("button", { name: title, exact: true }) })
    .last();

/* --- helpers -------------------------------------------------------------------------------------------------------- */

async function openAgentsPage(
  page: Page,
  theme: "dark" | "light" = "dark",
  viewport = { width: 1440, height: 980 },
) {
  await openApp(page, { theme, viewport });
  if (viewport.width <= 720) {
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("menuitem", { name: "Agents" }).click();
  } else
    await nav(page)
      .getByRole("button", { name: /^Agents/ })
      .click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(board(page).getByRole("tree", { name: "Live agents" })).toBeVisible();
}

async function openRun(page: Page) {
  const row = board(page).getByRole("treeitem").filter({ hasText: RUN }).first();
  await row.getByRole("button", { name: "Run details" }).first().click();
  await expect(detail(page)).toBeVisible();
}

/** A fold's heading button: named by its title, then (while closed) its summary. */
const foldToggle = (scope: Locator, title: string) =>
  scope
    .getByRole("region", { name: title, exact: true })
    .getByRole("button", { name: new RegExp(`^${title.replace(/[()]/g, "\\$&")}`) })
    .first();

async function setFold(toggle: Locator, open: boolean) {
  if ((await toggle.getAttribute("aria-expanded")) !== String(open)) await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", String(open));
}

const FOLDS_CLOSED = ["Status history", "Tools", "Tokens and cost", "Permission decisions"];
const FOLDS_OPEN = ["Subagents and side sessions"];

/** Serious or critical axe findings on the whole page (as agents-page.spec.ts checks it). */
async function axeProblems(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page }).analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

/** Every axe finding inside `include` (the parts this step built). */
async function axeAll(page: Page, include: string): Promise<string[]> {
  const results = await new AxeBuilder({ page }).include(include).analyze();
  return results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

async function noSidewaysScroll(page: Page) {
  const found = await page.evaluate(() => {
    const width = document.documentElement.clientWidth;
    // the outermost elements that stick out on the right (named for the failure message only)
    const clipped = (el: HTMLElement) => {
      for (let up = el.parentElement; up !== null; up = up.parentElement)
        if (getComputedStyle(up).overflowX !== "visible") return true;
      return false;
    };
    const out = [...document.querySelectorAll<HTMLElement>("body *")]
      .filter((el) => el.getBoundingClientRect().right > width + 1 && !clipped(el))
      .slice(0, 5)
      .map(
        (el) =>
          `${el.tagName.toLowerCase()}.${el.className}: ${String(Math.round(el.getBoundingClientRect().right))}`,
      );
    return { sideways: document.documentElement.scrollWidth - width, out };
  });
  expect(found.sideways, found.out.join("; ")).toBeLessThanOrEqual(0);
}

/* --- Run details ---------------------------------------------------------------------------------------------------- */

test("Run details: the summary card first, then folds; the big lists start closed with a summary", async ({
  page,
}) => {
  await openAgentsPage(page);
  await openRun(page);
  const panel = detail(page);
  const summary = panel.locator("[data-run-summary]");
  await expect(summary).toContainText(RUN);
  await expect(summary).toContainText("run id");
  await expect(summary).toContainText(/started/i);
  await expect(summary.getByRole("button", { name: "Show in list" })).toBeVisible();
  for (const title of FOLDS_CLOSED) {
    const toggle = foldToggle(panel, title);
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(toggle).not.toHaveAttribute("aria-controls");
    // the summary shows in the closed button's name (more than the title alone)
    expect(((await toggle.textContent()) ?? "").replace(/[▸▾]/g, "").trim().length).toBeGreaterThan(
      title.length,
    );
  }
  await expect(foldToggle(panel, "Tools")).toHaveAccessibleName(/^Tools \d+ calls?/);
  for (const title of FOLDS_OPEN) {
    const toggle = foldToggle(panel, title);
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    const controls = await toggle.getAttribute("aria-controls");
    expect(controls).toBeTruthy();
    await expect(page.locator(`[id="${String(controls)}"]`)).toBeVisible();
  }
  // nothing lost: every fold opens to its content
  for (const title of FOLDS_CLOSED) await setFold(foldToggle(panel, title), true);
  await expect(panel.getByRole("region", { name: "Tools" })).toContainText("Read");
  await expect(panel.getByRole("region", { name: "Tools" })).toContainText(/Tool #[0-9a-f]{6}/);
  await expect(
    panel.getByRole("region", { name: "Status history", exact: true }).getByRole("row"),
  ).not.toHaveCount(0);
  await expect(
    panel.getByRole("region", { name: "Subagents and side sessions" }).getByRole("listitem"),
  ).not.toHaveCount(0);
});

test("Run details: the folds work from the keyboard and are remembered across a reload", async ({ page }) => {
  await openAgentsPage(page);
  await openRun(page);
  const tools = foldToggle(detail(page), "Tools");
  await tools.focus();
  await page.keyboard.press("Enter");
  await expect(tools).toHaveAttribute("aria-expanded", "true");
  await expect(tools).toBeFocused();
  await page.keyboard.press("Space");
  await expect(tools).toHaveAttribute("aria-expanded", "false");
  await page.keyboard.press("Enter");
  await expect(tools).toHaveAttribute("aria-expanded", "true");
  await page.reload();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await openRun(page);
  await expect(foldToggle(detail(page), "Tools")).toHaveAttribute("aria-expanded", "true");
  await expect(foldToggle(detail(page), "Status history")).toHaveAttribute("aria-expanded", "false");
});

test("Run details: Show in list moves the focus to the run's row", async ({ page }) => {
  await openAgentsPage(page);
  await openRun(page);
  await detail(page).getByRole("button", { name: "Show in list" }).click();
  await expect
    .poll(() =>
      page.evaluate(
        () => document.activeElement?.closest("[role=treeitem]")?.getAttribute("data-run-item") ?? "",
      ),
    )
    .not.toBe("");
  const focused = await page.evaluate(
    () =>
      document.activeElement?.closest("[role=treeitem]")?.querySelector("[data-tree-names]")?.textContent ??
      "",
  );
  expect(focused).toContain(RUN);
});

/* --- Launched ------------------------------------------------------------------------------------------------------- */

test("Launched: live first, pipelines folded by age, the rest under Earlier launches by template; each launch once", async ({
  page,
}) => {
  await plantLaunches(page);
  await openAgentsPage(page);
  const region = launched(page);
  await expect(region.getByRole("heading", { name: "Live now (1)" })).toBeVisible();
  // the folds in order: the recent pipeline (open), the two-day-old one (closed, with its summary), Earlier (closed)
  const folds = region.locator("[data-fold]");
  const toggleOf = (fold: Locator) => fold.getByRole("button").first();
  const newPipe = toggleOf(folds.nth(0));
  const oldPipe = toggleOf(folds.nth(1));
  await expect(newPipe).toHaveAttribute("aria-expanded", "true");
  await expect(folds.nth(0).locator("tbody tr")).toHaveCount(COUNTS.newPipe);
  await expect(oldPipe).toHaveAttribute("aria-expanded", "false");
  await expect(oldPipe).toHaveAccessibleName(/2 steps · last verdict changes \(agent's claim\)$/);
  await expect(toggleOf(folds.nth(2))).toHaveAccessibleName(
    /^Earlier launches \(44 of the newest 50\) smoke \(34\)/,
  );
  await expect(toggleOf(folds.nth(2))).toHaveAttribute("aria-expanded", "false");
  const rowsShown = region.locator("tr[data-launch]");
  await expect(rowsShown).toHaveCount(COUNTS.live + COUNTS.newPipe);
  // closing the recent pipeline shows its summary
  await setFold(newPipe, false);
  await expect(newPipe).toHaveAccessibleName(/3 steps · last verdict pass \(agent's claim\)$/);
  await setFold(newPipe, true);

  // the old pipeline and Earlier open; Earlier's template groups show five rows each and "Show N more"
  await setFold(oldPipe, true);
  await expect(folds.nth(1).locator("tbody tr")).toHaveCount(COUNTS.oldPipe);
  const earlier = region.getByRole("button", { name: /^Earlier launches/ });
  await setFold(earlier, true);
  const smoke = templateGroup(region, `smoke (${String(COUNTS.smoke)})`);
  await expect(smoke.locator("tbody tr")).toHaveCount(5);
  await shot(page, "launched-earlier-open-dark");
  const more = smoke.getByRole("button", { name: `Show ${String(COUNTS.smoke - 5)} more` });
  await more.click();
  await expect(smoke.locator("tbody tr")).toHaveCount(COUNTS.smoke);
  // the focus goes to the first row the button showed (not lost to <body>)
  await expect
    .poll(() =>
      smoke
        .locator("tbody tr")
        .nth(5)
        .evaluate((row) => row.contains(document.activeElement)),
    )
    .toBe(true);
  const implementer = templateGroup(region, `implementer (${String(COUNTS.implementer)})`);
  await expect(implementer.locator("tbody tr")).toHaveCount(5);
  await implementer.getByRole("button", { name: `Show ${String(COUNTS.implementer - 5)} more` }).click();
  await expect(implementer.locator("tbody tr")).toHaveCount(COUNTS.implementer);
  // nothing lost: all 50, each once
  const ids = await rowsShown.evaluateAll((rows) => rows.map((r) => r.getAttribute("data-launch")));
  expect(ids).toHaveLength(50);
  expect(new Set(ids).size).toBe(50);
});

test("Launched: the Settings → Launch & approvals link opens that tab", async ({ page }) => {
  await plantLaunches(page);
  await openAgentsPage(page);
  const alert = launched(page).locator("[data-settings-unapproved]");
  await expect(alert).toContainText("Settings → Launch & approvals");
  await alert.getByRole("button", { name: "Settings → Launch & approvals" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Settings" })).toBeVisible();
  await expect(page.getByRole("tab", { name: "Launch & approvals" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  await expect(page.getByRole("tab", { name: "Launch & approvals" })).toBeFocused();
  await expect(page.getByRole("region", { name: "Launch", exact: true })).toBeVisible();
});

/* --- Settings ------------------------------------------------------------------------------------------------------- */

test("Settings: tabs on the left, one tab stop, the arrows choose, and the last tab is remembered", async ({
  page,
}) => {
  await openApp(page);
  await openSettingsTab(page, "General");
  const list = page.getByRole("tablist", { name: "Settings sections" });
  await expect(list).toHaveAttribute("aria-orientation", "vertical");
  await expect(list.getByRole("tab")).toHaveText(TABS);
  const tab = (name: SettingsTabName) => page.getByRole("tab", { name, exact: true });
  await expect(page.getByRole("radiogroup", { name: "Theme" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Data sources" })).toHaveCount(0); // its panel is hidden
  await tab("General").focus();
  await page.keyboard.press("ArrowDown");
  await expect(tab("Data sources")).toBeFocused();
  await expect(tab("Data sources")).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("tabpanel", { name: "Data sources" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Data sources" }).getByText("Live")).toHaveCount(6);
  await expect(page.getByRole("radiogroup", { name: "Theme" })).toHaveCount(0);
  // one tab stop: only the chosen tab is in the tab order
  for (const name of TABS)
    await expect(tab(name)).toHaveAttribute("tabindex", name === "Data sources" ? "0" : "-1");
  await page.keyboard.press("End");
  await expect(tab("Launch & approvals")).toBeFocused();
  await expect(page.getByRole("region", { name: "Launch", exact: true })).toBeVisible();
  await expect(
    page.locator("section", { has: page.getByRole("heading", { name: "Security" }) }),
  ).toBeVisible();
  await page.keyboard.press("Home");
  await expect(tab("General")).toBeFocused();
  await page.keyboard.press("ArrowUp"); // wraps
  await expect(tab("Launch & approvals")).toBeFocused();
  await page.keyboard.press("ArrowUp");
  await expect(tab("Notifications")).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("switch", { name: "Spending fast" })).toBeVisible();
  await page.reload();
  await page.locator("aside").getByRole("button", { name: "Settings", exact: true }).click();
  await expect(tab("Notifications")).toHaveAttribute("aria-selected", "true");
  for (const name of TABS) {
    await openSettingsTab(page, name);
    await expect(page.getByRole("tabpanel", { name })).toBeVisible();
    await expect(page.getByRole("tabpanel")).toHaveCount(1);
  }
});

test("Settings at phone width: a Section dropdown above the panel, and no sideways scroll on any section", async ({
  page,
}) => {
  await openApp(page, { viewport: PHONE });
  await openSettingsTab(page, "General");
  await expect(page.getByRole("tablist")).toHaveCount(0);
  const pick = page.getByRole("combobox", { name: "Section" });
  await expect(pick.locator("option")).toHaveText(TABS);
  for (const name of TABS) {
    await openSettingsTab(page, name);
    await expect(page.getByRole("group", { name })).toBeVisible();
    await noSidewaysScroll(page);
  }
  await expect(page.getByRole("region", { name: "Launch", exact: true })).toBeVisible();
});

/* --- the Agents page ------------------------------------------------------------------------------------------------ */

test("the Agents page: cards with counts, the jump row opens and focuses a card, and the choice is remembered", async ({
  page,
}) => {
  await openAgentsPage(page);
  const jump = page.getByRole("navigation", { name: "Agents page sections" });
  await expect(jump.getByRole("link")).toHaveText([
    /^Needs you \d+$/,
    /^Running \d+$/,
    /^Launched \d+$/,
    /^Older \d+$/,
  ]);
  const older = page.getByRole("button", { name: /^Older \d+$/ });
  await expect(older).toHaveAttribute("aria-expanded", "false");
  await expect(page.getByRole("region", { name: "Older" })).toHaveCount(0);
  await jump.getByRole("link", { name: /^Older/ }).click();
  await expect(older).toHaveAttribute("aria-expanded", "true");
  await expect(page.getByRole("region", { name: "Older" })).toBeVisible();
  await expect(page.getByRole("heading", { level: 2, name: /^Older \d+$/ })).toBeFocused();
  // (review R5) one heading per card: the card's own title steps aside for the toggle, never a second heading
  for (const name of ["Needs you", "Running now", "Older"]) {
    await expect(page.getByRole("heading", { level: 2, name: new RegExp(`^${name}`) })).toHaveCount(1);
    const box = await page.getByRole("heading", { level: 2, name: new RegExp(`^${name}`) }).boundingBox();
    expect(box?.height ?? 0).toBeGreaterThan(0);
  }
  // a card closes from its heading button; its count stays in view
  const running = page.getByRole("button", { name: /^Running now \d+$/ });
  await running.click();
  await expect(running).toHaveAttribute("aria-expanded", "false");
  await expect(page.getByRole("tree", { name: "Live agents" })).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(page.getByRole("button", { name: /^Running now \d+$/ })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
  await expect(page.getByRole("button", { name: /^Older \d+$/ })).toHaveAttribute("aria-expanded", "true");
  await page.getByRole("button", { name: /^Running now \d+$/ }).click();
  await expect(page.getByRole("tree", { name: "Live agents" })).toBeVisible();
});

/* --- privacy -------------------------------------------------------------------------------------------------------- */

test("privacy semi and full: nothing private in the summary card, the fold summaries, the pipeline folds or Earlier", async ({
  page,
}) => {
  await plantLaunches(page);
  await openAgentsPage(page);
  await page.getByRole("button", { name: /^Older \d+$/ }).click();
  await openRun(page);
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    // closed folds first (their one-line summaries), then every fold open (Run details, the pipelines, Earlier)
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, [RUN])).toEqual([]);
    await openAllFolds(page.locator("main"));
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, [RUN])).toEqual([]);
  }
  await setPrivacy(page, "off");
});

/* --- axe and the screenshots ---------------------------------------------------------------------------------------- */

for (const theme of ["dark", "light"] as const) {
  test(`axe (${theme}): the folds, the Launched groups, the jump row and every Settings tab`, async ({
    page,
  }) => {
    await plantLaunches(page);
    await openAgentsPage(page, theme);
    await page.getByRole("button", { name: /^Older \d+$/ }).click();
    await setFold(launched(page).getByRole("button", { name: /^Earlier launches/ }), true);
    expect(await axeProblems(page)).toEqual([]);
    expect(await axeAll(page, "nav[aria-label='Agents page sections']")).toEqual([]);
    await openRun(page);
    expect(await axeAll(page, "[data-run-summary]")).toEqual([]);
    for (const title of FOLDS_CLOSED) await setFold(foldToggle(detail(page), title), true);
    expect(await axeProblems(page)).toEqual([]);
    expect(await axeAll(page, "[data-fold]")).toEqual([]);
    for (const name of TABS) {
      await openSettingsTab(page, name);
      expect(await axeProblems(page), name).toEqual([]);
    }
    expect(await axeAll(page, "[role=tablist]")).toEqual([]);
  });

  test(`shots (${theme}): the Agents page, Run details, Launched and Settings`, async ({ page }) => {
    await plantLaunches(page);
    await openAgentsPage(page, theme);
    await page.waitForTimeout(600); // the number animations settle
    await shot(page, `agents-page-${theme}`);
    await launched(page).scrollIntoViewIfNeeded();
    await launched(page).screenshot({
      path: path.join(SHOTS, `launched-${theme}.png`),
      animations: "disabled",
    });
    await page.evaluate(() => {
      window.scrollTo(0, 0);
    });
    await openRun(page);
    await page.waitForTimeout(300);
    await shot(page, `run-detail-${theme}`);
    await openSettingsTab(page, "Launch & approvals");
    await shot(page, `settings-launch-${theme}`);
    await openSettingsTab(page, "General");
    await shot(page, `settings-general-${theme}`);
  });
}

test("shots (phone): the Agents page, Run details, Launched and Settings at 375 px", async ({ page }) => {
  await plantLaunches(page);
  await openAgentsPage(page, "dark", PHONE);
  await noSidewaysScroll(page);
  await page.waitForTimeout(600);
  await shot(page, "agents-page-phone");
  await launched(page).scrollIntoViewIfNeeded();
  await launched(page).screenshot({ path: path.join(SHOTS, "launched-phone.png"), animations: "disabled" });
  await openRun(page);
  await noSidewaysScroll(page);
  await page.waitForTimeout(300);
  await shot(page, "run-detail-phone");
  await openSettingsTab(page, "Launch & approvals");
  await noSidewaysScroll(page);
  await shot(page, "settings-phone");
});
