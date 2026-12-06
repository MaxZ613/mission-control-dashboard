import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { approveLaunchSettings } from "./helpers/launch";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// B8c against the demo server (tools/demo_agents.py): POST /api/demo/agents/request-launch stands in for an agent's
// signed /ingest/launch-request and goes to the REAL launcher's request_launch (the same checks and fixed errors). The
// user turns requests on with Hello (Settings → Launch & approvals), reviews a request on the Agents page (Needs you →
// Launch requests) and approves it with the demo Hello key; the launch reset after each test turns requests off again.
const SHOTS = shotsDir("s4-b8c");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const REPO = "h:7a6b5c4d3e2f1a0b"; // DEMO_LAUNCH_REPO
const CLAIMED = "00000001-0000-4000-8000-000000000001"; // the demo board's first run
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const aside = (page: Page) => page.locator("aside");
// (second review M2) a section of the agents-attention widget: the page's Needs you panel, and the Grid layout's card
const requests = (page: Page) => page.locator("[data-launch-requests]");

interface Asked {
  status: number;
  request_id?: string;
  error?: string;
}

async function ask(request: APIRequestContext, body: Record<string, unknown>): Promise<Asked> {
  const answer = await request.post(`${DEMO}/api/demo/agents/request-launch`, {
    headers: ORIGIN,
    data: body,
  });
  expect(answer.ok()).toBe(true);
  return (await answer.json()) as Asked;
}

const implementer = (slot: number, extra: Record<string, unknown> = {}) => ({
  template: "implementer",
  repo: REPO,
  brief: "docs/briefs/demo-step.md",
  slot,
  ...extra,
});

async function enrolDemoKey(page: Page, theme: "dark" | "light") {
  await openApp(page, { theme });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
}

/** Settings → Launch & approvals → "Allow launch requests": on needs the demo Hello; off never does. Leaves the
 * Settings page open. */
async function switchRequests(page: Page, on: boolean) {
  await openSettingsTab(page, "Launch & approvals");
  const card = page.getByRole("region", { name: "Launch", exact: true });
  const toggle = card.getByRole("switch", { name: "Allow launch requests" });
  await toggle.scrollIntoViewIfNeeded();
  await toggle.click();
  if (on) {
    const dialog = page.getByRole("dialog", { name: "Approve this settings change?" });
    await expect(dialog).toContainText("Launch requestsoff -> on"); // (a key/value row)
    await dialog.getByRole("button", { name: "Approve with Windows Hello" }).click();
    await expect(dialog).toBeHidden();
  }
  await expect(toggle).toHaveAttribute("aria-checked", on ? "true" : "false");
}

