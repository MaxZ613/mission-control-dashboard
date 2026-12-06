import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 5.2 SN and FO against the demo server: snooze a row, and focus mode. The demo stand-in applies the collector's
// own rules function (core/agents/quiet.py) to state held in memory; POST /api/demo/agents/quiet-expire (demo server
// only) makes every snooze and a timed focus run out now, so the test need not wait 15 minutes. As in the SA spec, the
// app's audio is a fake that records each chime (`window.__mcChimes`), and the browser notifier records each toast
// (`window.__mcToasts`): no real sound or OS toast, ever. The resets run after every test (reset-b4 also clears the
// snoozes and focus).

const SHOTS = shotsDir("s5-2-snfo");
const DEMO_HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const badge = (page: Page) => nav(page).getByTestId("agents-badge");
const needsList = (page: Page) => page.getByRole("list", { name: "Needs attention, oldest first" });
/** The attention answer is polled every 15 s: a change the demo makes by itself shows within one poll. */
const POLL = { timeout: 30_000 };

type Note = { frequency: number };
type WithLogs = Window & { __mcChimes?: Note[][]; __mcToasts?: { shown: { title: string }[] } };

function installFakeAudio(): void {
  const log: Note[][] = [];
  (window as WithLogs).__mcChimes = log;
  const param = () => ({
    setValueAtTime: (v: number) => v,
    linearRampToValueAtTime: () => undefined,
    exponentialRampToValueAtTime: () => undefined,
  });
  class FakeAudioContext {
    state = "running";
    destination = {};
    get currentTime(): number {
      log.push([]);
      return 1;
    }
    resume(): Promise<void> {
      return Promise.resolve();
    }
    createGain() {
      return { gain: param(), connect: () => undefined };
    }
    createOscillator() {
      const note: Note = { frequency: 0 };
      log.at(-1)?.push(note);
      return {
        type: "sine",
        frequency: {
          ...param(),
          setValueAtTime: (v: number) => {
            note.frequency = v;
          },
        },
        connect: () => undefined,
        start: () => undefined,
        stop: () => undefined,
      };
    }
  }
  (window as unknown as { AudioContext: unknown }).AudioContext = FakeAudioContext;
}

const kinds = (page: Page) =>
  page.evaluate(() =>
    ((window as WithLogs).__mcChimes ?? []).map((c) => (c.length === 2 ? "needs" : "turn")),
  );
const titles = (page: Page) =>
  page.evaluate(() => ((window as WithLogs).__mcToasts?.shown ?? []).map((t) => t.title));
const handled = (page: Page) =>
  page.evaluate(() => {
    const raw = localStorage.getItem("mc.alerts.v1");
    return raw === null ? 0 : (JSON.parse(raw) as { seen: unknown[] }).seen.length;
  });

async function post(page: Page, url: string) {
  const answer = await page.request.post(`${DEMO_URL}${url}`, { headers: DEMO_HEADERS });
  expect(answer.ok()).toBe(true);
}

async function noSeriousAxe(page: Page) {
  const results = await new AxeBuilder({ page }).analyze();
  const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}

async function toAgents(page: Page) {
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(needsList(page)).toBeVisible();
}

async function toOverview(page: Page) {
  await nav(page).getByRole("button", { name: "Overview", exact: true }).click();
}

test.beforeEach(async ({ page }) => {
  await page.addInitScript(installFakeAudio);
});

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO_URL}/api/demo/agents/reset`, { headers: DEMO_HEADERS });
  await request.post(`${DEMO_URL}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
});

