import { expect, type Page } from "@playwright/test";

/** s4-ui: the Settings tabs, as the tab list names them. */
export type SettingsTabName = "General" | "Data sources" | "Agents" | "Notifications" | "Launch & approvals";

/** Below this width the tab list is a dropdown ("Section") above the panel. */
const NARROW_BELOW = 768;

/**
 * s4-ui: opens Settings from the sidebar (unless it is open already) and chooses `tab`: a click on the tab on a wide
 * window, the "Section" dropdown on a narrow one. Waits until that tab is the chosen one.
 */
export async function openSettingsTab(page: Page, tab: SettingsTabName): Promise<void> {
  const heading = page.getByRole("heading", { level: 1, name: "Settings" });
  if (!(await heading.isVisible())) {
    const entry = page.locator("aside").getByRole("button", { name: "Settings", exact: true });
    if (await entry.isVisible()) await entry.click();
    else {
      // a narrow window: the sidebar is behind the Menu button
      await page.getByRole("button", { name: "Menu" }).click();
      await page.getByRole("menuitem", { name: "Settings" }).click();
    }
  }
  await expect(heading).toBeVisible();
  const width = page.viewportSize()?.width ?? 1440;
  if (width < NARROW_BELOW) {
    const pick = page.getByRole("combobox", { name: "Section" });
    await pick.selectOption({ label: tab });
    await expect(pick.locator("option:checked")).toHaveText(tab);
    return;
  }
  const button = page.getByRole("tab", { name: tab, exact: true });
  await button.click();
  await expect(button).toHaveAttribute("aria-selected", "true");
}
