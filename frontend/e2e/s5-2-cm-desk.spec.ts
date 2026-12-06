import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { enrolDemoHello, pairDeskWithHello, resetDemoHello, unpairDeskWithHello } from "./helpers/hello";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 5.2 CM against the demo server: the desk's command tool. The demo stand-in runs the desk's own rules
// (core/agents/desk.py) on its in-memory state; POST /api/demo/agents/desk-command (demo server only) stands in for the
// tool's signed call to the collector, so no key and no collector are involved. Pairing goes through the app's real
// signed settings route. The resets run after every test (reset-b4 also unpairs and clears the desk's log).

const SHOTS = shotsDir("s5-2-cm");
const DEMO_HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
/** The attention answer is polled every 15 s: what a desk command did shows within one poll. */
const POLL = { timeout: 30_000 };

const deskCard = (page: Page) => page.getByRole("region", { name: "Desk" });

async function desk(page: Page, query: string): Promise<{ status: number; result: string }> {
  const answer = await page.request.post(`${DEMO_URL}/api/demo/agents/desk-command?${query}`, {
    headers: DEMO_HEADERS,
  });
  expect(answer.ok()).toBe(true);
  return (await answer.json()) as { status: number; result: string };
}

async function toAgents(page: Page, width: number) {
  if (width <= 720) {
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("menuitem", { name: "Agents" }).click();
  } else
    await page
      .getByRole("navigation", { name: "Main" })
      .getByRole("button", { name: /^Agents/ })
      .click();
  await expect(page.getByRole("list", { name: "Needs attention, oldest first" })).toBeVisible();
}

async function noSideScroll(page: Page) {
  const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
  expect(wide).toBe(false);
}

async function noSeriousAxe(page: Page) {
  const results = await new AxeBuilder({ page }).analyze();
  const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO_URL}/api/demo/agents/reset`, { headers: DEMO_HEADERS });
  await request.post(`${DEMO_URL}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
  await resetDemoHello(request); // 5.2 AS: pairing needs Hello; each test enrols the demo key first
});

for (const width of [1280, 360] as const) {
  test(`pair the desk, a desk snooze shows with its wake time, and open selects the row (${String(width)} px)`, async ({
    page,
  }) => {
    test.slow(); // it waits for the attention poll after each desk command
    await openApp(page, { viewport: { width, height: 900 } });

    // pairing: Settings → Notifications → Desk (5.2 AS: through its Windows Hello step, the demo key enrolled first)
    await enrolDemoHello(page);
    await openSettingsTab(page, "Notifications");
    const card = deskCard(page);
    await expect(card.getByText("Not paired: the desk's commands are refused.")).toBeVisible();
    await pairDeskWithHello(page);
    await expect(card.getByRole("button", { name: "Unpair" })).toBeVisible();
    await expect(card.getByText("No desk commands yet.")).toBeVisible();

    // the desk acts on finished turns only (the user's choice): before one, there is nothing for it to act on
    expect(await desk(page, "command=snooze&minutes=15")).toMatchObject({ status: 200, result: "nothing" });
    for (let n = 0; n < 2; n += 1) {
      const raised = await page.request.post(`${DEMO_URL}/api/demo/agents/raise-b4?kind=finished`, {
        headers: DEMO_HEADERS,
      });
      expect(raised.ok()).toBe(true);
    }

    // a desk "snooze 15" on the oldest finished turn: off the list, in the Snoozed fold with when it comes back
    expect(await desk(page, "command=snooze&minutes=15")).toMatchObject({ status: 200, result: "done" });
    await toAgents(page, width);
    const fold = page.getByRole("button", { name: "Snoozed (1)" });
    await expect(fold).toBeVisible(POLL);
    await fold.click();
    const snoozed = page.getByRole("list", { name: "Snoozed rows" });
    await expect(snoozed.getByRole("listitem")).toHaveCount(1);
    await expect(snoozed.getByRole("listitem").first()).toContainText(/back at \d\d:\d\d/);
    await noSideScroll(page);

    // a desk "open": the app selects the other finished turn (the snoozed one is skipped) and shows its detail
    await openSettingsTab(page, "Notifications");
    expect(await desk(page, "command=open")).toMatchObject({ status: 200, result: "done" });
    await expect(page.locator("[data-detail-open]")).toBeVisible(POLL); // the shell opened the Agents page for it
    await expect(page.locator("#agents-run-detail")).toBeVisible();
    await noSideScroll(page);
    await page.screenshot({ path: path.join(SHOTS, `open-${String(width)}.png`), animations: "disabled" });

    // the Desk card lists the commands, newest first, in plain words (never a run's name)
    await openSettingsTab(page, "Notifications");
    await expect(deskCard(page)).toContainText("never touches anything waiting on you");
    const log = deskCard(page).getByRole("list", { name: "Recent desk commands, newest first" });
    await expect(log.getByRole("listitem")).toHaveCount(3, POLL);
    await expect(log.getByRole("listitem").nth(0)).toContainText("Open");
    await expect(log.getByRole("listitem").nth(1)).toContainText("Snooze 15 min");
    await expect(log.getByRole("listitem").nth(1)).toContainText("done");
    await expect(log.getByRole("listitem").nth(2)).toContainText("nothing: nothing was waiting");
    await noSideScroll(page);
    await deskCard(page).screenshot({
      path: path.join(SHOTS, `desk-card-${String(width)}.png`),
      animations: "disabled",
    });
    await noSeriousAxe(page);

    // unpair (through its Hello step): the card says so
    await unpairDeskWithHello(page);
  });
}
