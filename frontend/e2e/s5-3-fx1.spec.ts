import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.3 FX1 against the demo server, at 1280 and 360 px in both themes:
// item 4: the Loops page says the loop state file can't be read (POST /api/demo/loops/state-unreadable: the demo lists
//   what the collector lists then, the backend's one sentence), above the list;
// item 5: "Hide this run" on a Running now row: the row leaves, "Hidden from the board. Undo" stands under the board with
//   the focus on Undo, "Hidden (1)" lists the run, and Undo brings the row back.
const SHOTS = shotsDir("s5-3-fx1");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT };
const NOTE_START = "The dashboard's loop state file (launches.json) could not be read, so no loop can start";
const SIZES = [
  { name: "1280", viewport: { width: 1280, height: 900 } },
  { name: "360", viewport: { width: 360, height: 800 } },
] as const;
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const running = (page: Page) => page.getByRole("region", { name: "Running now" });
const board = (page: Page) => page.getByRole("tree", { name: "Live agents" });

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: HEADERS })).ok()).toBe(true);
  expect((await request.post(`${DEMO}/api/demo/agents/reset-b4`, { headers: HEADERS })).ok()).toBe(true);
});

async function openAgents(page: Page, theme: "light" | "dark", viewport: { width: number; height: number }) {
  await openApp(page, { theme, viewport });
  await goToAgents(page, viewport.width);
}

async function goToAgents(page: Page, width: number) {
  if (width <= 720) {
    // the sidebar folds into a menu on a phone (as e2e/s5-2-u3-timeline.spec.ts)
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("menuitem", { name: /^Agents/ }).click();
  } else
    await nav(page)
      .getByRole("button", { name: /^Agents/ })
      .click();
}

for (const theme of ["light", "dark"] as const) {
  for (const size of SIZES) {
    test(`the Loops page says the loop state can't be read (${theme}, ${size.name})`, async ({ page }) => {
      await openAgents(page, theme, size.viewport);
      await expect(loopsCard(page).getByRole("list", { name: "Loops" })).toBeVisible();
      await expect(loopsCard(page).getByText(NOTE_START)).toHaveCount(0); // a readable state: no line
      const on = await page.request.post(`${DEMO}/api/demo/loops/state-unreadable`, { headers: HEADERS });
      expect(on.ok()).toBe(true);
      await page.reload();
      // the page is remembered across a reload; go to it again only if the reload left it
      await expect(loopsCard(page))
        .toBeVisible({ timeout: 5_000 })
        .catch(() => goToAgents(page, size.viewport.width));
      const line = loopsCard(page).getByRole("status").filter({ hasText: NOTE_START });
      await expect(line).toBeVisible();
      await expect(line).toContainText("the unseen-look counts are kept in the loop history.");
      await expect(line).not.toContainText("Nothing was started"); // the refusal's own last words stay with it
      // no loop can start: every New loop is off, the top one and each task card's (also a card whose repo matched
      // none of the options: the review found one left on)
      const starts = loopsCard(page).getByRole("button", { name: "New loop" });
      await expect(starts.nth(1)).toBeVisible();
      const count = await starts.count();
      for (let i = 0; i < count; i += 1) await expect(starts.nth(i)).toBeDisabled();
      const box = await line.boundingBox();
      expect(box !== null && box.x >= 0 && box.x + box.width <= size.viewport.width).toBe(true); // never clipped
      // the head of the card (intro, New loop, the line, the first task): an element shot waits for it to be painted
      const head = line.locator("xpath=..");
      await head.screenshot({
        path: path.join(SHOTS, `loops-state-line-${theme}-${size.name}.png`),
        animations: "disabled",
      });
      const axe = await new AxeBuilder({ page }).include('[data-page-card="loops"]').analyze();
      expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);
    });

    test(`a Running now row is hidden from its own button and Undo brings it back (${theme}, ${size.name})`, async ({
      page,
    }) => {
      await openAgents(page, theme, size.viewport);
      await expect(board(page)).toBeVisible();
      const row = board(page).locator('[role="treeitem"][aria-level="1"]').first();
      const runId = (await row.getAttribute("data-run-item")) ?? "";
      expect(runId).not.toBe("");
      const hide = row.getByRole("button", { name: "Hide this run" }).first();
      await expect(hide).toBeVisible();
      // the board card from its heading (an element shot: never a half-scrolled viewport)
      await running(page).screenshot({
        path: path.join(SHOTS, `row-hide-button-${theme}-${size.name}.png`),
        animations: "disabled",
      });
      await hide.click();
      const item = board(page).locator(`[role="treeitem"][data-run-item="${runId}"]`);
      await expect(item).toHaveCount(0);
      const note = running(page).getByRole("status").filter({ hasText: "Hidden from the board." });
      await expect(note).toBeVisible();
      const undo = note.getByRole("button", { name: "Undo" });
      await expect(undo).toBeFocused();
      await running(page).getByRole("button", { name: "Hidden (1)" }).click();
      await expect(
        running(page).getByRole("list", { name: "Hidden runs" }).getByRole("listitem"),
      ).toHaveCount(1);
      await running(page).screenshot({
        path: path.join(SHOTS, `row-hidden-undo-${theme}-${size.name}.png`),
        animations: "disabled",
      });
      await undo.click();
      await expect(item).toHaveCount(1);
      await expect(item).toBeFocused(); // the row that came back takes the focus
      await expect(running(page).getByRole("status").filter({ hasText: "Back on the board." })).toBeVisible();
      await expect(running(page).getByRole("button", { name: /Hidden \(/ })).toHaveCount(0);
    });
  }
}
