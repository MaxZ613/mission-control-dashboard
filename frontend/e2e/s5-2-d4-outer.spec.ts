import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { goToAgents, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.2 D4 against the demo server (tools/demo_loops.py): the arithmetic loop's page. Its two free checks ran before any
// paid step and sit next to the starting version's score; one advice sentence ("little room") with its suggested moves
// in a fold; "what I did next" recorded once from the fixed list; the rough noise band from the setup's re-runs.
const SHOTS = shotsDir("s5-2-d4");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const GOAL = "Answers small arithmetic questions correctly";
const BANNED = /\b(train|dev|holdout)\b/i;
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const list = (page: Page) => loopsCard(page).getByRole("list", { name: "Loops" });
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage: true });

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: ORIGIN })).ok()).toBe(true);
});

async function openOuterLoop(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme });
  await goToAgents(page); // (the Menu at phone width: VP keeps the size the test set)
  const card = list(page)
    .getByRole("listitem")
    .filter({ has: page.getByRole("heading", { level: 3, name: GOAL }) });
  await card.getByRole("button", { name: "Open" }).first().click();
  await expect(loopsCard(page).getByRole("heading", { level: 3, name: GOAL })).toBeFocused();
}

for (const theme of ["dark", "light"] as const) {
  test(`the outer loop on the loop page (${theme}): free checks, advice, next action, rough band`, async ({
    page,
  }) => {
    await openOuterLoop(page, theme);
    const card = loopsCard(page);
    // the free checks' lines, next to the starting version (detail level, beside the chart)
    const checks = card.getByRole("region", { name: "Free checks" });
    await expect(checks.getByRole("listitem")).toHaveText([
      "Starting version 1: 0.600 on the check questions.",
      "Free check 1 of 2 (add_only): 0.600 on the check questions (no AI, no cost).",
      "Free check 2 of 2 (first_number): 0.200 on the check questions (no AI, no cost).",
    ]);
    // the feed says they ran before the first paid step (5.2 LX3: inside the run's setup, which opens to its lines)
    const feed = card.getByRole("list", { name: "Activity, newest first" });
    await feed.locator(":scope > li[data-setup] > details > summary").click();
    await expect(
      feed.getByText("Free check 1 of 2 scored 0.600 on check questions (no AI, no cost)"),
    ).toBeVisible();
    // one advice sentence (summary level) and its moves in a fold (detail level)
    const advice = card.getByRole("region", { name: "Advice" });
    await expect(advice.locator("[data-advice-text]")).toHaveText([
      "Little room: the starting version is within the noise of the best free check",
    ]);
    const moves = advice.locator("[data-advice-moves]");
    await expect(moves).toBeHidden();
    await advice.getByText("Suggested next moves").click();
    await expect(moves).toHaveText("Suggested next: a harder task, a new input or stop.");
    // the rough band from the setup's re-runs (no unseen judgement yet), labelled
    await expect(card.locator('[data-mark="noise-band"]')).toHaveAttribute("data-band", "rough");
    await expect(card.locator('[data-key="rough-band"]')).toHaveText("Noise band (rough, from 3 re-runs)");
    await expect(card.locator('[data-story="gain"]')).toContainText(
      "(rough, from 3 re-runs: the full bar comes",
    );
    await expect(card).not.toContainText(BANNED);
    await shot(page, `outer-${theme}`);
    const axe = await new AxeBuilder({ page }).include('[data-loop-page=""]').analyze();
    expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);
  });
}

test("what I did next: one word from the fixed list, recorded once", async ({ page, request }) => {
  await openOuterLoop(page);
  const advice = loopsCard(page).getByRole("region", { name: "Advice" });
  await advice.getByText("Suggested next moves").click();
  const pick = advice.getByLabel("What did you do next?");
  await expect(pick.locator("option")).toHaveText([
    "Choose…",
    "I changed the input",
    "I changed the data",
    "I changed the task",
    "I ran it again",
    "I stopped",
    "Nothing",
  ]);
  await pick.selectOption("changed_task");
  await advice.getByRole("button", { name: "Record" }).click();
  await expect(advice.getByRole("status")).toHaveText("Recorded: I changed the task.");
  await expect(advice.getByLabel("What did you do next?")).toHaveCount(0);
  await shot(page, "outer-recorded");
  // read back after a reload: still recorded, no picker
  await page.reload();
  await openOuterLoop(page);
  const again = loopsCard(page).getByRole("region", { name: "Advice" });
  await again.getByText("Suggested next moves").click();
  await expect(again.locator("[data-next-action]")).toHaveText("Recorded: I changed the task.");
  // the route refuses free text (the demo, like the collector)
  const unsigned = await request.post(`${DEMO}/api/agents/loops/next-action`, {
    headers: ORIGIN,
    data: { run_id: "x", advice_id: "y", action: "free words" },
  });
  expect(unsigned.status()).toBe(401);
});

test("narrow: the outer loop's lines wrap without a side scroll", async ({ page }) => {
  await page.setViewportSize({ width: 420, height: 900 });
  await openOuterLoop(page);
  await expect(loopsCard(page).getByRole("region", { name: "Free checks" })).toBeVisible();
  const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
  expect(wide).toBe(false);
  await shot(page, "outer-narrow");
});
