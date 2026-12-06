import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { approveLaunchSettings } from "./helpers/launch";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// B7 against the demo server (tools/demo_agents.py): a real Launcher with demo layers. Its git answers from this checkout
// without running hooks and its "process" is a timer that writes a result after 20 s. Presence is B1's REAL verifier in
// demo mode (the only one that accepts the demo key): each test first enrols the browser's demo key in Settings →
// Launch & approvals (its Security card), and every launch is a real PKCS#1 v1.5 signature by it (src/security/presenceSigner.ts). Nothing is ever
// started: no claude, no worktree, no Job.
const SHOTS = shotsDir("s4-b7");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const aside = (page: Page) => page.locator("aside");
const launchCard = (page: Page) => page.getByRole("region", { name: "Launch", exact: true });
const launched = (page: Page) => page.getByRole("region", { name: "Launched" });
const detail = (page: Page) => page.getByRole("region", { name: "Run details" });
const UUID_RX = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
/** The run id in the detail's status line (its title is the whole id; the launch facts' Launch id is not in a p). */
const runIdOf = (page: Page) => detail(page).locator("p", { hasText: "run id" }).getByTitle(UUID_RX);
/** s4-ui: ended launches sit in the "Earlier launches" fold (closed by default); this opens it when it is there. */
const earlier = (page: Page) => launched(page).getByRole("button", { name: /^Earlier launches/ });
async function openEarlier(page: Page) {
  if ((await earlier(page).count()) === 0) return;
  if ((await earlier(page).getAttribute("aria-expanded")) !== "true") await earlier(page).click();
  await expect(earlier(page)).toHaveAttribute("aria-expanded", "true");
}

async function openSettings(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme });
  await openSettingsTab(page, "Launch & approvals");
  await expect(launchCard(page).getByRole("button", { name: "Save limits" })).toBeVisible();
}

/** B1's Settings → Launch & approvals → Security: enrol the demo key (the first key needs no proof), so launches can be approved. */
async function enrolDemoKey(page: Page) {
  await openApp(page, { theme: "dark" });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
}

