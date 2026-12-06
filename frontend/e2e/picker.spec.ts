import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { APP_ORIGIN, connectionPill, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Stage 2, G3: the Add widget picker, and the G2/G4 integration: Done saves through the layout queue, switching layouts
// while editing asks first, and a returning user's cards never show at the preset's positions before the saved ones.
const SHOTS = shotsDir("fe2-g3");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");

const BACKEND = DEMO_URL;
const ORIGIN = APP_ORIGIN;
const EMPTY = { version: 2, active: null, layouts: [] };
test.afterEach(async ({ request }) => {
  const response = await request.put(`${BACKEND}/api/layouts`, {
    headers: { Origin: ORIGIN, ...ONE_SHOT },
    data: EMPTY,
  });
  expect(response.ok()).toBe(true);
});

const done = (page: Page) => page.getByRole("button", { name: "Done" });
const announcer = (page: Page) => page.getByRole("status", { name: "Layout editing" });
const picker = (page: Page) => page.getByRole("dialog", { name: "Add a widget" });

async function startEditing(page: Page): Promise<void> {
  await page.getByRole("button", { name: "Edit layout" }).click();
  await expect(done(page)).toBeVisible();
}
async function openPicker(page: Page): Promise<void> {
  await page.getByRole("button", { name: "Add widget" }).click();
  await expect(picker(page)).toBeVisible();
}

interface Cell {
  widget: string;
  x: number;
  y: number;
  w: number;
  h: number;
}
async function readCells(page: Page): Promise<Cell[]> {
  return page.evaluate(() => {
    const first = document.querySelector<HTMLElement>("[data-widget]");
    const grid = first?.parentElement?.getBoundingClientRect();
    if (grid === undefined) return [];
    const gap = 20;
    const row = 80;
    const col = (grid.width - 11 * gap) / 12;
    return [...document.querySelectorAll<HTMLElement>("[data-widget]")].map((cell) => {
      const box = cell.getBoundingClientRect();
      return {
        widget: cell.dataset["widget"] ?? "",
        x: Math.round((box.left - grid.left) / (col + gap)),
        y: Math.round((box.top - grid.top) / (row + gap)),
        w: Math.round((box.width + gap) / (col + gap)),
        h: Math.round((box.height + gap) / (row + gap)),
      };
    });
  });
}
/** Cards glide for 340 ms: wait until no card is animating, then read until two reads agree. */
async function cells(page: Page): Promise<Cell[]> {
  await page.waitForFunction(() =>
    [...document.querySelectorAll("[data-widget]")].every((cell) => cell.getAnimations().length === 0),
  );
  let last = JSON.stringify(await readCells(page));
  for (let i = 0; i < 20; i += 1) {
    await page.waitForTimeout(120);
    const now = JSON.stringify(await readCells(page));
    if (now === last) break;
    last = now;
  }
  return JSON.parse(last) as Cell[];
}
async function expectNoOverlap(page: Page): Promise<void> {
  const all = await cells(page);
  for (const a of all) {
    expect(a.x + a.w, `${a.widget} ends inside the grid`).toBeLessThanOrEqual(12);
    for (const b of all) {
      if (a === b) continue;
      const apart = a.x + a.w <= b.x || b.x + b.w <= a.x || a.y + a.h <= b.y || b.y + b.h <= a.y;
      expect(apart, `${a.widget} and ${b.widget} overlap`).toBe(true);
    }
  }
}
async function reload(page: Page): Promise<void> {
  const loaded = page.waitForResponse(
    (response) => response.url().endsWith("/api/layouts") && response.request().method() === "GET",
  );
  await page.reload();
  await loaded;
  await live(page);
}

// every widget title, longest first so "Agent usage" is never read as "Agents"
const TITLES = [
  "System",
  "Weather",
  "Markets",
  "Deadlines",
  "Hacker News",
  "Pipeline log",
  "World news",
  "Git and projects", // wi-c
  "Needs attention",
  "Agent usage",
  "Agents",
  "Quick launch pad", // C8
  "AI spend and limits", // C8
  "Overnight report", // C8
].sort((a, b) => b.length - a.length);

test.describe("the Add widget picker", () => {
  test("lists every widget with a description, a footprint and a static preview", async ({ page }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    await openPicker(page);
    const cards = picker(page).locator("button[data-card]");
    await expect(cards).toHaveCount(16); // stage 3 added Agents, Needs attention and Agent usage; W0 removed GCP usage; wi-e added Stage progress; wi-d added Build and test health; wi-c added Git; C8 added three
    await expect(picker(page).getByRole("button", { name: /Markets/ })).toContainText("On this layout");
    await expect(picker(page).getByRole("button", { name: /System/ })).toContainText("5×4 cells");
    await expect(picker(page).getByRole("button", { name: /Hacker News/ })).toContainText(/Top stories/);
    // 16 widgets: above SEARCH_THRESHOLD (8), so the search shows, and it filters by title or description
    const search = picker(page).getByRole("searchbox", { name: "Search widgets" });
    await expect(search).toBeVisible();
    await search.fill("agent");
    await expect(cards).toHaveCount(3); // Agents, Agent usage, and Needs attention (its description says "Agents")
    await search.fill("");
    await expect(cards).toHaveCount(16); // wi-e, wi-d and wi-c added one each; C8 three
  });

  test("at 600 px tall the dialog still fits the window, the list scrolls, and every widget can be reached", async ({
    page,
  }) => {
    await openApp(page, { viewport: { width: 1440, height: 600 } });
    await live(page);
    await startEditing(page);
    await openPicker(page);
    const dialogBox = await picker(page).boundingBox();
    expect(dialogBox).not.toBeNull();
    expect(dialogBox?.y ?? -1).toBeGreaterThanOrEqual(0);
    expect((dialogBox?.y ?? 0) + (dialogBox?.height ?? 0)).toBeLessThanOrEqual(600);
    const list = picker(page).getByRole("list", { name: "Widgets" });
    const scrolls = await list.evaluate((el) => el.scrollHeight > el.clientHeight);
    expect(scrolls).toBe(true); // 8 widgets do not fit in 600 px: the list scrolls inside the dialog
    // the title and the close button stay in view while the list scrolls
    await expect(picker(page).getByRole("heading", { name: "Add a widget" })).toBeInViewport();
    await expect(picker(page).getByRole("button", { name: "Close" })).toBeInViewport();
    const last = picker(page).locator("button[data-card]").last();
    await last.scrollIntoViewIfNeeded();
    await expect(last).toBeInViewport();
    await expect(last).toBeVisible();
  });

  test("adds a second Markets card, Done, and a reload shows two Markets cards with no overlap", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    await openPicker(page);
    await picker(page)
      .getByRole("button", { name: /Markets/ })
      .click();
    await expect(picker(page)).toHaveCount(0);
    await expect(page.locator('[data-widget="markets"]')).toHaveCount(2);
    await expectNoOverlap(page);
    await done(page).click();
    await expect(done(page)).toHaveCount(0);
    await reload(page);
    await expect(page.locator('[data-widget="markets"]')).toHaveCount(2);
    await expectNoOverlap(page);
  });

  test("Undo takes an added card away again, in one step", async ({ page }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    const before = await cells(page);
    await openPicker(page);
    await picker(page)
      .getByRole("button", { name: /Weather/ })
      .click();
    await expect(page.locator('[data-widget="weather"]')).toHaveCount(2);
    await page.getByRole("button", { name: "Undo", exact: true }).click();
    await expect(page.locator('[data-widget="weather"]')).toHaveCount(1);
    expect(await cells(page)).toEqual(before);
  });

  test("keyboard only: Down and Enter add a widget, focus lands on the new card's handle, it is announced, and Escape closes without adding", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    await page.getByRole("button", { name: "Add widget" }).focus();
    await page.keyboard.press("Enter");
    await expect(picker(page)).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(picker(page)).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Add widget" })).toBeFocused();
    await expect(page.locator("[data-widget]")).toHaveCount(8); // wi-c: Git and projects

    await page.keyboard.press("Enter");
    await expect(picker(page)).toBeVisible();
    // with 16 widgets the focus starts in the search box: Down goes to the first card, Down again to the second
    await expect(picker(page).getByRole("searchbox", { name: "Search widgets" })).toBeFocused();
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowDown");
    const second = picker(page).locator("button[data-card]").nth(1);
    await expect(second).toBeFocused();
    const text = await second.innerText();
    const title = TITLES.find((t) => text.startsWith(t));
    expect(title, "the second card starts with a widget title").toBeDefined();
    await page.keyboard.press("Enter");
    await expect(picker(page)).toHaveCount(0);
    await expect(page.locator("[data-widget]")).toHaveCount(9);
    await expect(announcer(page)).toContainText(
      new RegExp(String.raw`^${title ?? ""} added at column \d+, row \d+$`),
    );
    const focused = page.locator(":focus");
    await expect(focused).toHaveAttribute("data-handle-for", /.+/);
    await expect(focused).toHaveAccessibleName(/^Move /);
    await expectNoOverlap(page);
  });

  test("the new card is ringed for a moment (not with reduced motion)", async ({ page }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    await openPicker(page);
    await picker(page)
      .getByRole("button", { name: /Weather/ })
      .click();
    await expect(page.locator('[data-fresh="true"]')).toHaveCount(1);
    await expect(page.locator('[data-fresh="true"]')).toHaveCount(0, { timeout: 4000 });

    await page.emulateMedia({ reducedMotion: "reduce" });
    await openPicker(page);
    await picker(page)
      .getByRole("button", { name: /Weather/ })
      .click();
    const ring = await page.locator('[data-fresh="true"]').evaluate((el) => getComputedStyle(el).boxShadow);
    expect(ring).toBe("none");
  });

  for (const theme of ["dark", "light"] as const) {
    test(`axe finds nothing serious or critical with the picker open (${theme}), and a screenshot`, async ({
      page,
    }) => {
      await openApp(page, { theme });
      await live(page);
      await startEditing(page);
      await openPicker(page);
      const results = await new AxeBuilder({ page }).analyze();
      const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
      expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
      await shot(page, `picker-${theme}`);
    });
  }

  for (const level of ["semi", "full"] as const) {
    test(`the privacy scan finds nothing with the picker open at ${level} (the previews are static)`, async ({
      page,
    }) => {
      await openApp(page, { privacyAtLaunch: level });
      await live(page);
      await startEditing(page);
      await openPicker(page);
      await expectNoPrivateText(page, level);
      await expect(picker(page).locator("svg").first()).toBeVisible();
    });
  }
});

