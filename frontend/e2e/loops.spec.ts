import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// Stage 5.1 C6 against the demo server's loop fixtures (tools/demo_loops.py, made by the real runner through
// tools/gen_loop_fixtures.py): open the Loops card, open a loop, read its story, open a feed line's fold, take a waiting
// card up to the Windows Hello step (never past it), and walk guided setup to its summary. Nothing is approved or started.
const SHOTS = shotsDir("s5-c6");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const BANNED = /\b(train|dev|holdout)\b/i;
const CAL_GOAL = "Schedules your day to match your calendar";
const PIPE_GOAL = "Writes small dashboard steps that pass their hidden tests";
const ARITH_GOAL = "Answers small arithmetic questions correctly"; // 5.2 D4: a third task
const PAGE_TITLE = new RegExp(`^(${CAL_GOAL}|${PIPE_GOAL}|Loop: .+)$`);

/** Waits for every finite animation (card folds, number tweens) to finish, so a shot never catches one half-way. */
async function settle(page: Page) {
  await page.evaluate(() =>
    Promise.all(
      document
        .getAnimations()
        .filter((a) => a.effect?.getTiming().iterations !== Infinity)
        .map((a) => a.finished.catch(() => undefined)),
    ),
  );
  await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
}
const shot = async (page: Page, name: string) => {
  await settle(page);
  await page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
};
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const list = (page: Page) => loopsCard(page).getByRole("list", { name: "Loops" });

test.afterEach(async ({ request }) => {
  // the fixtures back as they were (a spec that stops at Hello changes nothing, but a failed one might have)
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: ORIGIN })).ok()).toBe(true);
});

async function openLoops(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme });
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  // s5-loops-list: one card per loop task (7 calendar runs, 2 pipeline runs and, 5.2 D4, 1 arithmetic run)
  await expect(list(page).getByRole("heading", { level: 3 })).toHaveCount(3);
}

/** A task card, by its title (the goal). */
const taskCard = (page: Page, goal: string) =>
  list(page)
    .getByRole("listitem")
    .filter({ has: page.getByRole("heading", { level: 3, name: goal }) });

async function openLoop(page: Page, stateText: string): Promise<Locator> {
  // a run on a card's Now line: its state line, spend and buttons share one block
  const run = list(page).getByText(stateText).locator("xpath=ancestor::div[.//button][1]");
  await run.getByRole("button", { name: "Open" }).click();
  // C9 U-15: the page is titled by the loop's goal (by "Loop: <name>" when no goal is served)
  const title = loopsCard(page).getByRole("heading", { level: 3, name: PAGE_TITLE });
  await expect(title).toBeFocused();
  return loopsCard(page);
}

async function plainWords(scope: Locator) {
  const text = await scope.evaluate((el) => {
    const parts: string[] = [el.textContent];
    for (const node of [el, ...el.querySelectorAll("*")])
      for (const name of node.getAttributeNames()) parts.push(node.getAttribute(name) ?? "");
    return parts.join("\n");
  });
  expect(text.match(BANNED)).toBeNull();
}

async function noSeriousAxe(page: Page) {
  const results = await new AxeBuilder({ page }).include("main").analyze();
  const serious = results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
  expect(serious).toEqual([]);
}

/** The page never scrolls sideways (the cards wrap at a narrow width). */
async function noSideScroll(page: Page) {
  const over = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(over).toBeLessThanOrEqual(0);
}

const LIST_SHOTS = shotsDir("s5-loops-list");
const cardShot = async (page: Page, name: string) => {
  await settle(page);
  await loopsCard(page).screenshot({ path: path.join(LIST_SHOTS, `${name}.png`), animations: "disabled" });
};

