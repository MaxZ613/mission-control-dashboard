import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Locator, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";
import { approveLaunchSettings } from "./helpers/launch";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// wi-i (and wi-i2's What it does line) against the demo server: the Hello summary's headline (what runs, where, the model or profile, a chip per
// callout) over a collapsed "Full summary", for a saved job launch, the collector restart and an agent's launch request
// (tools/demo_agents.py: the launcher's own summaries; the demo never runs a job or restarts anything, and these tests
// never press Approve). Light and dark, at 1440 and 720 px.
const SHOTS = shotsDir("wi-i");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT };
const REPO = "h:7a6b5c4d3e2f1a0b"; // DEMO_LAUNCH_REPO
const AGENT_REQUEST_TEXT = "The brief may have been written by an agent: open it before approving.";
// wi-i2: the soak's and the restart's About sentences (pipeline-templates/jobs/*.json), the headline's first line
const SOAK_ABOUT =
  "Watches the running dashboard and collector for the minutes you pick while you use agents, and records only counts, timings, CPU and RAM; starts no agent.";
const RESTART_ABOUT =
  "Stops the collector and lets its logon task start it again; running agents keep going and are picked up again.";
const THEMES = ["light", "dark"] as const;
type Theme = (typeof THEMES)[number];

const launched = (page: Page) => page.getByRole("region", { name: "Launched" });
const field = (dialog: Locator, id: string) => dialog.locator(`[data-headline-field=${id}] dd`);
/** wi-i2: the headline's first line is What it does, with the job's own sentence. */
async function checkAbout(dialog: Locator, about: string) {
  const first = dialog.locator("[data-summary-headline] [data-headline-field]").first();
  await expect(first).toHaveAttribute("data-headline-field", "about");
  await expect(first.locator("dt")).toHaveText("What it does");
  await expect(field(dialog, "about")).toHaveText(about);
}

const toggle = (dialog: Locator) => dialog.getByRole("button", { name: /^Full summary/ });

