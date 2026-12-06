import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { APP_ORIGIN, connectionPill, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// wi-j4: the Add widget picker's category tabs (All, Agents, Projects, Markets and news, System), on the demo server.
const SHOTS = shotsDir("wi-j4");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");

test.afterEach(async ({ request }) => {
  const response = await request.put(`${DEMO_URL}/api/layouts`, {
    headers: { Origin: APP_ORIGIN, ...ONE_SHOT },
    data: { version: 2, active: null, layouts: [] },
  });
  expect(response.ok()).toBe(true);
});

const picker = (page: Page) => page.getByRole("dialog", { name: "Add a widget" });
const cards = (page: Page) => picker(page).locator("button[data-card]");
const tab = (page: Page, name: string) => picker(page).getByRole("tab", { name: new RegExp(`^${name} \\d`) });
const search = (page: Page) => picker(page).getByRole("searchbox", { name: "Search widgets" });

async function openPicker(page: Page, theme: "dark" | "light" = "dark"): Promise<void> {
  await openApp(page, { theme });
  await live(page);
  await page.getByRole("button", { name: "Edit layout" }).click();
  await expect(page.getByRole("button", { name: "Done" })).toBeVisible();
  await page.getByRole("button", { name: "Add widget" }).click();
  await expect(picker(page)).toBeVisible();
}

test.describe("the Add widget picker's tabs (wi-j4)", () => {
  test("opens on All with every widget; tabs switch by click and by keyboard and filter the list", async ({
    page,
  }) => {
    await openPicker(page);
    const tabs = picker(page).getByRole("tab");
    await expect(tabs).toHaveCount(5);
    expect(await tabs.evaluateAll((all) => all.map((t) => t.textContent))).toEqual([
      "All 16 widgets",
      "Agents 6 widgets",
      "Projects 5 widgets",
      "Markets and news 3 widgets",
      "System 2 widgets",
    ]);
    await expect(tab(page, "All")).toHaveAttribute("aria-selected", "true");
    await expect(search(page)).toBeFocused(); // focus on open: the search box, as before the tabs
    await expect(cards(page)).toHaveCount(16);

    await tab(page, "Projects").click();
    await expect(picker(page).getByRole("tabpanel", { name: /^Projects/ })).toBeVisible();
    await expect(cards(page)).toHaveCount(5);
    await expect(cards(page).first()).toContainText("Deadlines");

    // the keyboard: Right to Markets and news, End to System, Home back to All
    await tab(page, "Projects").focus();
    await page.keyboard.press("ArrowRight");
    await expect(tab(page, "Markets and news")).toBeFocused();
    await expect(tab(page, "Markets and news")).toHaveAttribute("aria-selected", "true");
    await expect(cards(page)).toHaveCount(3);
    await page.keyboard.press("End");
    await expect(tab(page, "System")).toBeFocused();
    await expect(cards(page)).toHaveCount(2);
    await page.keyboard.press("Home");
    await expect(tab(page, "All")).toBeFocused();
    await expect(cards(page)).toHaveCount(16);
    await page.keyboard.press("ArrowLeft"); // wraps to the last tab
    await expect(tab(page, "System")).toBeFocused();
    // Tab leaves the tablist for the search box
    await page.keyboard.press("Tab");
    await expect(search(page)).toBeFocused();
  });

  test("a search from a category tab finds widgets of every category; clearing it goes back to the tab", async ({
    page,
  }) => {
    await openPicker(page);
    await tab(page, "Projects").click();
    await search(page).fill("hacker");
    await expect(cards(page)).toHaveCount(1);
    await expect(cards(page).first()).toContainText("Hacker News");
    await expect(tab(page, "All")).toHaveAttribute("aria-selected", "true");
    await search(page).fill("zzzz");
    await expect(picker(page).getByRole("status").filter({ hasText: "No widget matches" })).toHaveText(
      "No widget matches “zzzz”.",
    );
    await search(page).fill("");
    await expect(tab(page, "Projects")).toHaveAttribute("aria-selected", "true");
    await expect(cards(page)).toHaveCount(5);
  });

  test("the tab row stays put: the dialog keeps its height on a short tab and during a search", async ({
    page,
  }) => {
    await openPicker(page);
    const tablist = picker(page).getByRole("tablist", { name: "Widget categories" });
    const at = async () => {
      const box = await tablist.boundingBox();
      expect(box).not.toBeNull();
      return Math.round(box?.y ?? -1);
    };
    const onAll = await at();
    await tab(page, "System").click();
    await expect(cards(page)).toHaveCount(2);
    expect(await at()).toBe(onAll);
    await search(page).fill("hacker");
    await expect(cards(page)).toHaveCount(1);
    expect(await at()).toBe(onAll);
    await search(page).fill("zzzz");
    await expect(picker(page).getByText(/^No widget matches/)).toBeVisible();
    expect(await at()).toBe(onAll);
    await shot(page, "system-search-empty-dark-1440");
  });

  test("adds a widget from a category tab with the keyboard, and the tab is All again next time", async ({
    page,
  }) => {
    await openPicker(page);
    const grid = page.locator('[data-widget="hn"]:not([data-card])'); // the picker's own card carries data-widget too
    const before = await grid.count();
    await tab(page, "Markets and news").click();
    await page.keyboard.press("Tab"); // into the search box
    await page.keyboard.press("ArrowDown"); // the first card: Hacker News (registry order)
    await expect(cards(page).first()).toBeFocused();
    await expect(cards(page).first()).toContainText("Hacker News");
    await page.keyboard.press("Enter");
    await expect(picker(page)).toHaveCount(0);
    await expect(grid).toHaveCount(before + 1);
    await expect(page.getByRole("status", { name: "Layout editing" })).toContainText(/^Hacker News added at/);

    await page.getByRole("button", { name: "Add widget" }).click();
    await expect(tab(page, "All")).toHaveAttribute("aria-selected", "true");
    await expect(cards(page)).toHaveCount(16);
    await expect(picker(page).getByRole("button", { name: /^Hacker News/ })).toContainText("On this layout");
  });

  for (const theme of ["dark", "light"] as const) {
    test(`axe finds nothing serious or critical on All and on a category tab (${theme}); shots at 1440`, async ({
      page,
    }) => {
      await openPicker(page, theme);
      const check = async () => {
        const results = await new AxeBuilder({ page }).analyze();
        const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
        expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
      };
      await check();
      await shot(page, `all-${theme}-1440`);
      await tab(page, "Agents").click();
      await expect(cards(page)).toHaveCount(6);
      await check();
      await shot(page, `agents-${theme}-1440`);
      if (theme === "dark") {
        await search(page).fill("news");
        await expect(cards(page).first()).toBeVisible();
        await check();
        await shot(page, `search-${theme}-1440`);
      }
    });
  }

  test("at the narrowest dialog the tabs wrap inside it: nothing scrolls sideways", async ({ page }) => {
    // Editing needs a window over 1100 px, where the dialog is at its 560 px cap; it keeps its box when the window
    // narrows while it is open, down to 100vw - 32 px, so check a phone-sized window too.
    await openPicker(page);
    for (const width of [1101, 720, 375]) {
      await page.setViewportSize({ width, height: 812 });
      await expect(picker(page)).toBeVisible();
      const box = await picker(page).evaluate((dialog) => {
        const list = dialog.querySelector<HTMLElement>('[role="tablist"]');
        const outer = dialog.getBoundingClientRect();
        const tabs = [...dialog.querySelectorAll<HTMLElement>('[role="tab"]')].map((t) =>
          t.getBoundingClientRect(),
        );
        return {
          dialogScrolls: dialog.scrollWidth > dialog.clientWidth,
          tablistScrolls: list === null ? true : list.scrollWidth > list.clientWidth,
          inside: tabs.every((t) => t.left >= outer.left && t.right <= outer.right),
          rows: new Set(tabs.map((t) => Math.round(t.top))).size,
          width: Math.round(outer.width),
        };
      });
      expect(box.dialogScrolls, `${String(width)} px: the dialog scrolls sideways`).toBe(false);
      expect(box.tablistScrolls, `${String(width)} px: the tablist scrolls sideways`).toBe(false);
      expect(box.inside, `${String(width)} px: a tab sticks out of the dialog`).toBe(true);
      if (width === 375) {
        expect(box.width).toBe(375 - 32);
        expect(box.rows).toBeGreaterThan(1); // they wrapped
        await shot(page, "narrow-dark-375");
      }
    }
  });
});
