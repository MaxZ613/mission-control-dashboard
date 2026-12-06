import path from "node:path";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openAgentsGrid, openApp } from "./helpers/app";
import { approveLaunchSettings } from "./helpers/launch";
import { setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// B9b Part G: the stage 4 review's shots (docs/briefs/stage-4-review.md), on the demo server's data only. With
// SHOTS_TO_DOCS=1 they go to docs/briefs/stage-4-shots/, otherwise to test-results. Each test puts the demo back
// (launches, requests, the store, the Hello key), so no later spec sees what it did.
const SHOTS = shotsDir("stage-4");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const REPO = "h:7a6b5c4d3e2f1a0b"; // the demo's launch repo
const VIEW = { width: 1440, height: 1000 };
const shot = (page: Page, name: string, mask: Locator[] = []) =>
  page.screenshot({
    path: path.join(SHOTS, `${name}.png`),
    animations: "disabled",
    mask,
    maskColor: "#3b4252",
  });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const board = (page: Page) => page.getByRole("region", { name: "Running now" });
const liveTree = (page: Page) => board(page).getByRole("tree", { name: "Live agents" });
const detail = (page: Page) => page.getByRole("region", { name: "Run details" });
const launched = (page: Page) => page.getByRole("region", { name: "Launched", exact: true });

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/agents/reset-launches`, { headers: ORIGIN })).ok()).toBe(true);
  expect((await request.post(`${DEMO}/api/demo/agents/reset`, { headers: ORIGIN })).ok()).toBe(true);
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

async function openAgentsPage(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme, viewport: VIEW });
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(liveTree(page)).toBeVisible();
  await page.waitForTimeout(600); // the number animations settle
}

async function enrolAndApprove(page: Page) {
  await openApp(page, { theme: "dark", viewport: VIEW });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
  await approveLaunchSettings(page);
}

for (const theme of ["dark", "light"] as const) {
  test(`stage 4 shots: the Agents page with its tree, and Run details with the flow strip (${theme})`, async ({
    page,
  }) => {
    await openAgentsPage(page, theme);
    await shot(page, `agents-page-${theme}`);
    const group = liveTree(page).getByRole("treeitem").filter({ hasText: "implementer · " }).first();
    const step = group.getByRole("treeitem").filter({ hasText: "second review, round 1 · " }).last();
    await step.getByRole("button", { name: "Run details" }).first().click();
    await expect(detail(page).getByRole("region", { name: "Pipeline steps, left to right" })).toBeVisible();
    await page.waitForTimeout(300);
    await shot(page, `run-detail-strip-${theme}`);
  });
}

test("stage 4 shots: the same page at privacy full names nothing", async ({ page }) => {
  await openAgentsPage(page);
  await setPrivacy(page, "full");
  await expect(liveTree(page).getByRole("img", { name: "hidden" }).first()).toBeVisible();
  await page.waitForTimeout(300);
  await shot(page, "agents-page-full-dark");
  await setPrivacy(page, "off");
});

test("stage 4 shots: a launch waits for Windows Hello, showing exactly what will run", async ({ page }) => {
  await enrolAndApprove(page);
  const card = page.getByRole("region", { name: "Launch", exact: true });
  await card.scrollIntoViewIfNeeded();
  await card.getByRole("button", { name: "Launch smoke test" }).click();
  const dialog = page.getByRole("dialog", { name: "Launch the smoke test?" });
  await expect(dialog.locator("[data-launch-summary]")).toContainText("smoke");
  await page.waitForTimeout(300);
  // the demo repo's temp path names this machine's user folder: masked, so the shot carries demo data only
  await shot(page, "launch-hello-dark", [dialog.getByText(/dashboard-demo-/)]);
  await dialog.getByRole("button", { name: "Cancel" }).click(); // nothing is launched
  await expect(dialog).toBeHidden();
});

test("stage 4 shots: an agent's launch request waits in Needs you", async ({ page, request }) => {
  await enrolAndApprove(page);
  const card = page.getByRole("region", { name: "Launch", exact: true });
  const toggle = card.getByRole("switch", { name: "Allow launch requests" });
  await toggle.scrollIntoViewIfNeeded();
  await toggle.click();
  const approve = page.getByRole("dialog", { name: "Approve this settings change?" });
  await approve.getByRole("button", { name: "Approve with Windows Hello" }).click();
  await expect(toggle).toHaveAttribute("aria-checked", "true");
  const asked = await request.post(`${DEMO}/api/demo/agents/request-launch`, {
    headers: ORIGIN,
    data: { template: "implementer", repo: REPO, brief: "docs/briefs/demo-step.md", slot: 4 },
  });
  expect(asked.ok()).toBe(true);
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  const group = page.locator("[data-launch-requests]");
  await expect(group).toBeVisible({ timeout: 10_000 });
  await group.scrollIntoViewIfNeeded();
  await page.waitForTimeout(300);
  await shot(page, "launch-request-dark");
});

test("stage 4 shots: Launched, grouped into live runs, pipelines and earlier runs", async ({ page }) => {
  const planted = await page.request.post(`${DEMO}/api/demo/agents/plant-launches`, { headers: ORIGIN });
  expect(planted.ok()).toBe(true);
  await openAgentsPage(page);
  await expect(launched(page)).toBeVisible();
  await launched(page).scrollIntoViewIfNeeded();
  await page.waitForTimeout(300);
  await shot(page, "launched-grouped-dark");
});

test("stage 4 shots: Settings in tabs, and the grid's Needs attention card", async ({ page }) => {
  await enrolAndApprove(page); // (the settings approved and the key enrolled, as after setup: no warning banner)
  await openSettingsTab(page, "Launch & approvals");
  await expect(page.getByRole("tablist", { name: "Settings sections" })).toBeVisible();
  await page.waitForTimeout(300);
  await shot(page, "settings-tabs-dark");
  await openAgentsGrid(page);
  await expect(page.getByRole("region", { name: "Needs attention" })).toBeVisible();
  await page.waitForTimeout(600);
  await shot(page, "grid-attention-dark");
});