test.beforeEach(async ({ request, page }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
  await enrolDemoKey(page);
  await approveLaunchSettings(page); // B8a H1: the demo writes its launch repo unapproved, as a hand edit would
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

test("the smoke test: prepare, the summary, the demo Hello, commit; then Launched shows it, Stop ends it", async ({
  page,
}) => {
  await openSettings(page);
  const card = launchCard(page);
  await expect(card.getByLabel("Name of Demo launch repo")).toHaveValue("Demo launch repo");
  await card.scrollIntoViewIfNeeded();
  await shot(page, "settings-launch");
  await card.getByRole("button", { name: "Launch smoke test" }).click();
  const dialog = page.getByRole("dialog", { name: "Launch the smoke test?" });
  await expect(dialog).toBeVisible();
  await expect(dialog.locator("[data-launch-summary]")).toContainText("smoke");
  await expect(dialog).not.toContainText("may run commands");
  await shot(page, "launch-summary");
  await axe(page, "[role=dialog]");
  await dialog.getByRole("button", { name: "Approve with Windows Hello" }).click();
  await expect(dialog).toBeHidden();
  await expect(card.getByText(/Started\. It shows on the Agents page/)).toBeVisible();

  await aside(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  const region = launched(page);
  await expect(region).toBeVisible();
  const row = region.getByRole("row").filter({ hasText: "Running" }).first();
  await expect(row).toBeVisible({ timeout: 15_000 });
  await expect(row).toContainText("smoke");
  await expect(row).toContainText("Demo launch repo");
  // the demo server keeps its launches across --repeat-each runs: count the earlier stopped rows, then expect ours on top
  const stopped = region.getByRole("row").filter({ hasText: "Stopped by you" });
  await openEarlier(page);
  const stoppedBefore = await stopped.count();
  await region.scrollIntoViewIfNeeded();
  await shot(page, "launched-running");
  await axe(page, "main");

  await row.getByRole("button", { name: "Details of smoke" }).click();
  const facts = page.getByRole("region", { name: "Launched by Mission Control" });
  await expect(facts).toBeVisible();
  await expect(facts).toContainText("acceptEdits");
  // display fix round: the detail names the run by its own id (the "#" + 6 hex beside the icon is the project's)
  const firstRunId = await runIdOf(page).getAttribute("title");
  expect(firstRunId).toMatch(UUID_RX);
  await expect(runIdOf(page)).toHaveText((firstRunId ?? "").replaceAll("-", "").slice(0, 8));
  await page.keyboard.press("Escape");

  await row.getByRole("button", { name: "Stop smoke" }).click();
  const stop = page.getByRole("dialog", { name: "Stop this run?" });
  await expect(stop).toBeVisible();
  await shot(page, "stop-confirm");
  await stop.getByRole("button", { name: "Stop the run" }).click();
  await expect(stop).toBeHidden();
  // s4-ui: the stopped launch moves from "Live now" to the Earlier launches fold
  await expect(earlier(page)).toBeVisible({ timeout: 15_000 });
  await openEarlier(page);
  await expect(stopped).toHaveCount(stoppedBefore + 1, { timeout: 15_000 });
  await shot(page, "launched-stopped");

  // a stopped launch can be continued: the same Hello step, then a second row for the resumed run
  await region
    .getByRole("row")
    .filter({ hasText: "Stopped by you" })
    .first()
    .getByRole("button", { name: "Resume smoke" })
    .click();
  const again = page.getByRole("dialog", { name: "Resume this run?" });
  await expect(again).toBeVisible();
  await again.getByRole("button", { name: "Approve with Windows Hello" }).click();
  await expect(again).toBeHidden();
  const resumed = region.getByRole("row").filter({ hasText: "Running" }).first();
  await expect(resumed).toBeVisible({ timeout: 15_000 });
  // display fix round: the resumed run is its own run (its own id), names the launch it resumed, and keeps the project
  await resumed.getByRole("button", { name: "Details of smoke" }).click();
  await expect(facts).toContainText(/resumed launch [0-9a-f]{8}/);
  await expect(runIdOf(page)).not.toHaveAttribute("title", firstRunId ?? "");
  await expect(detail(page)).not.toContainText("No project");
  await page.keyboard.press("Escape");
  await resumed.getByRole("button", { name: "Stop smoke" }).click();
  await page
    .getByRole("dialog", { name: "Stop this run?" })
    .getByRole("button", { name: "Stop the run" })
    .click();
  await expect(stopped).toHaveCount(stoppedBefore + 2, { timeout: 15_000 });
});

test("Settings → Launch: limits out of bounds are refused before sending; saved ones survive a reload", async ({
  page,
}) => {
  await openSettings(page, "light");
  const card = launchCard(page);
  const runs = card.getByLabel(/Runs at once/);
  await runs.fill("9");
  await expect(runs).toHaveAttribute("aria-invalid", "true");
  await expect(card.getByRole("button", { name: "Save limits" })).toBeDisabled();
  await runs.fill("2");
  await card.getByLabel(/Minutes per run/).fill("60");
  await card.getByRole("button", { name: "Save limits" }).click();
  // stage 4 A1: a tighter limit needs Windows Hello too (the approval follows every save)
  const tighter = page.getByRole("dialog", { name: "Approve this settings change?" });
  await expect(tighter).toContainText("runs at once 3 -> 2");
  await expect(tighter).toContainText("change the limits");
  await tighter.getByRole("button", { name: "Approve with Windows Hello" }).click();
  await expect(tighter).toBeHidden();
  await expect(card.getByText("Limits saved. Saved with Windows Hello.")).toBeVisible();
  await page.reload();
  await openSettingsTab(page, "Launch & approvals");
  await expect(launchCard(page).getByLabel(/Runs at once/)).toHaveValue("2");
  await expect(launchCard(page).getByLabel(/Minutes per run/)).toHaveValue("60");
  await launchCard(page).scrollIntoViewIfNeeded();
  await shot(page, "settings-launch-light");
  await axe(page, "main");
  // back to the defaults for the specs after this one: a looser limit needs Windows Hello (B8a H2)
  await launchCard(page)
    .getByLabel(/Runs at once/)
    .fill("3");
  await launchCard(page)
    .getByLabel(/Minutes per run/)
    .fill("120");
  await launchCard(page).getByRole("button", { name: "Save limits" }).click();
  const hello = page.getByRole("dialog", { name: "Approve this settings change?" });
  await expect(hello).toContainText("runs at once 2 -> 3");
  await hello.getByRole("button", { name: "Approve with Windows Hello" }).click();
  await expect(hello).toBeHidden();
  await expect(launchCard(page).getByText("Limits saved. Saved with Windows Hello.")).toBeVisible();
});

test("Settings → Notifications has the Spending fast switch, on by default", async ({ page }) => {
  await openSettings(page);
  await openSettingsTab(page, "Notifications");
  const toggle = page.getByRole("switch", { name: "Spending fast" });
  await expect(toggle).toBeVisible();
  await expect(toggle).toBeChecked();
});
