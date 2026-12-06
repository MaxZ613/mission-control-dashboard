import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText, findLeaks, forbiddenAt, privateData, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-p2b");
const panel = (page: Page) => page.getByRole("region", { name: "Deadlines" });
const rows = (page: Page) => panel(page).getByRole("listitem");

/**
 * Serves the demo's own `/api/deadlines` answer with one change: the `tasks` come from `make(elapsedSeconds)`, so the
 * test controls what the backend says as real time passes (the demo file only changes every 5 minutes).
 */
// (A8) a mocked route still awaiting route.fetch() when its test ends throws "Response has been disposed" and fails the
// test (seen once in a full run): every test drops its routes first, ignoring a handler that is mid-flight
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

async function mockTasks(page: Page, make: (elapsed: number) => object[]) {
  const t0 = Date.now();
  await page.route(/\/api\/deadlines$/, async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const real = await route.fetch();
    const body = (await real.json()) as Record<string, unknown>;
    return route.fulfill({
      response: real,
      json: { ...body, tasks: make((Date.now() - t0) / 1000) },
    });
  });
}

const task = (over: Record<string, unknown>) => ({
  id: "t1",
  name: "Mock Task",
  alias: "",
  start: "2026-01-01T00:00:00+00:00",
  deadline: "2026-01-02T00:00:00+00:00",
  completed: false,
  state: "active",
  remaining_seconds: 600,
  grace_remaining_seconds: 4200,
  progress: 0.5,
  status: "yellow",
  ...over,
});

const DEMO = DEMO_URL;
const ORIGIN = APP_ORIGIN;
interface ApiTask {
  id: string;
  name: string;
  completed: boolean;
}

/** Puts the demo's completed flags back as the demo file has them (only Foxtrot), so the next test sees the same list. */
async function restoreDemoFlags(page: Page) {
  const { tasks } = (await (
    await page.request.get(`${DEMO}/api/deadlines`, { headers: ONE_SHOT })
  ).json()) as { tasks: ApiTask[] };
  for (const t of tasks) {
    const wanted = t.name === "Demo Secret Task Foxtrot";
    if (t.completed === wanted) continue;
    await page.request.post(`${DEMO}/api/deadlines/${t.id}/${wanted ? "complete" : "uncomplete"}`, {
      headers: { Origin: ORIGIN, ...ONE_SHOT },
    });
  }
}
const markBravo = (page: Page) =>
  panel(page).getByRole("button", { name: "Mark Demo Secret Task Bravo complete" });

