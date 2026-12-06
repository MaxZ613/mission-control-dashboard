import path from "node:path";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { enrolDemoHello, resetDemoHello } from "./helpers/hello";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 3 A7 against the demo server: Settings → Agents data → "Start the collector at logon". The demo runs the real
// core/agents/autostart.py over an in-memory Task Scheduler (nothing is registered on this machine), off at start, with
// one task left by a "moved" copy of the app so Repair has something to do. Disable stops the demo's stand-in collector;
// "Start it now" starts it again. One test, in order: the demo's switch state is shared. The test itself ends with the
// switch on; B9a: a demo reset (POST /api/demo/agents/reset-autostart) before and after it puts the switch back off,
// with the moved copy's task and the collector running, so --repeat-each starts every repeat from the same state and
// the specs after it find the collector running.

const SHOTS = shotsDir("s3-a7");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };

async function resetAutostart(request: APIRequestContext) {
  const reset = await request.post(`${DEMO}/api/demo/agents/reset-autostart`, { headers: ORIGIN });
  expect(reset.ok()).toBe(true);
}

test.beforeEach(async ({ request }) => {
  await resetAutostart(request);
});

test.afterEach(async ({ request }) => {
  await resetAutostart(request);
  await resetDemoHello(request); // 5.2 AS
});

const card = (page: Page) =>
  page.locator("section", { has: page.getByRole("heading", { name: "Agents data" }) });
const shotCard = (page: Page, name: string) =>
  card(page).screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });

async function openSettings(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme });
  await openSettingsTab(page, "Agents");
  await expect(card(page)).toBeVisible();
}

test("the logon switch: repair a dead task, turn on, turn off (stops the collector), start it now", async ({
  page,
}) => {
  await openSettings(page);
  const toggle = card(page).getByRole("switch", { name: "Start the collector at logon" });
  const collectorRow = card(page).getByText("Collector", { exact: true }).locator("..");

  // off by default, with a dead task from a moved copy
  await expect(toggle).not.toBeChecked();
  await expect(toggle).toBeEnabled();
  await expect(card(page)).toContainText("Runs in the background at logon; uses under 1 % CPU");
  await expect(card(page)).toContainText(
    "An older copy of the app left a logon task that can no longer run.",
  );
  await card(page).scrollIntoViewIfNeeded();
  await shotCard(page, "autostart-off-stale-dark");
  await card(page).getByRole("button", { name: "Repair" }).click();
  await expect(card(page).getByRole("status")).toHaveText("Repaired.");
  await expect(card(page).getByText("Off.", { exact: true })).toBeVisible();
  await expect(card(page).getByRole("button", { name: "Repair" })).toBeHidden();
  await expect(toggle).not.toBeChecked(); // repair never turns it on

  // turning it on asks first
  await toggle.click();
  const onDialog = page.getByRole("dialog", { name: "Start the collector at logon?" });
  await expect(onDialog).toContainText("no admin rights");
  await page.screenshot({ path: path.join(SHOTS, "autostart-confirm-on-dark.png"), animations: "disabled" });
  await onDialog.getByRole("button", { name: "Turn on" }).click();
  await expect(onDialog).toBeHidden();
  await expect(card(page).getByRole("status")).toHaveText("On. The collector starts at your next logon.");
  await expect(toggle).toBeChecked();
  await expect(card(page)).toContainText("On: the collector starts at each logon.");
  await expect(card(page).getByRole("button", { name: "Start it now" })).toBeHidden(); // it is running
  await shotCard(page, "autostart-on-dark");

  // turning it off asks first (5.2 AS: with Windows Hello, the demo key enrolled first) and stops the collector
  // through its own stop path
  await enrolDemoHello(page);
  await openSettingsTab(page, "Agents");
  await toggle.click();
  const offDialog = page.getByRole("dialog", { name: "Stop starting the collector at logon?" });
  await offDialog.getByRole("button", { name: "Turn off with Windows Hello" }).click();
  await expect(card(page).getByRole("status")).toHaveText(
    "Off. The logon task was removed and the collector stopped.",
  );
  await expect(toggle).not.toBeChecked();
  await expect(collectorRow).toContainText("Not running");

  // on again: the collector is not running, so "Start it now" is offered
  await toggle.click();
  await page
    .getByRole("dialog", { name: "Start the collector at logon?" })
    .getByRole("button", { name: "Turn on" })
    .click();
  await expect(card(page)).toContainText("It is not running now.");
  const start = card(page).getByRole("button", { name: "Start it now" });
  await expect(start).toBeVisible();
  await shotCard(page, "autostart-on-not-running-dark");
  await start.click();
  await expect(card(page).getByRole("status")).toHaveText("The collector is running.");
  await expect(start).toBeHidden();
  await expect(collectorRow).toContainText("Running");

  // the same row in the light theme (the state is kept by the demo server)
  await openSettings(page, "light");
  await expect(toggle).toBeChecked();
  await shotCard(page, "autostart-on-light");
});
