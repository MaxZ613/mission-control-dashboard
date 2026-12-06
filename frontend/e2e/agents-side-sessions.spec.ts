import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { openAgentsGrid, openApp } from "./helpers/app";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 5.1 CS against the demo server: a closed family says how many runs inside it have finished, beside the
// "working inside" tag (side sessions with a live parent are no longer listed under Your turn), and Settings → Agents
// data has the "Show side sessions in Your turn" switch, off by default. The demo's switch is held in memory by its
// stand-in collector and shared by the specs, so the switch test puts it back off at its end.
const SHOTS = shotsDir("s5-cs");
const board = (page: Page) => page.getByRole("tree", { name: "Live agents" });
/** The first top-level item whose closed family holds a finished run. */
const finishedFamily = (page: Page) =>
  board(page)
    .locator('[role="treeitem"][aria-level="1"][aria-expanded="false"]:has([data-tree-finished])')
    .first();
const card = (page: Page) =>
  page.locator("section", { has: page.getByRole("heading", { name: "Agents data" }) });

for (const theme of ["light", "dark"] as const) {
  test(`a closed family says how many runs inside it finished (${theme})`, async ({ page }) => {
    await openApp(page, { theme });
    await openAgentsGrid(page);
    const family = finishedFamily(page);
    await expect(family).toBeVisible();
    await expect(family.locator("[data-tree-finished]")).toHaveText(/^,?\s*\d+ finished inside$/);
    // words in the row's accessible name, after the parent's own status (and the working tag, when there is one)
    await expect(family).toHaveAccessibleName(/,\s*\d+ finished inside/);
    await family.scrollIntoViewIfNeeded();
    await family.screenshot({ path: path.join(SHOTS, `closed-family-${theme}.png`), animations: "disabled" });
    // open it: the tag goes, the children show themselves
    const id = await family.getAttribute("data-tree-id");
    await family.locator("button[data-tree-toggle]").first().click();
    const opened = board(page).locator(`[role="treeitem"][data-tree-id="${String(id)}"]`);
    await expect(opened).toHaveAttribute("aria-expanded", "true");
    await expect(opened.locator(":scope > div [data-tree-finished]")).toHaveCount(0);
  });
}

test("the Your turn switch is off by default and saves both ways", async ({ page }) => {
  for (const theme of ["light", "dark"] as const) {
    await openApp(page, { theme });
    await openSettingsTab(page, "Agents");
    const toggle = card(page).getByRole("switch", { name: "Show side sessions in Your turn" });
    await expect(toggle).toBeEnabled();
    await expect(toggle).not.toBeChecked();
    await expect(toggle).toHaveAccessibleDescription(
      "Sessions another Claude session started report back to it, so they stay out of Your turn unless that session had already closed. Approvals and failures still show.",
    );
    const row = toggle.locator("xpath=ancestor::*[.//label][1]");
    await row.scrollIntoViewIfNeeded();
    await row.screenshot({ path: path.join(SHOTS, `switch-off-${theme}.png`), animations: "disabled" });
    await toggle.click();
    await expect(card(page).getByRole("status")).toHaveText("Side sessions are listed in Your turn.");
    await expect(toggle).toBeChecked();
    await row.screenshot({ path: path.join(SHOTS, `switch-on-${theme}.png`), animations: "disabled" });
    await toggle.click(); // back off: the demo's switch is shared by the specs
    await expect(card(page).getByRole("status")).toHaveText("Side sessions are left out of Your turn.");
    await expect(toggle).not.toBeChecked();
  }
});
