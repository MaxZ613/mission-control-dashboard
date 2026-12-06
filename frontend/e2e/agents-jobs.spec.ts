import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { approveLaunchSettings } from "./helpers/launch";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// C1b against the demo server: the saved jobs (tools/demo_agents.py, its C1b section: the real job templates and their
// refusals, a summary laid out as the launcher's; the demo never runs a job). Open Saved jobs, pick the soak, change its
// minutes, review it and read the Hello summary; then the ended job runs the demo plants, in Run details.
const SHOTS = shotsDir("s5-c1b");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const REAL_PROFILE_TEXT = "Runs with your real profile: it can read the app secret.";
const NO_PORT = "The app isn't running, so the soak has no port to watch.";
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const launched = (page: Page) => page.getByRole("region", { name: "Launched" });

async function enrolDemoKey(page: Page) {
  await openApp(page, { theme: "dark" });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
}

async function openAgents(page: Page) {
  await page
    .locator("aside")
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(launched(page)).toBeVisible();
}

async function axe(page: Page, include: string) {
  const result = await new AxeBuilder({ page }).include(include).analyze();
  expect(result.violations.map((v) => v.id)).toEqual([]);
}

test.beforeEach(async ({ request, page }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
  await enrolDemoKey(page);
  await approveLaunchSettings(page);
});

test.afterEach(async ({ request }) => {
  const reset = await request.post(`${DEMO}/api/demo/agents/reset-launches`, { headers: ORIGIN });
  expect(reset.ok()).toBe(true);
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

test("Saved jobs: pick the soak, change its minutes, review it, read the Hello summary", async ({
  page,
  request,
}) => {
  await openAgents(page);
  await launched(page).getByRole("button", { name: "Saved jobs" }).click();
  const dialog = page.getByRole("dialog", { name: "Saved jobs" });
  await expect(dialog.getByRole("radio", { name: "Real-agent soak" })).toBeVisible();
  await expect(dialog.getByRole("radio", { name: "Full test run" })).toBeVisible();
  // no text entry anywhere in the form (wi-h1: the stepper's numeric field takes only a clamped whole number)
  await expect(
    dialog.locator(
      'textarea, input:not([type="radio"]):not([type="checkbox"]):not([role="spinbutton"][inputmode="numeric"])',
    ),
  ).toHaveCount(0);

  await dialog.getByRole("radio", { name: "Full test run" }).click();
  const commit = dialog.getByRole("combobox", { name: "Commit" });
  await expect(commit.locator("option").first()).toHaveText(/^[0-9a-f]{12} \(newest\)$/);
  await shot(page, "jobs-full-tests");

  await dialog.getByText(/^Watches the running app/).click(); // a click anywhere on its card picks it
  await expect(dialog.getByRole("radio", { name: "Real-agent soak" })).toBeChecked();
  const minutes = dialog.getByRole("spinbutton", { name: /Minutes/ });
  await expect(minutes).toHaveAttribute("aria-valuenow", "60");
  await dialog.getByRole("button", { name: "Minutes: −10" }).click();
  await dialog.getByRole("button", { name: "Minutes: one more" }).click();
  await expect(minutes).toHaveAttribute("aria-valuenow", "51");
  await expect(dialog.getByText(REAL_PROFILE_TEXT)).toBeVisible();
  await shot(page, "jobs-soak");
  await axe(page, "[role=dialog]");

  await dialog.getByRole("button", { name: "Review the job" }).click();
  const hello = page.getByRole("dialog", { name: "Start Real-agent soak?" });
  await expect(hello).toBeVisible();
  const summary = hello.locator("[data-launch-summary]");
  await expect(summary).toContainText("Real-agent soak (soak)");
  await expect(summary).toContainText("minutes 51; api 8123 (the app's port");
  await expect(summary).toContainText("--minutes 51 --api http://127.0.0.1:8123");
  await expect(hello.getByText("App port: 8123 (found automatically)")).toBeVisible();
  await expect(hello.getByText(REAL_PROFILE_TEXT)).toBeVisible();
  await expect(hello.getByRole("button", { name: "Approve with Windows Hello" })).toBeEnabled();
  await shot(page, "jobs-hello");
  await axe(page, "[role=dialog]");

  // back to the job (nothing started), then the app is "not running": the port's place says so
  await hello.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeVisible();
  await expect(minutes).toHaveAttribute("aria-valuenow", "51");
  const off = await request.post(`${DEMO}/api/demo/agents/c1b-app-port?found=false`, { headers: ORIGIN });
  expect(off.ok()).toBe(true);
  await dialog.getByRole("button", { name: "Review the job" }).click();
  await expect(dialog.getByText(NO_PORT)).toBeVisible();
  await shot(page, "jobs-no-port");
});

test("a finished job run: its result in one sentence, the raw numbers in a fold", async ({
  page,
  request,
}) => {
  const planted = await request.post(`${DEMO}/api/demo/agents/plant-jobs`, { headers: ORIGIN });
  expect(await planted.json()).toEqual({ ok: true, planted: 6 }); // (C2u: three restart runs too)
  await openAgents(page);
  const region = launched(page);
  const earlier = region.getByRole("button", { name: /^Earlier launches/ });
  await expect(earlier).toBeVisible({ timeout: 15_000 });
  if ((await earlier.getAttribute("aria-expanded")) !== "true") await earlier.click();
  const soakRows = region
    .getByRole("row")
    .filter({ has: page.getByRole("button", { name: "Details of soak" }) });
  await expect(soakRows).toHaveCount(2);

  await soakRows.filter({ hasText: "Finished" }).getByRole("button", { name: "Details of soak" }).click();
  const result = page.getByRole("region", { name: "Job result" });
  await expect(result).toContainText("Soak, 60 min: passed. Memory 52 MB of 80; 1,124 of 1,124 answers ok.");
  const numbers = result.getByRole("button", { name: "The job's numbers" });
  await expect(numbers).toHaveAttribute("aria-expanded", "false");
  await numbers.click();
  await expect(result.getByText("ram_mb_max")).toBeVisible();
  await result.scrollIntoViewIfNeeded();
  await shot(page, "job-run-soak");
  await axe(page, "main");

  await soakRows.filter({ hasText: "Failed" }).getByRole("button", { name: "Details of soak" }).click();
  await expect(page.getByRole("region", { name: "Job result" })).toContainText(
    "Soak, 30 min: failed. Memory 91 MB of 80; 551 of 562 answers ok.",
  );
  await shot(page, "job-run-failed");

  await region.getByRole("button", { name: "Details of full-tests" }).click();
  await expect(page.getByRole("region", { name: "Job result" })).toContainText(
    "Full tests: 2,931 passed, 0 failed, 14 min.",
  );
  await shot(page, "job-run-full-tests");
});

/* C2u: the collector restart (tools/demo_agents.py, its C2u section: the option as C2 serves it, a summary laid out as the
 * launcher's, three planted restart runs). The demo never restarts anything; these stop before Hello. */
const C2U_SHOTS = shotsDir("s5-c2u");
const c2uShot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(C2U_SHOTS, `${name}.png`), animations: "disabled" });