async function openAgents(page: Page) {
  await aside(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(page.getByRole("region", { name: "Needs you" })).toBeVisible();
}

async function axe(page: Page, include: string) {
  const result = await new AxeBuilder({ page }).include(include).analyze();
  expect(result.violations.map((v) => v.id)).toEqual([]);
}

test.beforeEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

test.afterEach(async ({ request }) => {
  // forget this test's launches and requests and turn requests off again (B8c: the reset does both)
  const reset = await request.post(`${DEMO}/api/demo/agents/reset-launches`, { headers: ORIGIN });
  expect(reset.ok()).toBe(true);
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

test("requests are refused while off; on (with Hello), a request is reviewed and approved with Hello, then gone", async ({
  page,
  request,
}) => {
  test.setTimeout(90_000);
  expect(await ask(request, implementer(4))).toEqual({ status: 403, error: "requests off" });
  await enrolDemoKey(page, "dark");
  await approveLaunchSettings(page);
  await switchRequests(page, true);
  const asked = await ask(request, implementer(4, { claimed_session: CLAIMED }));
  expect(asked.status).toBe(200);
  expect(asked.request_id).toMatch(/^[0-9a-f-]{36}$/);

  await openAgents(page);
  const group = requests(page);
  await expect(group).toBeVisible({ timeout: 10_000 });
  const row = group.locator(`li[data-request="${String(asked.request_id)}"]`);
  await expect(row).toContainText("implementer");
  await expect(row).toContainText("docs/briefs/demo-step.md");
  await expect(row).toContainText("slot 4");
  await expect(row.locator("[data-request-claim]")).toHaveAttribute("data-request-claim", "run");
  await expect(row).toContainText("Claims to be");

  await row.getByRole("button", { name: "Review the request for implementer" }).click();
  const dialog = page.getByRole("dialog", { name: "Approve this launch request?" });
  await expect(dialog).toBeVisible();
  await expect(dialog.locator("[data-callout=agent-request]")).toBeVisible();
  await expect(dialog.getByRole("heading", { name: "Requested by an agent" })).toBeVisible();
  await expect(dialog.locator("[data-summary-section=request]")).toContainText(
    `Request${String(asked.request_id)}`,
  );
  await expect(dialog.locator("[data-summary-section=request]")).toContainText("Brief (first lines):");
  await expect(dialog.locator("[data-request-note]")).toContainText("the agent's own claim");
  await shot(page, "request-dialog-dark");
  await axe(page, "[role=dialog]");
  await dialog.getByRole("button", { name: "Approve with Windows Hello" }).click();
  await expect(dialog).toBeHidden();
  await expect(group).toBeHidden({ timeout: 10_000 });
  const launched = page.getByRole("region", { name: "Launched" });
  await expect(launched.locator("tr[data-launch]")).toHaveCount(1, { timeout: 10_000 });
  await expect(launched).toContainText("implementer");
  // the approved request is closed: asking for it again opens a new one
  const again = await ask(request, implementer(4, { claimed_session: CLAIMED }));
  expect(again.status).toBe(200);
  expect(again.request_id).not.toBe(asked.request_id);
});

test("three open at most, an identical one is a no-op, Dismiss and Dismiss all, and off ends them", async ({
  page,
  request,
}) => {
  test.setTimeout(90_000);
  await enrolDemoKey(page, "light");
  await approveLaunchSettings(page);
  await switchRequests(page, true);
  expect(await ask(request, implementer(4, { template: "nope" }))).toEqual({
    status: 400,
    error: "not an option",
  });
  const ids: string[] = [];
  for (const slot of [1, 2, 3]) {
    // slot 3 claims a session, so its repeat below can be told apart
    const asked = await ask(request, implementer(slot, slot === 3 ? { claimed_session: CLAIMED } : {}));
    expect(asked.status).toBe(200);
    ids.push(String(asked.request_id));
  }
  expect(await ask(request, implementer(5))).toEqual({ status: 429, error: "too many requests" });
  // an identical request while one is open is a no-op (C1a): a sessionless repeat is told only that one is open, never
  // its id; a repeat claiming the same session gets the open one's id
  expect(await ask(request, implementer(2))).toEqual({ status: 200, ok: true, state: "open" });
  expect((await ask(request, implementer(3, { claimed_session: CLAIMED }))).request_id).toBe(ids[2]);
  expect(await ask(request, { template: "implementer", repo: REPO, prompt: "x" })).toEqual({
    status: 400,
    error: "bad request",
  });

  await openAgents(page);
  const group = requests(page);
  await expect(group.locator("li[data-request]")).toHaveCount(3, { timeout: 10_000 });
  await expect(group.locator("[data-request-claim=none]").first()).toBeVisible();
  await shot(page, "requests-light");
  await axe(page, "[data-launch-requests]");
  await group
    .locator(`li[data-request="${String(ids[0])}"]`)
    .getByRole("button", { name: "Dismiss the request for implementer" })
    .click();
  await expect(group.locator("li[data-request]")).toHaveCount(2);
  await group.getByRole("button", { name: "Dismiss all" }).click();
  await expect(group).toBeHidden();

  expect((await ask(request, implementer(6))).status).toBe(200);
  await expect(requests(page).locator("li[data-request]")).toHaveCount(1, { timeout: 10_000 });
  await switchRequests(page, false); // off: no Hello, and the open request ends
  await openAgents(page);
  await expect(requests(page)).toBeHidden({ timeout: 10_000 });
  expect(await ask(request, implementer(6))).toEqual({ status: 403, error: "requests off" });
});

test("the requests group at phone width, dark: it wraps, no horizontal scroll", async ({ page, request }) => {
  test.setTimeout(60_000);
  await enrolDemoKey(page, "dark");
  await approveLaunchSettings(page);
  await switchRequests(page, true);
  expect((await ask(request, implementer(4, { claimed_session: CLAIMED }))).status).toBe(200);
  expect((await ask(request, implementer(5))).status).toBe(200);
  await openAgents(page); // (the sidebar is a menu at phone width: open the page first)
  await page.setViewportSize({ width: 375, height: 812 });
  const group = requests(page);
  await expect(group.locator("li[data-request]")).toHaveCount(2, { timeout: 10_000 });
  await group.scrollIntoViewIfNeeded();
  await shot(page, "requests-dark-phone");
  const overflow = await page.evaluate(() => ({
    page: document.documentElement.scrollWidth - window.innerWidth,
    group: Math.max(
      0,
      ...[...document.querySelectorAll("[data-launch-requests] *")].map(
        (el) => el.getBoundingClientRect().right - window.innerWidth,
      ),
    ),
  }));
  expect(overflow.page).toBeLessThanOrEqual(0);
  expect(overflow.group).toBeLessThanOrEqual(0);
});
