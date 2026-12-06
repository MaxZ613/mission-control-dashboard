import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// 5.2 D5 against the demo server (tools/demo_loops.py): the approved calendar run's A/B panel. Two versions from the
// loop's history, scored on the same check (or unseen) items, through the Windows Hello step under its own purpose
// (mc-ab-v1, the browser's demo signer after enrolling the demo key). The demo's A/B ends at once with a fixed answer;
// nothing real runs.
const SHOTS = shotsDir("s5-2-d5");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const CAL_GOAL = "Schedules your day to match your calendar";
const BANNED = /\b(train|dev|holdout)\b/i;
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const list = (page: Page) => loopsCard(page).getByRole("list", { name: "Loops" });
const panel = (page: Page) => loopsCard(page).locator("[data-ab]");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });

async function enrolDemoKey(page: Page) {
  await openApp(page, { theme: "dark" });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
}

async function openApprovedLoop(page: Page, theme: "dark" | "light") {
  await openApp(page, { theme });
  await page
    .getByRole("navigation", { name: "Main" })
    .getByRole("button", { name: /^Agents/ })
    .click();
  const cal = list(page)
    .getByRole("listitem")
    .filter({ has: page.getByRole("heading", { level: 3, name: CAL_GOAL }) });
  await cal.getByRole("button", { name: /^History/ }).click();
  const line = cal
    .getByRole("listitem")
    .filter({ hasText: "Stopped: all 3 tries done · top score 0.680 on unseen days (approved)" });
  await line.getByRole("button", { name: "Open" }).click();
  // 5.2 UV: the A/B is one of the trust parts, folded until opened on purpose
  await loopsCard(page).locator('[data-trust-part="ab"] > details > summary').click();
  await expect(panel(page)).toBeVisible();
}

test.beforeEach(async ({ request, page }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
  await enrolDemoKey(page);
});

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: ORIGIN })).ok()).toBe(true);
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

for (const theme of ["dark", "light"] as const) {
  test(`an A/B of two versions through Windows Hello, its answer with its looks (${theme})`, async ({
    page,
  }) => {
    const posted: string[] = [];
    page.on("request", (r) => {
      if (r.url().includes("/api/agents/loops/ab/")) posted.push(new URL(r.url()).pathname);
    });
    await openApprovedLoop(page, theme);
    const p = panel(page);
    await expect(p).toHaveAccessibleName("Compare two versions (A/B)"); // named by its fold (5.2 UV)
    await expect(p.getByLabel("Version A")).toHaveValue(/:/);
    await p.getByLabel("Items").selectOption({ label: "unseen items" });
    await shot(page, `ab-panel-${theme}`);
    const axe = await new AxeBuilder({ page }).include("[data-ab]").analyze();
    expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);

    await p.getByRole("button", { name: "Prepare the A/B" }).click();
    const dialog = page.getByRole("dialog", { name: "Compare version 2 against version 1?" });
    await expect(dialog).toBeVisible();
    // the four fixed lines are signed but never the headline
    await expect(dialog.locator("[data-summary-lead]")).toHaveText(
      "A/B: version 2 against version 1 (needs Windows Hello)",
    );
    await dialog.getByRole("button", { name: "Start with Windows Hello" }).click();
    await expect(dialog).toBeHidden();
    await expect(p.getByRole("status")).toHaveText("The A/B started.");
    const answers = p.getByRole("list", { name: "A/B answers" });
    await expect(answers.getByRole("listitem")).toHaveText([
      "Version 2 is within the noise of version 1 (+0.010; the bar was 0.040) (unseen items, 12 items, 2 looks, $0.10)",
    ]);
    await expect(p).not.toContainText(BANNED);
    expect(posted).toEqual(["/api/agents/loops/ab/prepare", "/api/agents/loops/ab/commit"]);
    await shot(page, `ab-answer-${theme}`);
  });
}
