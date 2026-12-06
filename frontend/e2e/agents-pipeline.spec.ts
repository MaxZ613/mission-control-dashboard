import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { approveLaunchSettings } from "./helpers/launch";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// B8a against the demo server (tools/demo_agents.py): the REAL launcher with demo layers. Its git answers from this
// checkout (the templates are pipeline-templates/*.json) and keeps the worktrees and snapshot commits as data; its
// "agents" end after a few seconds and write what a reviewer and a fix round would (a reviewer asks for changes in fix
// round 0 and passes after). Presence is B1's real verifier in demo mode: every step is its own demo Hello signature.
const SHOTS = shotsDir("s4-b8a");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const aside = (page: Page) => page.locator("aside");
const launched = (page: Page) => page.getByRole("region", { name: "Launched" });

async function enrolDemoKey(page: Page, theme: "dark" | "light") {
  await openApp(page, { theme });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
}

test.beforeEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

test.afterEach(async ({ request }) => {
  // s4-fix2: forget this test's launches and put the demo store back, so no later spec (agents-page's "Needs you" count,
  // its axe pass) sees a launched run, finished or still running (tools/demo_agents.py demo_reset_launches)
  const reset = await request.post(`${DEMO}/api/demo/agents/reset-launches`, { headers: ORIGIN });
  expect(reset.ok()).toBe(true);
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

async function axe(page: Page, include: string) {
  const result = await new AxeBuilder({ page }).include(include).analyze();
  expect(result.violations.map((v) => v.id)).toEqual([]);
}

async function openAgents(page: Page) {
  await aside(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(launched(page)).toBeVisible();
}

/** Approves the open launch dialog with the demo Hello and returns the new launch's row (the newest is first). */
async function approveAndFind(page: Page, title: string, before: string[]): Promise<Locator> {
  const dialog = page.getByRole("dialog", { name: title });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "Approve with Windows Hello" }).click();
  await expect(dialog).toBeHidden();
  const rows = launched(page).locator("tr[data-launch]");
  await expect
    .poll(
      async () => (await rows.evaluateAll((els) => els.map((e) => e.getAttribute("data-launch")))).length,
      {
        timeout: 15_000,
      },
    )
    .toBeGreaterThan(before.length);
  const ids = await rows.evaluateAll((els) => els.map((e) => e.getAttribute("data-launch") ?? ""));
  const id = ids.find((x) => !before.includes(x));
  expect(id).toBeTruthy();
  return launched(page).locator(`tr[data-launch="${String(id)}"]`);
}

async function rowIds(page: Page): Promise<string[]> {
  return launched(page)
    .locator("tr[data-launch]")
    .evaluateAll((els) => els.map((e) => e.getAttribute("data-launch") ?? ""));
}

async function nextStep(page: Page, row: Locator, dialogName: string, launchTitle: string): Promise<Locator> {
  const before = await rowIds(page);
  await row.getByRole("button", { name: /^Next step after/ }).click();
  const choose = page.getByRole("dialog", { name: dialogName });
  await expect(choose).toBeVisible();
  await expect(choose.getByLabel("Template")).toBeDisabled();
  await choose.getByRole("button", { name: "Review the launch" }).click();
  await expect(page.getByRole("dialog", { name: launchTitle })).toBeVisible();
  return approveAndFind(page, launchTitle, before);
}

test("a whole pipeline: implementer, review (changes), fix round, review (pass); every step its own Hello", async ({
  page,
}) => {
  test.setTimeout(150_000);
  await enrolDemoKey(page, "dark");
  await approveLaunchSettings(page);
  await openAgents(page);
  const before = await rowIds(page);

  // a new pipeline: the template, the brief from the names at the base commit, the slot, the model
  await launched(page).getByRole("button", { name: "New launch" }).click();
  const choose = page.getByRole("dialog", { name: "New launch" });
  await expect(choose.getByLabel("Template")).toBeEnabled();
  await choose.getByLabel("Template").selectOption("implementer");
  await choose.getByLabel("Brief").selectOption("docs/briefs/demo-step.md");
  await choose.getByLabel(/slot/).fill("4");
  await shot(page, "new-launch");
  await axe(page, "[role=dialog]");
  await choose.getByRole("button", { name: "Review the launch" }).click();
  const summary = page.getByRole("dialog", { name: "Launch Implementer?" });
  await expect(summary).toBeVisible();
  await summary.getByRole("button", { name: /^Full summary/ }).click(); // wi-i: a long summary starts collapsed
  for (const section of ["What runs", "Where", "Model and mode", "Tools", "Limits", "Pipeline", "Params"])
    await expect(summary.getByRole("heading", { name: section })).toBeVisible();
  await expect(summary.locator("[data-summary-section=pipeline]")).toContainText(
    "Follows launchnone (this starts the pipeline)",
  );
  const safety = summary.getByText(/^Safety rules \(\d+\)$/);
  await safety.click();
  await expect(summary.getByRole("list", { name: "Safety rules" })).toBeVisible();
  const implementer = await approveAndFind(page, "Launch Implementer?", before);
  await expect(implementer).toContainText("Implementer");
  await expect(implementer.getByText("Finished")).toBeVisible({ timeout: 20_000 });
  const pipeline = (await implementer.locator("[data-chip=pipeline]").textContent()) ?? "";
  expect(pipeline).toMatch(/^pipeline [0-9a-f]{8}$/);

  // the second review: a fresh worktree at the implementer's snapshot
  const review = await nextStep(page, implementer, "Next step: Second review", "Launch the second review?");
  await expect(review.locator("[data-chip=pipeline]")).toHaveText(pipeline);
  await expect(review.getByText("Finished")).toBeVisible({ timeout: 20_000 });
  await expect(review.locator("[data-chip=verdict]")).toHaveText("changes 0/2/1");
  await expect(implementer.getByRole("button", { name: /^Next step after/ })).toHaveCount(0);

  // the fix round: it reads the reviewer's report (an agent's), and says so
  const beforeFix = await rowIds(page);
  await review.getByRole("button", { name: /^Next step after/ }).click();
  await page
    .getByRole("dialog", { name: "Next step: Fix round" })
    .getByRole("button", { name: "Review the launch" })
    .click();
  const fixSummary = page.getByRole("dialog", { name: "Launch the fix round?" });
  await expect(fixSummary.locator("[data-callout=agent-report]")).toBeVisible();
  await expect(fixSummary).toContainText("medium 2");
  await expect(fixSummary).toContainText("Carried paramsbrief_path=docs/briefs/demo-step.md, slot=4");
  await shot(page, "launch-dialog-fix-round-dark");
  await axe(page, "[role=dialog]");
  const fix = await approveAndFind(page, "Launch the fix round?", beforeFix);
  await expect(fix.locator("[data-chip=step]")).toHaveText("Fix · round 1");
  await expect(fix.getByText("Finished")).toBeVisible({ timeout: 20_000 });
  await expect(fix.locator("[data-chip=fix]")).toHaveText("fixed 2 · skipped 0");

  // the second review of round 1 passes; B8b offers the stage-end checks only in the dashboard's own launch repo, and the
  // demo launch repo is not it, so no next step is offered here (tests/test_agents_b8b.py offers it in the dashboard's)
  const review2 = await nextStep(page, fix, "Next step: Second review", "Launch the second review?");
  await expect(review2.getByText("Finished")).toBeVisible({ timeout: 20_000 });
  await expect(review2.locator("[data-chip=verdict]")).toHaveText("pass 0/0/1");
  await expect(review2.locator("[data-chip=step]")).toHaveText("Review · round 1");
  await expect(review2.getByRole("button", { name: /^Next step after/ })).toHaveCount(0);
  await launched(page).scrollIntoViewIfNeeded();
  await shot(page, "launched-pipeline");
  await axe(page, "main");

  // the fix round's facts in the run detail
  await fix.getByRole("button", { name: /^Details of/ }).click();
  const facts = page.getByRole("region", { name: "Launched by Mission Control" });
  await expect(facts).toContainText("2 fixed, 0 skipped");
  await expect(facts).toContainText("Fix");
});

for (const theme of ["light", "dark"] as const)
  test(`the launch dialog, ${theme}: grouped sections, callouts, the safety rules disclosure`, async ({
    page,
  }) => {
    await enrolDemoKey(page, theme);
    await approveLaunchSettings(page);
    const card = page.getByRole("region", { name: "Launch", exact: true });
    await card.getByRole("button", { name: "Launch smoke test" }).click();
    const dialog = page.getByRole("dialog", { name: "Launch the smoke test?" });
    await dialog.getByRole("button", { name: /^Full summary/ }).click(); // wi-i: a long summary starts collapsed
    await expect(dialog.getByRole("heading", { name: "Tools" })).toBeVisible();
    await dialog.getByText(/^Safety rules \(\d+\)$/).click();
    await shot(page, `launch-dialog-${theme}`);
    await axe(page, "[role=dialog]");
    const box = await dialog.boundingBox();
    expect(box?.width ?? 0).toBeGreaterThan(700); // min(920px, 92vw) on the 1280 px window
    await dialog.getByRole("button", { name: "Cancel" }).click();
  });

test("the launch dialog at phone width: no horizontal scroll", async ({ page }) => {
  await enrolDemoKey(page, "dark");
  await approveLaunchSettings(page);
  await page.setViewportSize({ width: 375, height: 812 });
  const card = page.getByRole("region", { name: "Launch", exact: true });
  await card.getByRole("button", { name: "Launch smoke test" }).scrollIntoViewIfNeeded();
  await card.getByRole("button", { name: "Launch smoke test" }).click();
  const dialog = page.getByRole("dialog", { name: "Launch the smoke test?" });
  await dialog.getByRole("button", { name: /^Full summary/ }).click(); // wi-i: a long summary starts collapsed
  await expect(dialog.getByRole("heading", { name: "Tools" })).toBeVisible();
  await dialog.getByText(/^Safety rules \(\d+\)$/).click();
  await shot(page, "launch-dialog-phone");
  const overflow = await dialog.evaluate((el) => ({
    dialog: el.scrollWidth - el.clientWidth,
    page: document.documentElement.scrollWidth - window.innerWidth,
    right: el.getBoundingClientRect().right - window.innerWidth,
  }));
  expect(overflow.dialog).toBeLessThanOrEqual(0);
  expect(overflow.page).toBeLessThanOrEqual(0);
  expect(overflow.right).toBeLessThanOrEqual(0);
});