for (const theme of ["dark", "light"] as const) {
  test(`the task cards (${theme}): now, best so far, totals and the history, at 1440 and narrow`, async ({
    page,
  }) => {
    await openLoops(page, theme);
    const cal = taskCard(page, CAL_GOAL);
    const pipe = taskCard(page, PIPE_GOAL);
    await expect(list(page).getByRole("heading", { level: 3 })).toHaveText([CAL_GOAL, PIPE_GOAL, ARITH_GOAL]);
    await expect(page.getByRole("button", { name: "Loops 3", expanded: true })).toBeVisible(); // the count is tasks
    // what is on now: the calendar task has three runs going in the fixtures, the waiting one says so
    await expect(cal.getByText("Waiting for your OK on version 3", { exact: false })).toContainText(
      "still running",
    );
    await expect(cal.getByRole("button", { name: "Stop…" })).toHaveCount(3);
    await expect(pipe.getByText("Running: trying version 8, 5 of 10")).toBeVisible();
    // best so far, from the options route's approved version (the demo approves calendar version 2 only)
    await expect(cal.locator("[data-task-best]")).toHaveText("Version 2, 0.680 on unseen days");
    await expect(pipe.locator("[data-task-best]")).toHaveText("None yet");
    await expect(cal.locator("[data-latest-start]")).toHaveCount(0); // the newest calendar run has no start score yet
    await expect(cal.locator("[data-task-totals]")).toContainText(/^7 runs · \$\d+\.\d\d spent all time$/);
    await expect(pipe.getByRole("button", { name: /^History/ })).toHaveCount(0); // both pipeline runs are going
    const history = cal.getByRole("button", { name: "History (4)" });
    await expect(history).toHaveAttribute("aria-expanded", "false");
    await plainWords(loopsCard(page));
    await noSeriousAxe(page);
    await cardShot(page, `cards-folded-${theme}-1440`);

    await history.click();
    const lines = cal.getByRole("list", { name: "Ended runs, newest first" }).getByRole("listitem");
    await expect(lines).toHaveCount(4);
    await expect(lines.nth(1)).toContainText(
      "Stopped: all 3 tries done · top score 0.680 on unseen days (approved)",
    );
    await expect(lines.nth(2)).toContainText("Stopped: 3 versions in a row were rejected by the rules");
    await expect(lines.nth(3)).toContainText("Stopped by you");
    await expect(lines.first()).toContainText(/^\w{3}, \w{3} \d{1,2}, \d\d:\d\d · /); // the date came
    await plainWords(loopsCard(page));
    await noSeriousAxe(page);
    await cardShot(page, `cards-history-${theme}-1440`);

    await page.setViewportSize({ width: 390, height: 900 });
    await expect(lines).toHaveCount(4); // remembered open
    await noSideScroll(page);
    await noSeriousAxe(page);
    await cardShot(page, `cards-history-${theme}-narrow`);
    await history.click();
    await expect(lines).toHaveCount(0);
    await noSideScroll(page);
    await cardShot(page, `cards-folded-${theme}-narrow`);
  });
}

test("a task card's New loop preselects its repo; the top-level one keeps the default", async ({ page }) => {
  await openLoops(page);
  await taskCard(page, PIPE_GOAL).getByRole("button", { name: "New loop" }).click();
  const dialog = page.getByRole("dialog", { name: "New loop" });
  await expect(dialog.getByRole("radio", { name: "pipeline" })).toBeChecked();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await loopsCard(page).getByRole("button", { name: "New loop" }).first().click();
  await expect(dialog.getByRole("radio", { name: "calendar" })).toBeChecked();
  await page.keyboard.press("Escape");
});

test("back from a loop opened from the history: the focus is on its line's Open button", async ({ page }) => {
  await openLoops(page);
  const cal = taskCard(page, CAL_GOAL);
  await cal.getByRole("button", { name: "History (4)" }).click();
  const line = cal.getByRole("listitem").filter({ hasText: "Stopped: 3 crashes in a row" });
  await line.getByRole("button", { name: "Open" }).click();
  await expect(loopsCard(page).getByRole("heading", { level: 3, name: CAL_GOAL })).toBeFocused();
  await loopsCard(page).getByRole("button", { name: "← All loops" }).click();
  await expect(line.getByRole("button", { name: "Open" })).toBeFocused();
});