test.describe("integration with layout management and the first paint", () => {
  test("switching layouts while editing asks first: Keep editing stays, Discard goes", async ({ page }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    await page.getByRole("button", { name: "Remove Weather" }).click();
    const nav = page.getByRole("navigation", { name: "Main" });
    await nav.getByRole("button", { name: "Focus", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Discard changes to Overview?" });
    await expect(dialog).toBeVisible();
    await dialog.getByRole("button", { name: "Keep editing" }).click();
    await expect(done(page)).toBeVisible();
    await expect(page.locator('[data-widget="weather"]')).toHaveCount(0);

    await nav.getByRole("button", { name: "Focus", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Discard" }).click();
    await expect(page.getByRole("heading", { level: 1, name: "Focus" })).toBeVisible();
    await expect(done(page)).toHaveCount(0);
    // the discarded edit was never saved
    await nav.getByRole("button", { name: "Overview", exact: true }).click();
    await expect(page.locator('[data-widget="weather"]')).toHaveCount(1);
  });

  test("without changes, switching just leaves edit mode; New layout and the ⋯ menus are off while editing", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    const nav = page.getByRole("navigation", { name: "Main" });
    await expect(nav.getByRole("button", { name: "New layout" })).toBeDisabled();
    await expect(nav.getByRole("button", { name: "Options for Focus" })).toBeDisabled();
    await nav.getByRole("button", { name: "Markets", exact: true }).click();
    await expect(page.getByRole("heading", { level: 1, name: "Markets" })).toBeVisible();
    await expect(done(page)).toHaveCount(0);
    await expect(nav.getByRole("button", { name: "New layout" })).toBeEnabled();
  });

  test("a returning user's cards never appear at the preset's positions before the saved ones", async ({
    page,
    request,
  }) => {
    // Save an Overview whose System card sits where the preset has nothing: column 8, row 1 (the preset has it at column 1).
    const first = await request.get(`${BACKEND}/api/layouts`, { headers: ONE_SHOT });
    expect(first.ok()).toBe(true);
    await openApp(page);
    await live(page);
    await startEditing(page);
    const system = page.getByRole("button", { name: "Move System", exact: true });
    await system.focus();
    await page.keyboard.press("Enter");
    for (let i = 0; i < 7; i += 1) await page.keyboard.press("ArrowRight");
    await page.keyboard.press("Enter");
    await done(page).click();
    await expect(done(page)).toHaveCount(0);

    // Watch every frame of the next load; make the layouts answer slowly so a premature paint would be seen.
    await page.addInitScript(() => {
      const seen = new Set<string>();
      (window as unknown as { __seen: Set<string> }).__seen = seen;
      const tick = () => {
        const el = document.querySelector<HTMLElement>('[data-widget="system"]');
        if (el !== null) seen.add(el.style.transform);
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    });
    await page.route("**/api/layouts", async (route) => {
      if (route.request().method() === "GET") await new Promise((resolve) => setTimeout(resolve, 400));
      await route.continue();
    });
    await page.reload();
    await live(page);
    await expect(page.locator('[data-widget="system"]')).toBeVisible();
    await page.waitForTimeout(400);
    const seen = await page.evaluate(() => [...(window as unknown as { __seen: Set<string> }).__seen]);
    expect(seen.length).toBeGreaterThan(0);
    expect(seen.filter((t) => t.startsWith("translate(0px, 0px)"))).toEqual([]);
  });

  test("when the backend's layouts cannot be fetched the presets show at once", async ({ page }) => {
    await page.route("**/api/layouts", (route) => {
      if (route.request().method() === "GET") return route.fulfill({ status: 500, body: "{}" });
      return route.continue();
    });
    await openApp(page, { keepSaved: true });
    await expect(page.locator("[data-widget]")).toHaveCount(8); // wi-c: Git and projects
  });
});
