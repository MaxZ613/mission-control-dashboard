import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 5.2 SA against the demo server: the app's own chime (src/alerts/sound.ts). No test makes a real sound: before the
// app loads, `window.AudioContext` is replaced by a fake that records each chime's notes on `window.__mcChimes` (one
// chime reads `currentTime` once, so each read opens a new chime). The demo store starts with three runs that need the
// user (the baseline: no chime); POST /api/demo/agents/raise adds a late waiting run and /raise-b4?kind=finished a
// finished turn (tools/demo_agents.py, demo server only); both resets run after every test.

const SHOTS = shotsDir("s5-2-sa");
const DEMO_HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const badge = (page: Page) => nav(page).getByTestId("agents-badge");

interface Note {
  frequency: number;
  peak: number;
}
type WithChimes = Window & { __mcChimes?: Note[][] };

/** The fake audio context, installed before any page script runs. */
function installFakeAudio(): void {
  const log: Note[][] = [];
  (window as WithChimes).__mcChimes = log;
  const param = (onSet: (v: number) => void, onRamp: (v: number) => void) => ({
    setValueAtTime: onSet,
    linearRampToValueAtTime: onRamp,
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
      const node = {
        peak: 0,
        gain: param(
          () => undefined,
          (v) => {
            node.peak = Math.max(node.peak, v);
          },
        ),
        connect: () => undefined,
      };
      return node;
    }
    createOscillator() {
      const note: Note = { frequency: 0, peak: 0 };
      log.at(-1)?.push(note);
      let gain: { peak: number } | undefined;
      return {
        type: "sine",
        frequency: param(
          (v) => {
            note.frequency = v;
          },
          () => undefined,
        ),
        connect: (g: { peak: number }) => {
          gain = g;
        },
        start: () => {
          note.peak = gain?.peak ?? 0;
        },
        stop: () => undefined,
      };
    }
  }
  (window as unknown as { AudioContext: unknown }).AudioContext = FakeAudioContext;
}

const chimes = (page: Page) => page.evaluate(() => (window as WithChimes).__mcChimes ?? []);
const kinds = async (page: Page) => (await chimes(page)).map((c) => (c.length === 2 ? "needs" : "turn"));

/** How many alert ids the app keeps as handled (`mc.alerts.v1`, src/alerts/scheduler.ts): the rises it has seen. */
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

test.beforeEach(async ({ page }) => {
  await page.addInitScript(installFakeAudio);
});

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO_URL}/api/demo/agents/reset`, { headers: DEMO_HEADERS });
  await request.post(`${DEMO_URL}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
});

test("needs you: nothing for the runs open at start, one chime when a new one asks", async ({ page }) => {
  await openApp(page);
  await expect(badge(page)).toHaveText("3");
  // the start-up answer is the baseline: give the app a moment to (wrongly) chime for it
  await expect.poll(() => handled(page)).toBe(3);
  expect(await kinds(page)).toEqual([]);
  await post(page, "/api/demo/agents/raise?count=2&kind=approval");
  await expect(badge(page)).toHaveText("5");
  await expect.poll(() => kinds(page)).toEqual(["needs"]); // two new runs together: one chime
  const [notes] = await chimes(page);
  expect(notes?.map((n) => n.frequency)).toEqual([659.25, 880]);
  expect(notes?.[0]?.peak).toBeCloseTo(0.3 * 0.5); // the default volume, 50
  // a reload: what was already chimed (and is still open) is not chimed again
  await page.reload();
  await expect(badge(page)).toHaveText("5");
  await expect.poll(() => page.evaluate(() => document.readyState)).toBe("complete");
  expect(await kinds(page)).toEqual([]);
});

test("Settings → Notifications: the chime's switches, volume and test buttons; your turn when switched on", async ({
  page,
}) => {
  await openApp(page);
  await openSettingsTab(page, "Notifications");
  const needs = page.getByRole("switch", { name: "Sound when an agent needs you" });
  const turn = page.getByRole("switch", { name: "Sound when it is your turn" });
  const volume = page.getByRole("slider", { name: "Sound volume" });
  await expect(needs).toBeChecked();
  await expect(turn).not.toBeChecked();
  await expect(volume).toHaveValue("50");
  await volume.fill("80");
  await expect(volume).toHaveAttribute("aria-valuetext", "80 %");
  await page.getByRole("button", { name: "Test sound: Sound when it is your turn" }).click();
  await expect
    .poll(() => chimes(page))
    .toEqual([[{ frequency: 440, peak: expect.closeTo(0.3 * 0.8 * 0.5, 5) }]]);
  await turn.click();
  await expect(turn).toBeChecked();
  await page.screenshot({
    path: path.join(SHOTS, "settings-sound.png"),
    animations: "disabled",
    fullPage: true,
  });
  await noSeriousAxe(page);

  // back to the dashboard (the settings are saved): a finished turn rises, the softer chime plays
  await page.reload();
  await expect(badge(page)).toHaveText("3");
  await nav(page).getByRole("button", { name: "Overview", exact: true }).click();
  await expect.poll(() => handled(page)).toBe(3);
  const before = (await kinds(page)).length;
  await post(page, "/api/demo/agents/raise-b4?kind=finished");
  await expect.poll(async () => (await kinds(page)).slice(before)).toEqual(["turn"]);
  const last = (await chimes(page)).at(-1);
  expect(last?.[0]?.peak).toBeCloseTo(0.3 * 0.8 * 0.5);
});

test("switched off, a new run that needs you makes no chime", async ({ page }) => {
  await openApp(page);
  await openSettingsTab(page, "Notifications");
  await page.getByRole("switch", { name: "Sound when an agent needs you" }).click();
  await page.reload();
  await expect(badge(page)).toHaveText("3");
  await post(page, "/api/demo/agents/raise?count=1&kind=input");
  await expect(badge(page)).toHaveText("4");
  // the new run's alert has been handled (the rise was seen), and still no chime
  await expect.poll(() => handled(page)).toBe(4);
  expect(await kinds(page)).toEqual([]);
});