test("a loop: read the story, the chart and open a feed line's fold", async ({ page }) => {
  await openLoops(page);
  const card = await openLoop(page, "Running: trying version 8");
  const story = card.getByLabel("The loop's story");
  await expect(story).toContainText("Improving");
  await expect(story).toContainText("Starting version"); // C9 U-4: what the line is about, never "best so far"
  await expect(story).not.toContainText("Best so far");
  await expect(story).toContainText("Doing now");
  await expect(story).toContainText("Needs you");
  // the chart: the noise band, the baseline and points that say better / worse / within noise
  await expect(card.locator("[data-mark=noise-band]")).toHaveCount(1);
  await expect(card.locator("[data-mark=baseline]")).toHaveCount(1);
  const judged = card.locator('[data-mark=unseen-point][aria-label*="noise"]');
  await expect(judged.first()).toBeVisible();
  await judged.first().focus();
  await expect(card.getByRole("tooltip")).toContainText(
    /(better|worse) than .* beyond the noise|within the noise/,
  );
  // the feed, newest first; each line folds out its details (5.2 LX2: the newest is a try, whose fold holds its lines,
  // each with its own details fold: the first summary is the try's)
  const feed = card.getByRole("list", { name: "Activity, newest first" });
  const first = feed.getByRole("listitem").first();
  await first.locator("summary").first().click();
  await expect(first.locator("details").first()).toHaveAttribute("open", "");
  const line = first.locator("li").first(); // and the newest line's own details fold inside it
  await line.locator("summary").click();
  await expect(line.locator("details")).toHaveAttribute("open", "");
  await plainWords(card);
  await shot(page, "loop-page");
  const results = await new AxeBuilder({ page }).include("main").analyze();
  const serious = results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
  expect(serious).toEqual([]);
  await card.getByRole("button", { name: "← All loops" }).click();
  await expect(list(page)).toBeVisible();
});

test("a waiting card: Approve goes to the Windows Hello summary and stops there", async ({ page }) => {
  await openLoops(page);
  const card = await openLoop(page, "Waiting for your OK on version 3");
  await expect(card.getByLabel("The loop's story")).toContainText(CAL_GOAL);
  const promo = card.getByRole("region", { name: /^Version 3 beat version 1/ });
  await expect(promo).toContainText(/better|worse|within the noise|by more than the noise/);
  await promo.getByRole("button", { name: "Approve" }).click();
  const dialog = page.getByRole("dialog", { name: "Approve version 3?" });
  await expect(dialog).toBeVisible();
  await expect(dialog.locator("[data-summary-lead]")).toContainText(
    "Change: make version 3 the active version",
  );
  await expect(dialog.getByRole("button", { name: "Approve with Windows Hello" })).toBeVisible();
  await shot(page, "card-hello-step");
  await page.keyboard.press("Escape"); // never past the Hello step
  await expect(dialog).toBeHidden();
  await expect(promo).toBeVisible(); // nothing changed: the card still waits
});

test("guided setup: four typed steps to the Hello summary", async ({ page }) => {
  await openLoops(page);
  await loopsCard(page).getByRole("button", { name: "New loop" }).first().click(); // the top-level one
  const dialog = page.getByRole("dialog", { name: "New loop" });
  await expect(dialog.getByRole("heading", { name: "Step 1 of 4: Loop repo" })).toBeVisible();
  // s5-loops-list: the demo sends loop.json's names, as the collector does
  await expect(dialog.getByRole("radio", { name: "calendar" })).toBeChecked();
  await expect(dialog.getByRole("radio", { name: "notes" })).toBeDisabled();
  await dialog.getByRole("button", { name: "Next" }).click();
  await expect(dialog.getByRole("combobox", { name: "Pin the grader at" })).toBeVisible();
  await expect(dialog).toContainText(
    "Grader changed since the last approved pin: 1 file (immutable/eval.py).",
  );
  await dialog.getByRole("button", { name: "Next" }).click();
  await expect(dialog.getByRole("spinbutton", { name: "Tries" })).toHaveValue("10");
  await expect(dialog.getByRole("textbox")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Prepare the summary" }).click();
  await expect(dialog.getByRole("heading", { name: "Step 4 of 4: Approve" })).toBeVisible();
  await expect(dialog.locator("[data-summary-lead]")).toContainText("First step: score the starting version");
  await expect(dialog.getByRole("button", { name: "Approve with Windows Hello" })).toBeVisible();
  await plainWords(dialog);
  await shot(page, "setup-summary");
  await page.keyboard.press("Escape"); // never past the Hello step
  await expect(dialog).toBeHidden();
});

test("light theme: the loop page reads the same", async ({ page }) => {
  await openLoops(page, "light");
  await openLoop(page, "Waiting for your OK on version 3");
  await shot(page, "loop-page-light");
  const results = await new AxeBuilder({ page }).include("main").analyze();
  const serious = results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
  expect(serious).toEqual([]);
});
