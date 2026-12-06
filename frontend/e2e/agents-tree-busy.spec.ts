import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { openAgentsGrid, openApp } from "./helpers/app";
import { setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// s4-tree-busy against the demo server: the grid starts every family closed, and the demo's first Claude session has a
// subagent that has started (busy) under it. Its closed family says "1 working inside" beside the parent's own pill.
const SHOTS = shotsDir("s4-tree-busy");
const board = (page: Page) => page.getByRole("tree", { name: "Live agents" });
/** The top-level item whose closed family holds a working run. */
const busyFamily = (page: Page) =>
  board(page)
    .locator('[role="treeitem"][aria-level="1"][aria-expanded="false"]:has([data-tree-busy])')
    .first();

for (const theme of ["light", "dark"] as const) {
  test(`a closed family says what still works inside it (${theme})`, async ({ page }) => {
    await openApp(page, { theme });
    await openAgentsGrid(page);
    const family = busyFamily(page);
    await expect(family).toBeVisible();
    await expect(family).toContainText("1 working inside");
    // the real browser's name: the parent's own status, a pause, then the inside count, read as words (Chromium puts a
    // space before the comma: the pill is an inline-flex box)
    await expect(family).toHaveAccessibleName(/Working\s*,\s*1 working inside/);
    await family.scrollIntoViewIfNeeded();
    await family.screenshot({ path: path.join(SHOTS, `closed-family-${theme}.png`), animations: "disabled" });
    if (theme === "dark") {
      // counts only: the label stays at full privacy
      await setPrivacy(page, "full");
      await expect(busyFamily(page)).toContainText("1 working inside");
      // open it: the label goes, the child's own row shows
      const toggle = busyFamily(page).locator("button[data-tree-toggle]").first();
      const id = await busyFamily(page).getAttribute("data-tree-id");
      await toggle.click();
      const opened = board(page).locator(`[role="treeitem"][data-tree-id="${String(id)}"]`);
      await expect(opened).toHaveAttribute("aria-expanded", "true");
      await expect(opened.locator("[data-tree-busy]")).toHaveCount(0);
    }
  });
}

test("at phone width the label stays on the status line and the page never scrolls sideways", async ({
  page,
}) => {
  await openApp(page, { theme: "dark" });
  await openAgentsGrid(page); // (at phone width the sidebar is a menu: open the grid first, then narrow it)
  await page.setViewportSize({ width: 375, height: 812 });
  const family = busyFamily(page);
  await family.scrollIntoViewIfNeeded();
  await expect(family.locator("[data-tree-busy]")).toBeVisible();
  await expect(family).toContainText("1 working inside");
  // (polled: the grid re-lays its cards out for the new width over a few frames)
  await expect
    .poll(() =>
      page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth),
    )
    .toBe(false);
  // the label fits inside its row
  const fits = await family.evaluate((el) => {
    const row = (el.firstElementChild as HTMLElement).getBoundingClientRect();
    const label = (el.querySelector("[data-tree-busy]") as HTMLElement).getBoundingClientRect();
    return label.right <= row.right + 0.5 && label.left >= row.left - 0.5;
  });
  expect(fits).toBe(true);
  await family.screenshot({ path: path.join(SHOTS, "closed-family-phone.png"), animations: "disabled" });
});
