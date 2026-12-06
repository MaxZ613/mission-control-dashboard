import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// 5.2 D3 against the demo server (tools/demo_loops.py): the approved calendar run's Going live panel. Shadow first, then
// make it live, then put the earlier version back, each through the Windows Hello step under its own purpose (the
// browser's demo signer, after enrolling the demo key). The demo's shadow ends at once ("no worse"); nothing real runs.
const SHOTS = shotsDir("s5-2-d3");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const CAL_GOAL = "Schedules your day to match your calendar";
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const list = (page: Page) => loopsCard(page).getByRole("list", { name: "Loops" });
const panel = (page: Page) => loopsCard(page).locator("[data-golive]");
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

async function openApprovedLoop(page: Page) {
  await openApp(page, { theme: "dark" });
  await page
    .getByRole("navigation", { name: "Main" })
    .getByRole("button", { name: /^Agents/ })
    .click();
  const cal = list(page)
    .getByRole("listitem")
    .filter({ has: page.getByRole("heading", { level: 3, name: CAL_GOAL }) });
  await cal.getByRole("button", { name: /^History/ }).click(); // the approved run has ended: it is in the history
  const line = cal
    .getByRole("listitem")
    .filter({ hasText: "Stopped: all 3 tries done · top score 0.680 on unseen days (approved)" });
  await line.getByRole("button", { name: "Open" }).click();
  await expect(panel(page)).toBeVisible();
}

async function hello(page: Page, title: string, button: string) {
  const dialog = page.getByRole("dialog", { name: title });
  await expect(dialog).toBeVisible();
  // the fixed lines (target, active commit) are signed but never the headline
  await expect(dialog.locator("[data-summary-lead]")).not.toContainText("Target:");
  await dialog.getByRole("button", { name: button }).click();
  await expect(dialog).toBeHidden();
}

test.beforeEach(async ({ request, page }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
  await enrolDemoKey(page);
});

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: ORIGIN })).ok()).toBe(true);
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

test("going live: shadow first, then make it live, then put the earlier version back", async ({ page }) => {
  const signed: string[] = [];
  page.on("request", (r) => {
    if (r.url().includes("/api/agents/loops/promote/")) signed.push(new URL(r.url()).pathname);
  });
  await openApprovedLoop(page);
  const p = panel(page);
  await expect(p).toContainText("Live now: version 1");
  await expect(p).toContainText("Shadow first (recommended)");
  await shot(page, "golive-panel");
  const axe = await new AxeBuilder({ page }).include("[data-golive]").analyze();
  expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);

  await p.getByRole("button", { name: "Shadow test first" }).click();
  await hello(page, "Shadow test version 2?", "Start with Windows Hello");
  await expect(p).toContainText("Version 2 was no worse than version 1 on 40 new days");

  await p.getByRole("button", { name: "Make it live" }).click();
  await hello(page, "Make version 2 live?", "Make it live with Windows Hello");
  await expect(p).toContainText("Live now: version 2");
  await expect(p.getByRole("button", { name: "Put back version 1" })).toBeVisible();
  await shot(page, "golive-live");

  await p.getByRole("button", { name: "Put back version 1" }).click();
  await hello(page, "Put back version 1?", "Put back with Windows Hello");
  await expect(p).toContainText("Live now: version 1");
  expect(signed).toEqual([
    "/api/agents/loops/promote/prepare",
    "/api/agents/loops/promote/commit",
    "/api/agents/loops/promote/prepare",
    "/api/agents/loops/promote/commit",
    "/api/agents/loops/promote/prepare",
    "/api/agents/loops/promote/commit",
  ]);
});

test("a Hello step closed with Escape changes nothing", async ({ page }) => {
  await openApprovedLoop(page);
  const p = panel(page);
  await p.getByRole("button", { name: "Make it live" }).click();
  const dialog = page.getByRole("dialog", { name: "Make version 2 live?" });
  await expect(dialog).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(p).toContainText("Live now: version 1");
});
