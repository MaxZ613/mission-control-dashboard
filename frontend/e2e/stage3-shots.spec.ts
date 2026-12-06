import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { openAgentsGrid, openApp } from "./helpers/app";
import { setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// A8: the screenshots of the stage review (docs/briefs/stage-3-review.md), from the demo data. Each test only takes
// pictures and changes nothing on the demo server; the behaviour is covered by the agents-*.spec.ts specs. There is no OS
// toast in a browser, so "notifications" is the Settings section and the in-app badge (the toast text is in the A4 specs).
const SHOTS = shotsDir("stage-3");
const shot = (page: Page, name: string, fullPage = false) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const agentsData = (page: Page) =>
  page.locator("section", { has: page.getByRole("heading", { name: "Agents data" }) });
const attentionList = (page: Page) => page.getByRole("list", { name: "Needs attention, oldest first" });

async function openBoard(page: Page, theme: "dark" | "light") {
  await openApp(page, { theme });
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("3");
  await openAgentsGrid(page);
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expect(page.getByRole("tree", { name: "Live agents" })).toBeVisible();
  await expect(attentionList(page).getByRole("listitem")).toHaveCount(3);
  await page.waitForTimeout(600); // the number animations settle
}

for (const theme of ["dark", "light"] as const) {
  test.describe(`stage 3 pictures (${theme})`, () => {
    test("the board and attention, at privacy off and full", async ({ page }) => {
      await openBoard(page, theme);
      await shot(page, `board-off-${theme}`, true);
      await page.locator(".react-grid-item", { has: attentionList(page) }).screenshot({
        path: path.join(SHOTS, `attention-${theme}.png`),
        animations: "disabled",
      });
      await setPrivacy(page, "full");
      await expect(
        page.getByRole("tree", { name: "Live agents" }).getByRole("img", { name: "hidden" }).first(),
      ).toBeVisible();
      await shot(page, `board-full-${theme}`, true);
      await setPrivacy(page, "off");
    });

    test("Settings: the projects list, autostart and notifications", async ({ page }) => {
      await openApp(page, { theme, viewport: { width: 1440, height: 1500 } });
      await openSettingsTab(page, "Agents");
      const card = agentsData(page);
      await expect(card.getByRole("list", { name: "Projects", exact: true })).toBeVisible();
      await expect(card.getByRole("switch", { name: "Start the collector at logon" })).toBeVisible();
      await card.scrollIntoViewIfNeeded();
      await card.screenshot({
        path: path.join(SHOTS, `settings-agents-${theme}.png`),
        animations: "disabled",
      });
      await openSettingsTab(page, "Notifications");
      const notifications = page.getByRole("region", { name: "Notifications" });
      await notifications.scrollIntoViewIfNeeded();
      await expect(notifications.getByRole("switch", { name: "Agent notifications" })).toBeChecked();
      await notifications.screenshot({
        path: path.join(SHOTS, `notifications-${theme}.png`),
        animations: "disabled",
      });
    });
  });
}
