import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.2 D6 against the demo server (tools/demo_loops.py): the hygiene calendar run, a loop-page-only fixture the demo adds
// to the list for this test (POST /api/demo/loops/detail-only). Its current data version was looked at 12 times for 12
// unseen days: the fresh-set line (summary level), the worn advice with its moves, the re-export's segment on the chart
// and the looks per data version in a fold, with the looks the moved days carried (detail level).
const SHOTS = shotsDir("s5-2-d6");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const CAL_GOAL = "Schedules your day to match your calendar";
const BANNED = /\b(train|dev|holdout)\b/i;
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const list = (page: Page) => loopsCard(page).getByRole("list", { name: "Loops" });
const looksPart = (page: Page) => loopsCard(page).locator('[data-trust-part="looks"]');
const looksLine = (page: Page) => looksPart(page).locator("[data-trust-line]");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage: true });

test.beforeEach(async ({ request }) => {
  const added = await request.post(`${DEMO}/api/demo/loops/detail-only`, { headers: ORIGIN });
  expect(added.ok()).toBe(true);
});

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: ORIGIN })).ok()).toBe(true);
});

// opens one run and says whether it is the hygiene run, once its detail has loaded (the title is the goal, not "Loop")
async function isHygieneRun(page: Page, open: ReturnType<Page["locator"]>) {
  await open.click();
  await expect(loopsCard(page).locator("[data-loop-page] > h3")).toHaveText(CAL_GOAL);
  // 5.2 UV: the look warning is the looks fold's summary line
  if ((await looksLine(page).filter({ hasText: "they are worn" }).count()) > 0) return true;
  await loopsCard(page).getByRole("button", { name: "← All loops" }).click();
  return false;
}

async function openHygieneLoop(page: Page, theme: "dark" | "light") {
  await openApp(page, { theme });
  await page
    .getByRole("navigation", { name: "Main" })
    .getByRole("button", { name: /^Agents/ })
    .click();
  const cal = list(page)
    .getByRole("listitem")
    .filter({ has: page.getByRole("heading", { level: 3, name: CAL_GOAL }) });
  // the hygiene run is one of the calendar runs (current or in the history fold, which is opened again after each "back")
  for (let i = 0; ; i += 1) {
    const history = cal.getByRole("button", { name: /^History/ });
    if ((await history.count()) > 0 && (await history.getAttribute("aria-expanded")) !== "true")
      await history.click();
    const opens = cal.getByRole("button", { name: "Open", exact: true });
    if (i >= (await opens.count())) break;
    if (await isHygieneRun(page, opens.nth(i))) return;
  }
  throw new Error("the hygiene run was not in the calendar card");
}

for (const theme of ["dark", "light"] as const) {
  test(`unseen-set hygiene on the loop page (${theme}): fresh-set line, worn advice, segment, carried looks`, async ({
    page,
  }) => {
    await openHygieneLoop(page, theme);
    const card = loopsCard(page);
    // summary level: one line, and the worn advice with its fixed moves in a fold
    await expect(looksLine(page)).toHaveText(
      "12 looks at 12 unseen days: they are worn. Ask for a fresh set",
    );
    const advice = card.getByRole("region", { name: "Advice" });
    const worn = advice.locator('[data-advice="unseen_worn"]');
    await expect(worn.locator("[data-advice-text]")).toHaveText("Unseen items worn: ask for a fresh set");
    await worn.getByText("Suggested next moves").click();
    await expect(worn.locator("[data-advice-moves]")).toHaveText(
      "Suggested next: more data, relabel data or stop.",
    );
    // detail level: the segment on the chart, with its reason
    const mark = card.locator('[data-mark="segment"]');
    await expect(mark).toHaveCount(1);
    await expect(mark.locator("title")).toHaveText("Data version 2 starts at version 2: the split moved");
    // and the looks per data version in a fold, with the carried looks
    // the looks part asks for a fresh set, so it is open already (5.2 UV)
    await expect(looksPart(page).locator(":scope > details")).toHaveAttribute("open", "");
    const fold = card.locator('[data-fold="hygiene-segments"]');
    await fold.getByText("Looks per data version").click();
    await expect(fold.locator("li[data-segment]")).toHaveText([
      "Data version 1: 3 looks at the unseen days.",
      "Data version 2 from version 2 (the split moved): 12 looks at the unseen days. Moved: 2 days moved from the unseen days to the check days; looks carried with them: 3 looks. New: 2 days; to a waiting shadow: 0 days.",
    ]);
    await expect(card).not.toContainText(BANNED);
    await shot(page, `hygiene-${theme}`);
    const axe = await new AxeBuilder({ page }).include('[data-loop-page=""]').analyze();
    expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);
  });
}