for (const theme of ["dark", "light"] as const) {
  test(`a row is snoozed, listed with its wake time, and woken with one chime (${theme})`, async ({
    page,
  }) => {
    test.slow(); // it waits for the attention poll after the demo's expiry
    await openApp(page, { theme });
    await expect(badge(page)).toHaveText("3");
    await expect.poll(() => handled(page)).toBe(3); // the runs open at start: the baseline, no chime
    await toAgents(page);
    const first = needsList(page).getByRole("listitem").first();
    await first.getByRole("button", { name: "Snooze" }).click();
    await first.getByRole("group", { name: "Snooze for" }).getByRole("button", { name: "15 min" }).click();
    // off the list, the count and the badge at once; in the Snoozed fold with when it comes back
    await expect(badge(page)).toHaveText("2");
    const fold = page.getByRole("button", { name: "Snoozed (1)" });
    await expect(fold).toBeFocused(); // the row left with its button: the keyboard lands on the fold, not <body>
    await fold.click();
    const snoozed = page.getByRole("list", { name: "Snoozed rows" });
    await expect(snoozed.getByRole("listitem")).toHaveCount(1);
    await expect(snoozed.getByRole("listitem").first()).toContainText(/back at \d\d:\d\d/);
    const card = page.locator('[data-page-card="needs"]');
    await page.mouse.move(0, 0); // off the names: the rename button's hover colour is not the resting look
    await card.screenshot({ path: path.join(SHOTS, `snoozed-fold-${theme}.png`), animations: "disabled" });
    await noSeriousAxe(page);

    // Wake now undoes it: back at once, and no chime (the user did it)
    await snoozed.getByRole("button", { name: "Wake now" }).click();
    await expect(badge(page)).toHaveText("3");
    await expect(page.getByRole("button", { name: /^Snoozed/ })).toHaveCount(0);
    expect(await kinds(page)).toEqual([]);

    // snoozed again, then its time comes up (the demo's expiry) while the user is elsewhere: back, one chime
    const again = needsList(page).getByRole("listitem").first();
    await again.getByRole("button", { name: "Snooze" }).click();
    await again.getByRole("group", { name: "Snooze for" }).getByRole("button", { name: "1 h" }).click();
    await expect(badge(page)).toHaveText("2");
    await toOverview(page);
    await post(page, "/api/demo/agents/quiet-expire");
    await expect(badge(page)).toHaveText("3", POLL);
    await expect.poll(() => kinds(page), POLL).toEqual(["needs"]);
    expect(await titles(page)).toEqual([]); // a chime, not a second toast
  });
}

test("focus mode holds a your-turn toast, never a needs-you one, and sums up when it ends", async ({
  page,
}) => {
  test.slow();
  await openApp(page);
  await expect(badge(page)).toHaveText("3");
  await expect.poll(() => handled(page)).toBe(3);
  await toAgents(page);
  await page.getByRole("button", { name: "Focus mode", exact: true }).click();
  await page.getByRole("group", { name: "Focus for" }).getByRole("button", { name: "30 min" }).click();
  await expect(page.getByRole("status").filter({ hasText: /Focus on until \d\d:\d\d/ })).toBeVisible();
  await page
    .locator("header")
    .first()
    .screenshot({ path: path.join(SHOTS, "focus-header.png"), animations: "disabled" });
  await toOverview(page); // not looking at the Agents page: toasts would show
  const before = (await titles(page)).length;

  await post(page, "/api/demo/agents/raise-b4?kind=finished");
  await expect.poll(() => handled(page), POLL).toBe(4); // the finished turn rose...
  await page.waitForTimeout(500);
  expect((await titles(page)).slice(before)).toEqual([]); // ...and its toast was held

  await post(page, "/api/demo/agents/raise?count=1&kind=approval");
  await expect(badge(page)).toHaveText("4", POLL);
  await expect.poll(async () => (await titles(page)).slice(before), POLL).toHaveLength(1); // needs you still toasts
  expect((await titles(page)).at(-1)).toMatch(/needs approval$/);
  await expect.poll(() => kinds(page)).toEqual(["needs"]); // and chimes
  await expect(badge(page)).toHaveText("4"); // the badge (and the taskbar dot) still show everything

  // the same switch in Settings → Notifications ends it: one quiet summary, no chime
  await openSettingsTab(page, "Notifications");
  await expect(page.getByRole("status").filter({ hasText: /Focus on until/ })).toBeVisible();
  await expect(page.getByRole("switch", { name: "Hold everything while focusing" })).not.toBeChecked();
  await page.screenshot({
    path: path.join(SHOTS, "settings-focus.png"),
    animations: "disabled",
    fullPage: true,
  });
  await page.getByRole("button", { name: "Turn off focus" }).click();
  await expect(page.getByRole("button", { name: "Turn focus on" })).toBeVisible();
  await expect.poll(async () => (await titles(page)).at(-1), POLL).toBe("While you focused: 1 your turn");
  expect(await kinds(page)).toEqual(["needs"]);
});
