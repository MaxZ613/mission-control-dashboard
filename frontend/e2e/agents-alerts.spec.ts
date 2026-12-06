import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { GROUP_WINDOW_MS } from "../src/alerts/scheduler";
import { extendTimeout, ONE_SHOT, openApp } from "./helpers/app";
import { setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 3 A4 against the demo server. There is no OS toast in a browser: the app's notifier records each toast on
// `window.__mcToasts` (src/alerts/notifier.ts), which this spec reads and "clicks". The demo store starts with three runs
// that need the user; POST /api/demo/agents/raise adds late waiting runs (tools/demo_agents.py, demo server only) and
// POST /api/demo/agents/reset puts the store back, after every test, so the other specs see the usual data.

const SHOTS = shotsDir("s3-a4");
const shot = (page: Page, name: string, fullPage = false) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage });
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const DEMO_HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT }; // ONE_SHOT: see helpers/app.ts
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const agentsEntry = (page: Page) => nav(page).getByRole("button", { name: /^Agents/ });
/** A toast right after the start-up summary waits for the end of its 10 s grouping window (src/alerts/scheduler.ts). */
const PACED = { timeout: GROUP_WINDOW_MS + 6_000 };
const attention = (page: Page) => page.getByRole("list", { name: "Needs attention, oldest first" });

interface Recorded {
  id: number;
  title: string;
  body: string;
}
/** What the app's browser notifier keeps on the window (src/alerts/notifier.ts ToastLog). */
type WithLog = Window & { __mcToasts?: { shown: Recorded[]; click: (id: number | null) => void } };

const toasts = (page: Page) =>
  page.evaluate(() => ((window as WithLog).__mcToasts?.shown ?? []).map((t) => ({ ...t })));
const titles = async (page: Page) => (await toasts(page)).map((t) => t.title);
const click = (page: Page, id: number) =>
  page.evaluate((toastId) => {
    (window as WithLog).__mcToasts?.click(toastId);
  }, id);

/** How many alert ids the app keeps as handled (`mc.alerts.v1`, src/alerts/scheduler.ts); 0 before the first answer. */
const handledCount = (page: Page) =>
  page.evaluate(() => {
    const raw = localStorage.getItem("mc.alerts.v1");
    return raw === null ? 0 : (JSON.parse(raw) as { seen: unknown[] }).seen.length;
  });

