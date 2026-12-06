import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { openAllFolds } from "./helpers/folds";
import { expectNoPrivateText, findLeaks, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// B8b against the demo server (tools/demo_agents.py b8b_events): a script loop that reported through the ingest channel
// (two ended iterations with client scores; the loop itself idle on the board), and a pipeline under Recent pipelines
// whose review passed and whose stage-end checks then ran and passed. Run details shows the
// scores (numbers and names, each with its source) and the checks (each command's argv, exit code, time and counts).
const SHOTS = shotsDir("s4-b8b");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
// what the scores name: masked like titles from semi up
const NAMES = ["calendar eval loop", "iteration 1", "calendar-v1", "weekday meetings", "DemoProject Vega"];
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const detail = (page: Page) => page.getByRole("region", { name: "Run details" });
const strip = (page: Page) => detail(page).getByRole("region", { name: "Pipeline steps, left to right" });
const recent = (page: Page) => page.getByRole("tree", { name: "Recent pipelines" });
const live = (page: Page) => page.getByRole("tree", { name: "Live agents" });
const fold = (scope: Locator, title: string) =>
  scope
    .getByRole("region", { name: title, exact: true })
    .getByRole("button", { name: new RegExp(`^${title}`) });

test.afterEach(async ({ request }) => {
  // put the demo store back (and forget any launch), so no later spec sees what this one changed
  expect((await request.post(`${DEMO}/api/demo/agents/reset-launches`, { headers: ORIGIN })).ok()).toBe(true);
  expect((await request.post(`${DEMO}/api/demo/agents/reset`, { headers: ORIGIN })).ok()).toBe(true);
});

async function openPage(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme });
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(live(page)).toBeVisible();
}

async function openChecksRun(page: Page) {
  await page.getByRole("button", { name: /recent pipeline/ }).click(); // the folded line, collapsed at first
  // open the pipeline's steps (implementer, then its review, under which the checks run sits)
  const closed = recent(page).locator("[role=treeitem][aria-expanded=false]");
  for (let i = 0; i < 4 && (await closed.count()) > 0; i++) {
    await closed.first().locator("button[aria-hidden]").first().click(); // its open/close toggle
  }
  const item = recent(page).getByRole("treeitem").filter({ hasText: "stage-end checks" }).last();
  await item.getByRole("button", { name: "Run details" }).first().click();
  await expect(detail(page).getByRole("region", { name: "Checks", exact: true })).toBeVisible();
}

async function openIteration(page: Page) {
  const loop = live(page).getByRole("treeitem").filter({ hasText: "calendar eval loop" }).first();
  await loop.getByRole("button", { name: "Run details" }).first().click();
  const children = detail(page).getByRole("region", { name: "Subagents and side sessions", exact: true });
  await expect(children).toContainText("iteration 1");
  await expect(children).toContainText("iteration · No project · Script");
  await children
    .getByRole("listitem")
    .filter({ hasText: "iteration 1" })
    .getByRole("button", { name: "Run details" })
    .click();
  await expect(detail(page).getByRole("region", { name: "Scores", exact: true })).toBeVisible();
}

test("the stage-end checks run: the checks chip, each command, the dashboard score and the flow strip", async ({
  page,
}) => {
  await openPage(page);
  await openChecksRun(page);
  const panel = detail(page);
  await expect(panel.locator("[data-run-summary] [data-chip=checks]")).toHaveText("checks pass");
  const checks = panel.getByRole("region", { name: "Checks", exact: true });
  await expect(fold(panel, "Checks")).toHaveAttribute("aria-expanded", "true"); // open by default
  for (const name of ["install", "pytest", "verify", "e2e"])
    await expect(checks.locator(`[data-command=${name}]`)).toBeVisible();
  await expect(checks.locator("[data-command=pytest]")).toContainText("python -m pytest -q");
  await expect(checks.locator("[data-command=pytest]")).toContainText("passed 1234 · skipped 3");
  await expect(checks.locator("[data-command=verify]")).toContainText("exit 0");
  await expect(checks.locator("[data-command=install]")).toContainText("(setup)");
  // the launch facts of a script: no turns, no mode, no denied calls
  const facts = panel.getByRole("region", { name: "Launched by Mission Control" });
  await expect(facts).toContainText("the any-command class");
  await expect(facts.getByText("Turns", { exact: true })).toHaveCount(0);
  // Scores: closed by default, its summary the metrics and the checks
  const scores = fold(panel, "Scores");
  await expect(scores).toHaveAttribute("aria-expanded", "false");
  await expect(scores).toContainText("7 metrics · checks 3/3 pass");
  await scores.click();
  const row = panel.locator("[data-score-source=dashboard]");
  await expect(row).toContainText("dashboard");
  await expect(row).toContainText("parsed from the run's own output");
  await expect(row.locator("[data-check=verify]")).toHaveText("verify pass");
  await expect(row.locator("[data-check=pytest]")).toHaveText("pytest pass");
  // the flow strip: implementer, review (pass), stage-end checks (pass)
  await expect(strip(page)).toContainText("stage-end checks");
  await expect(strip(page).locator("[data-checks=pass]")).toHaveText("checks: pass");
  await shot(page, "checks-run-dark");
});

test("a script loop's iteration: client scores labelled self-reported, the holdout uses", async ({
  page,
}) => {
  await openPage(page);
  await openIteration(page);
  const panel = detail(page);
  await fold(panel, "Scores").click();
  const rows = panel.locator("[data-score-source=client]");
  await expect(rows).toHaveCount(2);
  await expect(rows.first()).toContainText("script (self-reported)");
  await expect(rows.first()).toContainText("calendar-v1");
  await expect(panel.getByText(/Holdout uses: calendar-v1 2026-11 ×1/)).toBeVisible();
  await expect(panel.locator("[data-check=no_overlap]").first()).toBeVisible();
  await shot(page, "iteration-scores-dark");
});

test("the privacy scan passes at semi and full with the scores and checks open", async ({ page }) => {
  await openPage(page);
  await openChecksRun(page);
  await openAllFolds(detail(page));
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    await expect(detail(page).getByRole("region", { name: "Checks", exact: true })).toBeVisible();
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, NAMES)).toEqual([]);
  }
  await setPrivacy(page, "off");
  await openIteration(page);
  await openAllFolds(detail(page));
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    await expect(detail(page).getByText("dataset hidden").first()).toBeVisible();
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, NAMES)).toEqual([]);
  }
  await setPrivacy(page, "off");
});

for (const theme of ["dark", "light"] as const)
  test(`axe finds nothing serious or critical in the scores and checks (${theme})`, async ({ page }) => {
    await openPage(page, theme);
    await openChecksRun(page);
    await openAllFolds(detail(page));
    const results = await new AxeBuilder({ page }).analyze();
    const serious = results.violations
      .filter((v) => v.impact === "serious" || v.impact === "critical")
      .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
    expect(serious).toEqual([]);
    if (theme === "light") await shot(page, "checks-run-light");
  });