test.describe("mark a task complete", () => {
  test.afterEach(async ({ page }) => {
    await restoreDemoFlags(page);
  });

  test("the task disappears at once, an Undo bar shows, and it is still gone after a reload", async ({
    page,
  }) => {
    await openApp(page);
    await expect(rows(page)).toHaveCount(6);
    await markBravo(page).click();
    await expect(rows(page)).toHaveCount(5);
    await expect(rows(page).filter({ hasText: "Task Bravo" })).toHaveCount(0);
    const bar = panel(page).getByRole("status");
    await expect(bar).toContainText("Task completed");
    await expect(bar.getByRole("button", { name: /^Undo completing/ })).toBeVisible();
    // Focus stayed in the card: on the next row's button (Alpha follows Bravo).
    await expect(
      panel(page).getByRole("button", { name: "Mark Demo Secret Task Alpha complete" }),
    ).toBeFocused();
    await page.reload();
    await expect(rows(page)).toHaveCount(5);
    await expect(panel(page).getByText("Demo Secret Task Bravo")).toHaveCount(0);
    await expect(panel(page).getByText("5 open")).toBeVisible();
  });

  test("Undo brings it back, and also after a reload", async ({ page }) => {
    await openApp(page);
    await markBravo(page).click();
    await expect(rows(page)).toHaveCount(5);
    await panel(page)
      .getByRole("button", { name: /^Undo completing/ })
      .click();
    await expect(rows(page)).toHaveCount(6);
    await expect(panel(page).getByText("Demo Secret Task Bravo")).toBeVisible();
    await expect(panel(page).getByRole("button", { name: /^Undo/ })).toHaveCount(0);
    await page.reload();
    await expect(rows(page)).toHaveCount(6);
    await expect(panel(page).getByText("Demo Secret Task Bravo")).toBeVisible();
  });

  test("a task marked while an Undo is still in flight gets its own Undo bar", async ({ page }) => {
    // (A8 fix round) the case the privacy test no longer covers: the next completion is clicked at once, with the undo
    // request held for 1.5 s. Before A8 the click guard dropped it silently (the widget fix; a Vitest case covers it too).
    let landed = false;
    await page.route(/\/api\/deadlines\/[^/]+\/uncomplete$/, async (route) => {
      await new Promise((resolve) => setTimeout(resolve, 1500));
      await route.continue();
      landed = true;
    });
    await openApp(page);
    await markBravo(page).click();
    await panel(page)
      .getByRole("button", { name: /^Undo completing/ })
      .click();
    await panel(page)
      .getByRole("button", { name: /^Mark (?!Demo Secret Task Bravo)/ })
      .first()
      .click();
    const undoOther = panel(page).getByRole("button", {
      name: /^Undo completing (?!Demo Secret Task Bravo)/,
    });
    await expect(undoOther).toBeVisible();
    await expect(panel(page).getByText("Demo Secret Task Bravo")).toBeVisible();
    await expect.poll(() => landed).toBe(true); // the held undo has landed: the second completion and its bar are untouched
    await expect(undoOther).toBeVisible();
    await expect(rows(page)).toHaveCount(5);
  });

  test("the Undo bar leaves by itself", async ({ page }) => {
    await openApp(page);
    await markBravo(page).click();
    await expect(panel(page).getByRole("button", { name: /^Undo/ })).toBeVisible();
    await expect(panel(page).getByRole("button", { name: /^Undo/ })).toHaveCount(0, { timeout: 9000 });
    await expect(rows(page)).toHaveCount(5);
  });

  test("a request the backend refuses brings the row back with a short error", async ({ page }) => {
    await page.route(/\/api\/deadlines\/[^/]+\/complete$/, (route) =>
      route.fulfill({
        status: 404,
        json: { detail: { message: "unknown task", error: null } },
      }),
    );
    await openApp(page);
    await markBravo(page).click();
    await expect(panel(page).getByRole("alert")).toContainText("Couldn't mark it complete");
    await expect(rows(page)).toHaveCount(6);
  });

  test("privacy: the button and the Undo bar leak nothing at semi and full", async ({ page }) => {
    await openApp(page);
    await setPrivacy(page, "semi");
    await panel(page).getByRole("button", { name: "Mark DemoAlias-B complete" }).click();
    await expect(panel(page).getByRole("button", { name: "Undo completing DemoAlias-B" })).toBeVisible();
    await expectNoPrivateText(page, "semi");
    await panel(page)
      .getByRole("button", { name: /^Undo completing/ })
      .click();
    // (A8) this test is about privacy, so the undo lands before the next completion starts. The failure seen once in a full
    // run (the next completion lost its Undo bar) was the 500 ms click guard, now ended by Undo; the in-flight case has its
    // own test above
    await expect(rows(page)).toHaveCount(6);
    await expect(panel(page).getByRole("button", { name: /^Undo/ })).toHaveCount(0);
    await setPrivacy(page, "full");
    await panel(page)
      .getByRole("button", { name: /^Mark task \d complete$/ })
      .first()
      .click();
    await expect(panel(page).getByRole("button", { name: /^Undo completing task \d$/ })).toBeVisible();
    await expectNoPrivateText(page, "full");
  });

  for (const theme of ["dark", "light"] as const) {
    test(`axe finds nothing serious or critical with the Undo bar open (${theme})`, async ({ page }) => {
      await openApp(page, { theme, layout: "overview" });
      await markBravo(page).click();
      await expect(panel(page).getByRole("button", { name: /^Undo/ })).toBeVisible();
      const results = await new AxeBuilder({ page }).analyze();
      const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
      expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
      await panel(page).scrollIntoViewIfNeeded();
      await panel(page).screenshot({ path: path.join(SHOTS, `deadlines-undo-${theme}.png`) });
    });
  }
});