async function raise(page: Page, count = 1, kind: "approval" | "input" = "approval") {
  const answer = await page.request.post(
    `${DEMO}/api/demo/agents/raise?count=${String(count)}&kind=${kind}`,
    {
      headers: DEMO_HEADERS,
    },
  );
  expect(answer.ok()).toBe(true);
}

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/agents/reset`, { headers: DEMO_HEADERS });
});

/**
 * Opens the app on Overview as a first start (nothing handled yet) and waits for the start-up summary (the demo's three
 * runs that need the user). `openApp` loads the page twice, and the first load already handled the three alerts: that
 * reload showing nothing is the "never twice" rule, checked here before the store of handled alerts is cleared.
 */
async function start(page: Page, options: Parameters<typeof openApp>[1] = {}) {
  // HC-flake: these tests wait out the app's 10 s grouping window on purpose (a toast right after the summary is due at
  // its end), so that wait is added to the test's own budget instead of eating the time left for starting the app
  extendTimeout(GROUP_WINDOW_MS);
  await openApp(page, options);
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("3");
  // HC-flake: openApp reloads right after its first load's `load` event, which can come before that load's first
  // attention answer, so which load handled the three alerts is a race (the reload's summary then failed the check
  // below; "a reload before the first answer..." pins that). Wait until they are handled and kept, then reload.
  await expect.poll(() => handledCount(page)).toBe(3);
  await page.reload();
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("3");
  await page.waitForTimeout(500); // a negative check: the reload shows no toast for alerts a load before it handled
  expect(await titles(page)).toEqual([]);
  await page.evaluate(() => {
    localStorage.removeItem("mc.alerts.v1");
  });
  await page.reload();
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("3");
  await expect.poll(() => titles(page)).toEqual(["3 agents need you"]);
}

test("at start one summary toast; a run that starts waiting is one toast with the project at privacy off, and the badge counts it", async ({
  page,
}) => {
  await start(page);
  await raise(page);
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("4");
  await expect(agentsEntry(page)).toHaveAccessibleName("Agents, 4 need attention");
  await expect
    .poll(() => titles(page), PACED)
    .toEqual(["3 agents need you", "DemoProject Lyra needs approval"]);
  const [, single] = await toasts(page);
  expect(single?.body).toBe("Mission Control · Agents");
  // the in-app list shows each one
  await agentsEntry(page).click();
  await expect(attention(page).getByRole("listitem")).toHaveCount(4);
});

test("a reload before the first attention answer leaves nothing handled, so the reload gives the summary", async ({
  page,
}) => {
  // HC-flake: the race start() used to lose, played every time: no load before the reload gets an attention answer
  const ATTENTION = /\/api\/agents\/attention/;
  let held = 0;
  await page.route(ATTENTION, (route) => {
    held += 1;
    return route.abort();
  });
  await openApp(page);
  expect(held).toBeGreaterThan(0);
  expect(await handledCount(page)).toBe(0); // nothing was shown, so nothing is kept as handled
  await page.unroute(ATTENTION);
  await page.reload();
  await expect.poll(() => titles(page)).toEqual(["3 agents need you"]);
  expect(await handledCount(page)).toBe(3);
});

test("a click on the toast opens the Agents page with that run highlighted", async ({ page }) => {
  await start(page);
  await raise(page);
  await expect.poll(async () => (await toasts(page)).length, PACED).toBe(2);
  const toast = (await toasts(page))[1];
  await click(page, toast?.id ?? -1);
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  const marked = attention(page).locator('[aria-current="true"]');
  await expect(marked).toHaveCount(1);
  await expect(marked).toContainText("DemoProject Lyra");
  await expect(marked).toContainText("Needs approval");
  const board = page.getByRole("tree", { name: "Live agents" });
  await expect(board.locator('[aria-current="true"]')).toHaveCount(1);
  await shot(page, "click-highlight");
});

test("a click on a toast whose run is no longer waiting says so", async ({ page, request }) => {
  await start(page);
  await raise(page);
  await expect.poll(async () => (await toasts(page)).length, PACED).toBe(2);
  const toast = (await toasts(page))[1];
  await request.post(`${DEMO}/api/demo/agents/reset`, { headers: DEMO_HEADERS }); // answered meanwhile
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("3");
  await click(page, toast?.id ?? -1);
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(page.getByText("That agent is no longer waiting.")).toBeVisible();
  await shot(page, "no-longer-waiting");
});

test("no toast while the Agents page is open and in front; the badge still counts", async ({ page }) => {
  await start(page);
  await agentsEntry(page).click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await raise(page);
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("4");
  await expect(attention(page).getByRole("listitem")).toHaveCount(4);
  // leaving the page later does not bring the acknowledged alert back as a toast
  await nav(page).getByRole("button", { name: "Overview", exact: true }).click();
  await page.waitForTimeout(1500); // a negative check: give a wrong toast the time to appear (a poll and a notice)
  expect(await titles(page)).toEqual(["3 agents need you"]);
});

test("at privacy semi a toast names no project", async ({ page }) => {
  await start(page);
  await setPrivacy(page, "semi");
  await raise(page, 1, "input");
  await expect.poll(() => titles(page), PACED).toEqual(["3 agents need you", "An agent needs input"]);
  for (const title of await titles(page)) expect(title).not.toContain("DemoProject");
});

test("a burst of 50 waiting runs is at most two toasts", async ({ page }) => {
  await start(page);
  extendTimeout(GROUP_WINDOW_MS); // and the 11 s negative check across one more window
  await raise(page, 50);
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("53");
  // inside the start-up summary's window, so all 50 wait and are one toast at its end
  await expect
    .poll(async () => (await titles(page)).slice(1), { timeout: 20_000 })
    .toEqual(["50 agents need you"]);
  await page.waitForTimeout(11_000); // a negative check across one more window: nothing else is shown
  expect((await titles(page)).length - 1).toBeLessThanOrEqual(2);
  expect(await titles(page)).toEqual(["3 agents need you", "50 agents need you"]);
});

test("Settings → Notifications: on by default, per kind, a test notification, saved across a reload", async ({
  page,
}) => {
  await start(page);
  await openSettingsTab(page, "Notifications");
  const section = page.getByRole("region", { name: "Notifications" });
  await section.scrollIntoViewIfNeeded();
  const main = section.getByRole("switch", { name: "Agent notifications" });
  await expect(main).toBeChecked();
  await section.getByRole("button", { name: "Send a test notification" }).click();
  await expect(section.getByRole("status")).toContainText("Test notification sent");
  await expect.poll(() => titles(page)).toContain("Mission Control");
  await shot(page, "settings-notifications");
  await section.getByRole("switch", { name: "Needs input" }).click();
  await page.reload();
  await openSettingsTab(page, "Notifications");
  await expect(
    page.getByRole("region", { name: "Notifications" }).getByRole("switch", { name: "Needs input" }),
  ).not.toBeChecked();
  // and an input alert is then never a toast
  await nav(page).getByRole("button", { name: "Overview", exact: true }).click();
  const before = (await titles(page)).length;
  await raise(page, 1, "input");
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("4");
  await page.waitForTimeout(1500); // a negative check
  expect(await titles(page)).toHaveLength(before);
});

test("pictures: the Agents page after a click, light theme", async ({ page }) => {
  await start(page, { theme: "light" });
  await raise(page);
  await expect.poll(async () => (await toasts(page)).length, PACED).toBe(2);
  await click(page, (await toasts(page))[1]?.id ?? -1);
  await expect(attention(page).locator('[aria-current="true"]')).toHaveCount(1);
  await shot(page, "click-highlight-light");
});
