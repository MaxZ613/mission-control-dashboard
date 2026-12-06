import path from "node:path";
import { expect, test, type APIRequestContext, type Locator, type Page } from "@playwright/test";
import { APP_ORIGIN, connectionPill, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// G6: the screenshots of the stage review (docs/briefs/stage-2-review.md). Each test only takes pictures; the behaviour is
// covered by the other specs. `STAGE2_PHASE=before` names the preset pictures "-before" (taken before the height tuning).
const SHOTS = shotsDir("stage-2");
const PHASE = process.env["STAGE2_PHASE"] ?? "after";
const shot = (page: Page, name: string, fullPage = false) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage });
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");

const API = DEMO_URL;
const ORIGIN = APP_ORIGIN;
const headers = { Origin: ORIGIN, ...ONE_SHOT };
const EMPTY = { version: 2, active: null, layouts: [] };
const BOSTON = { name: "Boston, MA", latitude: 42.37, longitude: -71.11, station: "KBOS" };

async function restore(request: APIRequestContext, data: object = EMPTY): Promise<void> {
  const response = await request.put(`${API}/api/layouts`, { headers, data });
  expect(response.ok()).toBe(true);
}
test.afterEach(async ({ request }) => {
  await restore(request);
  await request.put(`${API}/api/widget-settings/markets`, { headers, data: { symbols: ["VOO", "SCHD"] } });
  await request.put(`${API}/api/widget-settings/weather`, { headers, data: { location: BOSTON } });
});

const handle = (page: Page, title: string) =>
  page.getByRole("button", { name: `Move ${title}`, exact: true });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const mine = (id: string, name: string) => ({
  id,
  name,
  hint: "Yours",
  items: [{ id: "system-1", widget: "system", x: 0, y: 0, w: 6, h: 4 }],
});
async function box(locator: Locator) {
  const b = await locator.boundingBox();
  if (b === null) throw new Error("not visible");
  return b;
}

for (const theme of ["dark", "light"] as const) {
  test.describe(`stage 2 pictures (${theme})`, () => {
    for (const layout of ["overview", "focus", "markets"]) {
      test(`${layout} (${PHASE} the height tuning)`, async ({ page }) => {
        await openApp(page, { theme, layout });
        await live(page);
        await page.waitForTimeout(600);
        await shot(page, `${layout}-${theme}-${PHASE}`, true);
      });
    }

    test("edit mode, a card mid-drag, and the picker", async ({ page }) => {
      await openApp(page, { theme, viewport: { width: 1440, height: 980 } });
      await live(page);
      await page.getByRole("button", { name: "Edit layout" }).click();
      await expect(page.getByRole("button", { name: "Done" })).toBeVisible();
      await page.mouse.move(5, 5);
      await shot(page, `edit-${theme}`);
      const system = await box(page.locator('[data-widget="system"]'));
      const from = await box(handle(page, "Weather"));
      await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
      await page.mouse.down();
      await page.mouse.move(from.x + from.width / 2 + 8, from.y + from.height / 2 + 8, { steps: 3 });
      await page.mouse.move(system.x + 60, system.y + 40, { steps: 18 });
      await page.evaluate(
        () => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))),
      );
      await expect(page.locator(".react-grid-placeholder")).toBeVisible();
      await shot(page, `drag-${theme}`);
      await page.mouse.up();
      await page.getByRole("button", { name: "Cancel" }).click();
      await page.getByRole("button", { name: "Discard changes" }).click();
      await page.getByRole("button", { name: "Edit layout" }).click();
      await page.getByRole("button", { name: "Add widget" }).click();
      await expect(page.getByRole("dialog", { name: "Add a widget" })).toBeVisible();
      await shot(page, `picker-${theme}`);
    });

    test("the picker at 600 px tall", async ({ page }) => {
      await openApp(page, { theme, viewport: { width: 1440, height: 600 } });
      await live(page);
      await page.getByRole("button", { name: "Edit layout" }).click();
      await page.getByRole("button", { name: "Add widget" }).click();
      await expect(page.getByRole("dialog", { name: "Add a widget" })).toBeVisible();
      await shot(page, `picker-600-${theme}`);
    });

    test("your layouts: the sidebar, the ⋯ menu and the manage dialog", async ({ page, request }) => {
      await restore(request, {
        version: 2,
        active: "a",
        layouts: [mine("a", "Morning routine"), mine("b", "Markets only")],
      });
      await openApp(page, { theme, keepSaved: true });
      await expect(nav(page).getByRole("button", { name: "New layout" })).toBeEnabled();
      await shot(page, `sidebar-${theme}`);
      await nav(page).getByRole("button", { name: "Options for Morning routine" }).click();
      await expect(page.getByRole("menuitem", { name: "Rename" })).toBeVisible();
      await shot(page, `menu-${theme}`);
      await page.keyboard.press("Escape");
      await page.setViewportSize({ width: 1000, height: 700 }); // the sidebar collapses; Manage layouts is there
      await nav(page).getByRole("button", { name: "Manage layouts" }).click();
      await expect(page.getByRole("dialog")).toBeVisible();
      await shot(page, `manage-${theme}`);
    });

    test("two Markets cards with different stocks", async ({ page, request }) => {
      const markets = (id: string, x: number, symbols: string[]) => ({
        id,
        widget: "markets",
        x,
        y: 0,
        w: 6,
        h: 4,
        settings: { symbols },
      });
      await restore(request, {
        version: 2,
        active: "pair",
        layouts: [
          {
            id: "pair",
            name: "Pair",
            hint: "",
            items: [markets("m1", 0, ["VOO"]), markets("m2", 6, ["AAPL", "MSFT"])],
          },
        ],
      });
      await openApp(page, { theme, keepSaved: true, layout: "pair" });
      const cards = page.getByRole("region", { name: "Markets" });
      await expect(cards.nth(1)).toContainText("AAPL", { timeout: 15_000 });
      await expect(cards.nth(0)).toContainText("VOO");
      await page.waitForTimeout(600);
      await shot(page, `two-markets-${theme}`);
    });
  });
}