async function enrolDemoKey(page: Page, theme: Theme) {
  await openApp(page, { theme });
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

async function axe(page: Page) {
  const result = await new AxeBuilder({ page }).include("[role=dialog]").analyze();
  expect(result.violations.map((v) => v.id)).toEqual([]);
}

/** An agent's request never collapses (wi-i review R2): the headline leads, every line stays in view. */
async function checkOpen(page: Page, dialog: Locator, theme: Theme, name: string, full: string) {
  await expect(dialog.locator("[data-summary-headline]")).toBeVisible();
  await expect(toggle(dialog)).toHaveCount(0);
  const region = dialog.getByRole("region", { name: "Launch summary" });
  await expect(region).toBeVisible();
  await expect(region).toContainText(full);
  await axe(page);
  for (const width of [1440, 720]) {
    await page.setViewportSize({ width, height: 980 });
    await expect(dialog.locator("[data-summary-headline]")).toBeVisible();
    await page.screenshot({
      path: path.join(SHOTS, `${name}-${theme}-${String(width)}.png`),
      animations: "disabled",
    });
  }
  await page.setViewportSize({ width: 1440, height: 980 });
}

/** The headline's checks every kind shares: collapsed, every chip in view, the region hidden; then it opens. */
async function checkDisclosure(page: Page, dialog: Locator, theme: Theme, name: string, full: string) {
  await expect(dialog.locator("[data-summary-headline]")).toBeVisible();
  await expect(toggle(dialog)).toHaveAttribute("aria-expanded", "false");
  await expect(dialog.getByRole("region", { name: "Launch summary" })).toBeHidden();
  for (const chip of await dialog.locator("[data-summary-headline] [data-callout]").all())
    await expect(chip).toBeVisible();
  await axe(page);
  for (const width of [1440, 720]) {
    await page.setViewportSize({ width, height: 980 });
    await expect(toggle(dialog)).toBeVisible();
    await page.screenshot({
      path: path.join(SHOTS, `${name}-${theme}-${String(width)}.png`),
      animations: "disabled",
    });
  }
  await page.setViewportSize({ width: 1440, height: 980 });
  await toggle(dialog).click();
  await expect(toggle(dialog)).toHaveAttribute("aria-expanded", "true");
  const region = dialog.getByRole("region", { name: "Launch summary" });
  await expect(region).toBeVisible();
  await expect(region).toHaveAttribute("tabindex", "0");
  await expect(region).toContainText(full);
  await axe(page);
  await page.screenshot({ path: path.join(SHOTS, `${name}-${theme}-open-1440.png`), animations: "disabled" });
}

async function savedJob(page: Page, job: string) {
  await openAgents(page);
  await launched(page).getByRole("button", { name: "Saved jobs" }).click();
  const dialog = page.getByRole("dialog", { name: "Saved jobs" });
  await dialog.getByRole("radio", { name: job }).click();
  await expect(dialog.getByRole("radio", { name: job })).toBeChecked();
  await dialog.getByRole("button", { name: "Review the job" }).click();
}

async function ask(request: APIRequestContext) {
  const answer = await request.post(`${DEMO}/api/demo/agents/request-launch`, {
    headers: HEADERS,
    data: { template: "implementer", repo: REPO, brief: "docs/briefs/demo-step.md", slot: 4 },
  });
  expect(answer.ok()).toBe(true);
  const body = (await answer.json()) as { status: number; request_id?: string };
  expect(body.status).toBe(200);
  return String(body.request_id);
}

/** Settings → Launch & approvals → "Allow launch requests" on, with the demo Hello. */
async function requestsOn(page: Page) {
  await openSettingsTab(page, "Launch & approvals");
  const card = page.getByRole("region", { name: "Launch", exact: true });
  const toggleRequests = card.getByRole("switch", { name: "Allow launch requests" });
  await toggleRequests.scrollIntoViewIfNeeded();
  await toggleRequests.click();
  const dialog = page.getByRole("dialog", { name: "Approve this settings change?" });
  await dialog.getByRole("button", { name: "Approve with Windows Hello" }).click();
  await expect(dialog).toBeHidden();
  await expect(toggleRequests).toHaveAttribute("aria-checked", "true");
}

test.beforeEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: HEADERS });
});

test.afterEach(async ({ request }) => {
  const reset = await request.post(`${DEMO}/api/demo/agents/reset-launches`, { headers: HEADERS });
  expect(reset.ok()).toBe(true);
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: HEADERS });
});