test("Saved jobs: Restart the collector shows no fields, and Review shows its summary", async ({ page }) => {
  await openAgents(page);
  await launched(page).getByRole("button", { name: "Saved jobs" }).click();
  const dialog = page.getByRole("dialog", { name: "Saved jobs" });
  const restart = dialog.getByRole("radio", { name: "Restart the collector" });
  await expect(restart).toBeVisible();
  await expect(restart).toHaveAccessibleDescription(
    "Stops the collector and starts it again through the logon task; running agents keep going.",
  );
  await restart.click();
  await expect(restart).toBeChecked();
  await expect(dialog.getByRole("spinbutton")).toHaveCount(0);
  await expect(dialog.getByRole("combobox")).toHaveCount(0);
  await expect(dialog.getByText(REAL_PROFILE_TEXT)).toHaveCount(0);
  await c2uShot(page, "restart-picked");
  await axe(page, "[role=dialog]");

  await dialog.getByRole("button", { name: "Review the job" }).click();
  const hello = page.getByRole("dialog", { name: "Restart the collector?" });
  await expect(hello).toBeVisible();
  const summary = hello.locator("[data-launch-summary]");
  await expect(summary).toContainText("Restart the collector (restart-collector)");
  await expect(summary).toContainText("the collector stops; its logon task starts it again");
  await expect(summary).toContainText("no commands, no params");
  await expect(hello.getByText(REAL_PROFILE_TEXT)).toHaveCount(0);
  await expect(hello.getByRole("button", { name: "Approve with Windows Hello" })).toBeEnabled(); // (never pressed)
  await c2uShot(page, "restart-hello");
  await axe(page, "[role=dialog]");
  await hello.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeVisible();
});

test("a finished restart's run detail: its word and time; one still going says Restarting…", async ({
  page,
  request,
}) => {
  const planted = await request.post(`${DEMO}/api/demo/agents/plant-jobs`, { headers: ORIGIN });
  expect(await planted.json()).toEqual({ ok: true, planted: 6 });
  await openAgents(page);
  const region = launched(page);
  const earlier = region.getByRole("button", { name: /^Earlier launches/ });
  await expect(earlier).toBeVisible({ timeout: 15_000 });
  if ((await earlier.getAttribute("aria-expanded")) !== "true") await earlier.click();
  const restartRows = region
    .getByRole("row")
    .filter({ has: page.getByRole("button", { name: "Details of restart-collector" }) });
  await expect(restartRows).toHaveCount(3);

  await restartRows
    .filter({ hasText: "Finished" })
    .getByRole("button", { name: "Details of restart-collector" })
    .click();
  const result = page.getByRole("region", { name: "Restart result" });
  await expect(result).toContainText(
    "Restarted: ok, 14 s. The collector stopped and started again through its logon task.",
  );
  await expect(result.getByRole("button", { name: "The restart's numbers" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
  await result.scrollIntoViewIfNeeded();
  await c2uShot(page, "restart-run-ok");
  await axe(page, "main");

  await restartRows
    .filter({ hasText: "Failed" })
    .getByRole("button", { name: "Details of restart-collector" })
    .click();
  await expect(page.getByRole("region", { name: "Restart result" })).toContainText(
    "Restart: no health, 75 s. No new collector answered in time after the logon task started.",
  );
  await c2uShot(page, "restart-run-no-health");

  await restartRows
    .filter({ hasNotText: /Finished|Failed/ })
    .getByRole("button", { name: "Details of restart-collector" })
    .click();
  const going = page.getByRole("region", { name: "Restart result" });
  await expect(going).toContainText("Restarting…");
  await expect(going).toContainText("In progress");
  await c2uShot(page, "restart-run-going");
});