// --- wi-b: add, edit and remove ----------------------------------------------------------------------------------------

const WIB_SHOTS = shotsDir("wi-b");
const DEMO_NAMES = /^Demo Secret Task [A-G][a-z]+$/;
const ADDED = { name: "WiB Added Kilo Private", alias: "WiB-K" };
const EDITED = { name: "WiB Edited Lima Private", alias: "WiB-L" };
const dialog = (page: Page) => page.getByRole("dialog");

/** Removes every task this file added (anything that is not one of the demo's seven), so the next test sees six rows. */
async function removeAddedTasks(page: Page) {
  const { tasks } = (await (
    await page.request.get(`${DEMO}/api/deadlines`, { headers: ONE_SHOT })
  ).json()) as { tasks: ApiTask[] };
  for (const t of tasks.filter((x) => !DEMO_NAMES.test(x.name)))
    await page.request.delete(`${DEMO}/api/deadlines/${t.id}`, { headers: { Origin: ORIGIN, ...ONE_SHOT } });
}

/** Local `YYYY-MM-DDTHH:MM` for a time `hours` from now (what a datetime-local box takes). */
function localInput(hours: number): string {
  const d = new Date(Date.now() + hours * 3_600_000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${String(d.getFullYear())}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

async function addThroughTheCard(page: Page, task: { name: string; alias: string }) {
  await panel(page).getByRole("button", { name: "Add deadline" }).click();
  await dialog(page).getByLabel("Name", { exact: true }).fill(task.name);
  await dialog(page).getByLabel("Short name").fill(task.alias);
  await dialog(page).getByLabel("Deadline").fill(localInput(30));
  await dialog(page).getByRole("button", { name: "Save" }).click();
  await expect(dialog(page)).toHaveCount(0);
}

test.describe("add, edit and remove a deadline (wi-b)", () => {
  test.afterEach(async ({ page }) => {
    await removeAddedTasks(page);
  });

  test("a task added in the card shows in the list, an edit changes it, and Remove takes it away", async ({
    page,
  }) => {
    await openApp(page);
    await expect(rows(page)).toHaveCount(6);
    await addThroughTheCard(page, ADDED);
    await expect(rows(page)).toHaveCount(7);
    await expect(rows(page).filter({ hasText: ADDED.name })).toHaveCount(1);
    await expect(panel(page).getByRole("button", { name: "Add deadline" })).toBeFocused();
    await page.reload(); // it is in the file, not only in the page
    await expect(rows(page).filter({ hasText: ADDED.name })).toHaveCount(1);

    await panel(page)
      .getByRole("button", { name: `More actions for ${ADDED.name}` })
      .click();
    await page.getByRole("menuitem", { name: "Edit" }).click();
    await expect(dialog(page).getByLabel("Name", { exact: true })).toHaveValue(ADDED.name);
    await dialog(page).getByLabel("Name", { exact: true }).fill(EDITED.name);
    await dialog(page).getByLabel("Short name").fill(EDITED.alias);
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect(rows(page).filter({ hasText: EDITED.name })).toHaveCount(1);
    await expect(rows(page).filter({ hasText: ADDED.name })).toHaveCount(0);
    await expect(panel(page).getByRole("button", { name: `More actions for ${EDITED.name}` })).toBeFocused();

    await panel(page)
      .getByRole("button", { name: `More actions for ${EDITED.name}` })
      .click();
    await page.getByRole("menuitem", { name: "Remove" }).click();
    await expect(dialog(page)).toContainText("It isn't archived; a backup of the file is kept.");
    await dialog(page).getByRole("button", { name: "Remove" }).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect(rows(page)).toHaveCount(6);
    await expect(rows(page).filter({ hasText: EDITED.name })).toHaveCount(0);
    await page.reload();
    await expect(rows(page)).toHaveCount(6);
  });

  test("privacy: a task added in the test leaks nothing at semi and full, with the menu and the edit dialog open", async ({
    page,
  }) => {
    await openApp(page);
    await addThroughTheCard(page, ADDED);
    await setPrivacy(page, "semi");
    await expectNoPrivateText(page, "semi");
    expect(await findLeaks(page, [ADDED.name])).toEqual([]);
    await expect(panel(page).getByText(ADDED.alias)).toBeVisible(); // semi shows the alias, as V1 does
    await panel(page)
      .getByRole("button", { name: `More actions for ${ADDED.alias}` })
      .click();
    await page.getByRole("menuitem", { name: "Edit" }).click();
    await expect(dialog(page).getByLabel("Name", { exact: true })).toHaveValue("");
    expect(await findLeaks(page, [ADDED.name, ...forbiddenAt("semi")])).toEqual([]);
    await page.keyboard.press("Escape");
    await setPrivacy(page, "full");
    expect(await findLeaks(page, [ADDED.name, ADDED.alias, ...forbiddenAt("full")])).toEqual([]);
    await panel(page)
      .getByRole("button", { name: /^More actions for task \d$/ })
      .first()
      .click();
    await page.getByRole("menuitem", { name: "Remove" }).click();
    expect(await findLeaks(page, [ADDED.name, ADDED.alias, ...forbiddenAt("full")])).toEqual([]);
  });

  test("the Add button's target is 44px tall although the pill is drawn smaller", async ({ page }) => {
    await openApp(page);
    const add = panel(page).getByRole("button", { name: "Add deadline" });
    await add.scrollIntoViewIfNeeded(); // elementFromPoint only sees what is on screen
    const box = await add.boundingBox();
    if (box === null) throw new Error("no Add button");
    const hit = await page.evaluate(
      ({ x, top, bottom }) => {
        const at = (y: number) => document.elementFromPoint(x, y)?.closest("button")?.textContent ?? null;
        return { top: at(top), bottom: at(bottom - 1) };
      },
      { x: box.x + box.width / 2, top: box.y + box.height - 44 + 1, bottom: box.y + box.height },
    );
    expect(hit).toEqual({ top: "Add deadline", bottom: "Add deadline" });
  });

  for (const theme of ["dark", "light"] as const) {
    test(`axe finds nothing serious or critical with the add and remove dialogs open (${theme})`, async ({
      page,
    }) => {
      await openApp(page, { theme, layout: "overview" });
      await panel(page).getByRole("button", { name: "Add deadline" }).click();
      await dialog(page).getByLabel("Name", { exact: true }).fill("a|b"); // an inline error is showing too
      const check = async () => {
        const results = await new AxeBuilder({ page }).analyze();
        const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
        expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
      };
      await check();
      await page.keyboard.press("Escape");
      await panel(page).getByRole("button", { name: "More actions for Demo Secret Task Bravo" }).click();
      await page.getByRole("menuitem", { name: "Remove" }).click();
      await check();
    });
  }

  test("screenshots: the card, the add dialog and the remove dialog", async ({ page }) => {
    test.setTimeout(120_000);
    for (const width of [1440, 1100, 720] as const) {
      for (const theme of ["dark", "light"] as const) {
        const tag = `${String(width)}-${theme}`;
        await openApp(page, { theme, layout: "overview", viewport: { width, height: 980 } });
        await expect(rows(page)).toHaveCount(6);
        await panel(page).scrollIntoViewIfNeeded();
        await panel(page).screenshot({ path: path.join(WIB_SHOTS, `card-${tag}.png`) });
        await panel(page).getByRole("button", { name: "Add deadline" }).click();
        await dialog(page).getByLabel("Name", { exact: true }).fill("Prepare the slides");
        await page.screenshot({
          path: path.join(WIB_SHOTS, `add-dialog-${tag}.png`),
          animations: "disabled",
        });
        await page.keyboard.press("Escape");
        await panel(page).getByRole("button", { name: "More actions for Demo Secret Task Bravo" }).click();
        await page.getByRole("menuitem", { name: "Remove" }).click();
        await expect(dialog(page)).toBeVisible();
        await page.screenshot({
          path: path.join(WIB_SHOTS, `remove-dialog-${tag}.png`),
          animations: "disabled",
        });
        await page.keyboard.press("Escape");
      }
    }
  });
});

test.describe("deadlines widget", () => {
  test("shows the demo's tasks in every state, with a bar and a status per row", async ({ page }) => {
    await openApp(page);
    await expect(rows(page)).toHaveCount(6);
    await expect(panel(page).getByText("6 open")).toBeVisible();
    await expect(panel(page).getByText(/^overdue · \d+m grace$/)).toHaveCount(1);
    await expect(panel(page).getByText("check dates")).toHaveCount(1);
    await expect(panel(page).getByText("done")).toHaveCount(0); // the completed task is not listed
    await expect(panel(page).getByText(/^starts in /)).toHaveCount(1);
    await expect(panel(page).getByRole("progressbar", { name: /^Time left, task \d$/ })).toHaveCount(6);
    await expect(panel(page).getByRole("img", { name: "Urgent" }).first()).toBeVisible();
    // Names at privacy off, with the alias beside them.
    await expect(panel(page).getByText("Demo Secret Task Alpha")).toBeVisible();
    await expect(panel(page).getByText("DemoAlias-A")).toBeVisible();
  });

  test("the countdown ticks every second between polls, and 'overdue' and 'done' follow the state", async ({
    page,
  }) => {
    // The server's answer shrinks with real time; the widget must show it moving, second by second.
    await mockTasks(page, (elapsed) => [
      task({ remaining_seconds: 45 - elapsed, id: "a" }),
      task({
        id: "b",
        name: "Late",
        state: "grace",
        status: "red",
        remaining_seconds: -60,
        grace_remaining_seconds: 3000,
      }),
    ]);
    await openApp(page);
    const first = rows(page).first();
    await expect(first).toContainText(/\d+s$/);
    const before = await first.textContent();
    await expect.poll(async () => first.textContent(), { timeout: 15_000 }).not.toBe(before);
    await expect(rows(page).nth(1)).toContainText(/overdue · \d+m grace/);
  });

  test("privacy: no name at semi or full, no alias at full", async ({ page }) => {
    await openApp(page);
    await expect(rows(page)).toHaveCount(6);
    await setPrivacy(page, "semi");
    await expectNoPrivateText(page, "semi");
    for (const alias of privateData().aliases.filter((a) => a !== "DemoAlias-F"))
      // F is completed, so not listed
      await expect(panel(page).getByText(alias)).toBeVisible();
    await setPrivacy(page, "full");
    await expectNoPrivateText(page, "full");
    await expect(panel(page).getByRole("img", { name: "hidden" })).toHaveCount(6);
    await setPrivacy(page, "off");
    await expect(panel(page).getByText("Demo Secret Task Alpha")).toBeVisible();
  });

  test("an empty answer reads 'No deadlines'", async ({ page }) => {
    await mockTasks(page, () => []);
    await openApp(page);
    await expect(panel(page).getByText("No deadlines")).toBeVisible();
    await expect(panel(page).getByText("0 open")).toBeVisible();
  });

  for (const theme of ["dark", "light"] as const) {
    test(`axe finds nothing serious or critical on Overview (${theme})`, async ({ page }) => {
      await openApp(page, { theme, layout: "overview" });
      await expect(rows(page)).toHaveCount(6);
      const results = await new AxeBuilder({ page }).analyze();
      const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
      expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
    });
  }

  test("screenshots", async ({ page }) => {
    for (const [width, theme] of [
      [1440, "dark"],
      [1440, "light"],
      [720, "dark"],
    ] as const) {
      await openApp(page, { theme, layout: "overview", viewport: { width, height: 980 } });
      await expect(rows(page)).toHaveCount(6);
      await panel(page).scrollIntoViewIfNeeded();
      await panel(page).screenshot({ path: path.join(SHOTS, `deadlines-${String(width)}-${theme}.png`) });
    }
  });
});