for (const theme of THEMES) {
  test(`a saved job's Hello summary leads with its headline and the real-profile chip (${theme})`, async ({
    page,
  }) => {
    await enrolDemoKey(page, theme);
    await approveLaunchSettings(page);
    await savedJob(page, "Real-agent soak");
    const dialog = page.getByRole("dialog", { name: "Start Real-agent soak?" });
    await expect(dialog).toBeVisible();
    await checkAbout(dialog, SOAK_ABOUT);
    await expect(field(dialog, "what")).toHaveText("Real-agent soak");
    await expect(field(dialog, "where")).not.toBeEmpty();
    await expect(field(dialog, "model")).toHaveText("No model (a saved job) · real profile");
    const chip = dialog.locator("[data-callout=real-profile]");
    await expect(chip).toBeVisible();
    await expect(chip).toContainText("This run uses your real profile: it can read the app secret."); // (hidden text)
    await checkDisclosure(page, dialog, theme, "job", "Real-agent soak (soak)");
    // the About line is also a row of the full summary (the signed string), under What runs
    await expect(dialog.locator("[data-summary-section=runs]")).toContainText(`About${SOAK_ABOUT}`);
  });

  test(`the collector restart's Hello summary has its headline (${theme})`, async ({ page }) => {
    await enrolDemoKey(page, theme);
    await approveLaunchSettings(page);
    await savedJob(page, "Restart the collector");
    const dialog = page.getByRole("dialog", { name: "Restart the collector?" });
    await expect(dialog).toBeVisible();
    await checkAbout(dialog, RESTART_ABOUT);
    await expect(field(dialog, "what")).toHaveText("Restart the collector");
    await expect(field(dialog, "model")).toHaveText("No model (a dashboard job)");
    await expect(dialog.locator("[data-callout=real-profile]")).toHaveCount(0);
    await checkDisclosure(
      page,
      dialog,
      theme,
      "restart",
      "the collector stops; its logon task starts it again",
    );
  });

  test(`an agent's launch request leads with its warning and its own section, open (${theme})`, async ({
    page,
    request,
  }) => {
    test.setTimeout(90_000);
    await enrolDemoKey(page, theme);
    await approveLaunchSettings(page);
    await requestsOn(page);
    const id = await ask(request);
    await openAgents(page);
    const row = page.locator(`[data-launch-requests] li[data-request="${id}"]`);
    await expect(row).toBeVisible({ timeout: 10_000 });
    await row.getByRole("button", { name: "Review the request for implementer" }).click();
    const dialog = page.getByRole("dialog", { name: "Approve this launch request?" });
    await expect(dialog).toBeVisible();
    const lead = dialog.locator("[data-summary-headline] > :first-child");
    await expect(lead).toHaveText(AGENT_REQUEST_TEXT);
    await expect(lead).toHaveAttribute("data-callout", "agent-request");
    await expect(field(dialog, "what")).not.toBeEmpty();
    await expect(field(dialog, "brief")).toHaveText("docs/briefs/demo-step.md"); // R-I-5: which brief, in view
    await expect(field(dialog, "where")).not.toBeEmpty();
    await expect(field(dialog, "model")).not.toBeEmpty();
    // the agent's claim is never behind a click
    const section = dialog.locator("[data-summary-section=request]");
    await expect(section).toBeVisible();
    await expect(section.getByRole("heading", { name: "Requested by an agent" })).toBeVisible();
    await expect(section).toContainText(`Request${id}`);
    await checkOpen(page, dialog, theme, "request", "Template");
  });
}

// second review R-I-1: a loop launch (guided setup's Hello step) has a headline and shows every line, open
test("a loop launch's Hello summary has its headline and stays open (dark)", async ({ page, request }) => {
  await openApp(page, { theme: "dark" });
  await page
    .getByRole("navigation", { name: "Main" })
    .getByRole("button", { name: /^Agents/ })
    .click();
  const loops = page.getByRole("region", { name: /^Loops( \d+)?$/ });
  await loops.getByRole("button", { name: "New loop" }).first().click(); // s5-loops-list: the top-level one
  const dialog = page.getByRole("dialog", { name: "New loop" });
  await expect(dialog.getByRole("heading", { name: "Step 1 of 4: Loop repo" })).toBeVisible();
  await dialog.getByRole("button", { name: "Next" }).click();
  await dialog.getByRole("button", { name: "Next" }).click();
  await dialog.getByRole("button", { name: "Prepare the summary" }).click();
  await expect(dialog.getByRole("heading", { name: "Step 4 of 4: Approve" })).toBeVisible();
  await expect(dialog.locator("[data-summary-headline]")).toBeVisible();
  await expect(field(dialog, "what")).not.toBeEmpty();
  await expect(toggle(dialog)).toHaveCount(0);
  const region = dialog.locator("[data-launch-summary]");
  await expect(region).toBeVisible();
  await expect(region).toContainText("Grader");
  await axe(page);
  await page.screenshot({ path: path.join(SHOTS, "loop-dark-open-1440.png"), animations: "disabled" });
  await page.keyboard.press("Escape"); // never past the Hello step
  await expect(dialog).toBeHidden();
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: HEADERS })).ok()).toBe(true);
});
