import { expect, test, type Page } from "@playwright/test";
import { connectionPill, openApp } from "./helpers/app";
import { openSettingsTab, type SettingsTabName } from "./helpers/settings";

// F5: nothing spills out of the page or out of its card, in every layout and Settings, at 1440, 1100 and 720 px, in both
// themes. (A card whose content is wider than the card shows as scrollWidth > clientWidth.)
const LAYOUTS = ["overview", "focus", "markets"] as const;
const WIDTHS = [2560, 1920, 1440, 1100, 720] as const;
/** s4-ui: Settings is in tabs now; every tab is checked (before, every card was on the one page). */
const SETTINGS_TABS: SettingsTabName[] = [
  "General",
  "Data sources",
  "Agents",
  "Notifications",
  "Launch & approvals",
];

async function overflowing(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const found: string[] = [];
    const root = document.documentElement;
    if (root.scrollWidth > root.clientWidth)
      found.push(`page: ${String(root.scrollWidth)} > ${String(root.clientWidth)}`);
    for (const el of document.querySelectorAll<HTMLElement>("main section, main article, [role=region]")) {
      if (el.scrollHeight > el.clientHeight + 1)
        found.push(
          `${el.getAttribute("aria-label") ?? el.querySelector("h2")?.textContent ?? "card"} (height): ${String(el.scrollHeight)} > ${String(el.clientHeight)}`,
        );
      if (el.scrollWidth > el.clientWidth + 1)
        found.push(
          `${el.getAttribute("aria-label") ?? el.querySelector("h2")?.textContent ?? "card"}: ${String(el.scrollWidth)} > ${String(el.clientWidth)}`,
        );
    }
    return found;
  });
}

for (const theme of ["dark", "light"] as const) {
  for (const width of WIDTHS) {
    for (const layout of LAYOUTS) {
      test(`${layout} at ${String(width)} (${theme}) has no overflow`, async ({ page }) => {
        await openApp(page, { theme, layout, viewport: { width, height: 900 } });
        await expect(connectionPill(page)).toHaveText("All sources live");
        expect(await overflowing(page)).toEqual([]);
      });
    }
    test(`settings at ${String(width)} (${theme}) has no overflow`, async ({ page }) => {
      await openApp(page, { theme, viewport: { width, height: 900 } });
      if (width <= 720) {
        await page.getByRole("button", { name: "Menu" }).click();
        await page.getByRole("menuitem", { name: "Settings" }).click();
      } else await page.getByRole("button", { name: "Settings", exact: true }).click();
      await expect(page.getByRole("heading", { level: 1, name: "Settings" })).toBeVisible();
      for (const tab of SETTINGS_TABS) {
        await openSettingsTab(page, tab);
        expect(await overflowing(page), tab).toEqual([]);
      }
    });
  }
}

test("at 2560 x 1440 the grid fills the space (wider than the old 1360 px cap) with no horizontal overflow", async ({
  page,
}) => {
  await openApp(page, { viewport: { width: 2560, height: 1440 } });
  await expect(connectionPill(page)).toHaveText("All sources live");
  const grid = await page.evaluate(() => {
    const first = document.querySelector("[data-widget]");
    const box = first?.parentElement?.getBoundingClientRect();
    return {
      width: box?.width ?? 0,
      overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    };
  });
  expect(grid.width).toBeGreaterThan(1360);
  expect(grid.width).toBeLessThanOrEqual(2400);
  expect(grid.overflow).toBeLessThanOrEqual(0);
});
