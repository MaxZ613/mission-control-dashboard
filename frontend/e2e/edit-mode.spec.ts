import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { APP_ORIGIN, connectionPill, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Stage 2, G2: edit mode. Drag, resize, remove and undo with the mouse and the keyboard, Cancel and Done, Reset on a
// preset, no overlaps after every operation, axe and the privacy scan in edit mode, no animation restarts on a drag.
const SHOTS = shotsDir("fe2-g2");
/** Tall enough that the whole Overview is on screen (a mouse drag across the page needs every card in view). */
const TALL = { width: 1440, height: 1900 };
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");

/** The demo server (slot 1) keeps what Done saves for the whole run, so every spec puts the empty document back. */
const BACKEND = DEMO_URL;
const ORIGIN = APP_ORIGIN;
test.afterEach(async ({ request }) => {
  const response = await request.put(`${BACKEND}/api/layouts`, {
    headers: { Origin: ORIGIN, ...ONE_SHOT },
    data: { version: 2, active: null, layouts: [] },
  });
  expect(response.ok()).toBe(true);
});

interface Cell {
  widget: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

/** Every card's cells (column, row, width, height), from where the card is drawn, at the comfortable density. */
async function cells(page: Page): Promise<Cell[]> {
  // Cards glide (340 ms, and a dropped card glides from wherever it was let go): wait until no card is animating, then
  // read until two reads agree.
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

const cellOf = async (page: Page, widget: string): Promise<Cell> => {
  const found = (await cells(page)).find((c) => c.widget === widget);
  if (found === undefined) throw new Error(`no card for ${widget}`);
  return found;
};

/** No two cards share a cell, and none leaves the 12 columns. */
async function expectNoOverlap(page: Page): Promise<void> {
  const all = await cells(page);
  for (const a of all) {
    expect(a.x, `${a.widget} starts inside the grid`).toBeGreaterThanOrEqual(0);
    expect(a.x + a.w, `${a.widget} ends inside the grid`).toBeLessThanOrEqual(12);
    for (const b of all) {
      if (a === b) continue;
      const apart = a.x + a.w <= b.x || b.x + b.w <= a.x || a.y + a.h <= b.y || b.y + b.h <= a.y;
      expect(apart, `${a.widget} and ${b.widget} overlap`).toBe(true);
    }
  }
}

async function box(locator: Locator) {
  const b = await locator.boundingBox();
  if (b === null) throw new Error("not visible");
  return b;
}

/** Reloads and waits until the saved layouts have come back from the backend (the cards start on the preset and move once they have). */
async function reload(page: Page): Promise<void> {
  const loaded = page.waitForResponse(
    (response) => response.url().endsWith("/api/layouts") && response.request().method() === "GET",
  );
  await page.reload();
  await loaded;
  await live(page);
}

const handle = (page: Page, title: string) =>
  page.getByRole("button", { name: `Move ${title}`, exact: true });
const announcer = (page: Page) => page.getByRole("status", { name: "Layout editing" });
const done = (page: Page) => page.getByRole("button", { name: "Done" });

async function startEditing(page: Page): Promise<void> {
  await page.getByRole("button", { name: "Edit layout" }).click();
  await expect(done(page)).toBeVisible();
}

/** A mouse drag from the middle of `from` to the middle of `to` (plus an offset), in small steps, optionally letting go. */
async function dragTo(
  page: Page,
  from: Locator,
  target: { x: number; y: number },
  release = true,
): Promise<void> {
  // Cards may still be gliding (after a Cancel, say): wait until they stand still, or the grip's box is read mid-glide
  // and the press lands beside it.
  await cells(page);
  const start = await box(from);
  const held = from.locator("xpath=ancestor::*[@data-widget][1]");
  const heldStart = await box(held);
  await page.mouse.move(start.x + start.width / 2, start.y + start.height / 2);
  await page.mouse.down();
  await page.mouse.move(start.x + start.width / 2 + 8, start.y + start.height / 2 + 8, { steps: 3 });
  await page.mouse.move(target.x, target.y, { steps: 18 });
  // Let the grid draw the last position (it redraws once per frame while dragging) before letting go, as a hand would.
  // Two animation frames were not enough on a loaded machine (the card was still a few frames behind the pointer, and the
  // drop landed where it had been 5 moves earlier: the old flake), so wait until the held card has caught up: it sits where
  // it was picked up, moved by exactly the distance the pointer travelled.
  const wantX = heldStart.x + (target.x - (start.x + start.width / 2));
  const wantY = heldStart.y + (target.y - (start.y + start.height / 2));
  await expect
    .poll(
      async () => {
        const now = await box(held);
        return Math.abs(now.x - wantX) < 4 && Math.abs(now.y - wantY) < 4;
      },
      { message: "the held card follows the pointer to the drop point" },
    )
    .toBe(true);
  await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  if (release) await page.mouse.up();
}

test.describe("entering and leaving", () => {
  test("the Edit layout button and the E key start editing; the bar replaces the controls; a clean Cancel leaves at once", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    await expect(handle(page, "System")).toHaveCount(0);
    await page.keyboard.press("e");
    await expect(done(page)).toBeVisible();
    await expect(page.getByRole("button", { name: /^Privacy:/ })).toHaveCount(0);
    await expect(handle(page, "System")).toBeVisible();
    await expect(handle(page, "System")).toBeFocused();
    await expect(announcer(page)).toContainText("Editing the layout");
    await page.getByRole("button", { name: "Cancel" }).click();
    await expect(done(page)).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Edit layout" })).toBeFocused();
  });

  test("below 1100 px the button is unavailable and says why; at 1101 px it works", async ({ page }) => {
    await openApp(page, { viewport: { width: 1000, height: 900 } });
    const button = page.getByRole("button", { name: "Edit layout" });
    await expect(button).toHaveAttribute("aria-disabled", "true");
    await button.click({ force: true });
    await expect(done(page)).toHaveCount(0);
    await page.mouse.move(2, 2);
    await button.hover();
    await expect(page.getByRole("tooltip").first()).toContainText("Widen the window to edit the layout");
    await page.keyboard.press("e");
    await expect(done(page)).toHaveCount(0);
    await page.setViewportSize({ width: 1101, height: 900 });
    await button.click();
    await expect(done(page)).toBeVisible();
  });

  test("narrowing the window while editing keeps the draft and says so; widening resumes", async ({
    page,
  }) => {
    await openApp(page);
    await startEditing(page);
    await handle(page, "World news").press("Delete");
    await expect(page.locator('[data-widget="news"]')).toHaveCount(0);
    await page.setViewportSize({ width: 900, height: 900 });
    await expect(page.getByText(/Widen the window to keep editing/)).toBeVisible();
    await page.setViewportSize({ width: 1440, height: 980 });
    await expect(page.getByText(/Widen the window to keep editing/)).toHaveCount(0);
    await expect(page.locator('[data-widget="news"]')).toHaveCount(0);
    await expect(page.locator('[data-widget="system"]')).toBeVisible();
  });

  test("Escape leaves edit mode (asking first when there are changes) and a dialog keeps the key for itself", async ({
    page,
  }) => {
    await openApp(page);
    await startEditing(page);
    await handle(page, "World news").press("Delete");
    await page.keyboard.press("Escape");
    const dialog = page.getByRole("dialog", { name: "Discard your changes?" });
    await expect(dialog).toBeVisible();
    await page.keyboard.press("Escape"); // the dialog closes; editing goes on
    await expect(dialog).toHaveCount(0);
    await expect(done(page)).toBeVisible();
    await expect(page.locator('[data-widget="news"]')).toHaveCount(0);
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "Discard changes" }).click();
    await expect(done(page)).toHaveCount(0);
    await expect(page.locator('[data-widget="news"]')).toBeVisible();
  });
});

test.describe("the mouse", () => {
  test("drag a card to the top: the others are pushed down and float up, nothing overlaps, and Done keeps it through a reload", async ({
    page,
  }) => {
    await openApp(page, { viewport: TALL });
    await live(page);
    const before = await cellOf(page, "system");
    expect(before.y).toBe(0);
    await startEditing(page);
    const news = page.locator('[data-widget="news"]');
    await dragTo(page, handle(page, "World news"), {
      x: (await box(news)).x + 40,
      y: (await box(page.locator('[data-widget="system"]'))).y - 30,
    });
    await expectNoOverlap(page);
    expect((await cellOf(page, "news")).y).toBe(0);
    expect((await cellOf(page, "system")).y).toBeGreaterThan(0);
    await expect(announcer(page)).toContainText("World news moved");
    await done(page).click();
    await expect(done(page)).toHaveCount(0);
    expect((await cellOf(page, "news")).y).toBe(0);
    await reload(page);
    await expect.poll(async () => (await cellOf(page, "news")).y).toBe(0);
    await expectNoOverlap(page);
  });

  test("resize with the corner: the card snaps to whole cells, neighbours are pushed down, nothing overlaps", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    const weather = await cellOf(page, "weather");
    await startEditing(page);
    const card = page.locator('[data-widget="weather"]');
    const corner = card.locator(".react-resizable-handle-se");
    const c = await box(corner);
    await page.mouse.move(c.x + c.width / 2, c.y + c.height / 2);
    await page.mouse.down();
    await page.mouse.move(c.x + 60, c.y + 60, { steps: 6 });
    await page.mouse.move(c.x + 180, c.y + 190, { steps: 12 });
    await page.mouse.up();
    const after = await cellOf(page, "weather");
    expect(after.w).toBeGreaterThan(weather.w);
    expect(after.h).toBeGreaterThan(weather.h);
    await expectNoOverlap(page);
    await expect(announcer(page)).toContainText("Weather resized");
  });

  test("a card cannot be resized below its minimum size", async ({ page }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    const corner = page.locator('[data-widget="system"] .react-resizable-handle-se');
    const c = await box(corner);
    await page.mouse.move(c.x + c.width / 2, c.y + c.height / 2);
    await page.mouse.down();
    await page.mouse.move(c.x - 300, c.y - 300, { steps: 12 });
    await page.mouse.up();
    const system = await cellOf(page, "system");
    expect(system.w).toBe(3);
    expect(system.h).toBe(3);
    await expectNoOverlap(page);
  });

  test("a drag does not restart anything inside the cards (the same elements are still there), and the page does not scroll sideways", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    const tagged = await page.evaluate(() => {
      // Every element with a class or a drawing (the bare text spans change with the live data's own updates).
      const nodes = [...document.querySelectorAll<HTMLElement>("[data-card-body] :is([class], svg, svg *)")];
      nodes.forEach((node, i) => {
        (node as unknown as { __tag: number }).__tag = i;
      });
      return nodes.length;
    });
    expect(tagged).toBeGreaterThan(20);
    const system = page.locator('[data-widget="system"]');
    await dragTo(page, handle(page, "Weather"), {
      x: (await box(system)).x + 100,
      y: (await box(system)).y + 60,
    });
    const survivors = await page.evaluate(
      () =>
        [...document.querySelectorAll("[data-card-body] :is([class], svg, svg *)")].filter(
          (n) => "__tag" in n,
        ).length,
    );
    expect(survivors).toBe(tagged);
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
  });

  test("while editing, card bodies are inert; the handle and the remove button stay usable", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    await expect(page.getByRole("button", { name: "Refresh Weather" })).toBeVisible();
    await startEditing(page);
    await expect(page.getByRole("button", { name: "Refresh Weather" })).toHaveCount(0);
    const inert = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>("[data-card-body]")].every((body) => body.inert),
    );
    expect(inert).toBe(true);
    await expect(handle(page, "Weather")).toBeEnabled();
    await expect(page.getByRole("button", { name: "Remove Weather" })).toBeEnabled();
    await page.getByRole("button", { name: "Cancel" }).click();
    await expect(page.getByRole("button", { name: "Refresh Weather" })).toBeVisible();
    const live2 = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>("[data-card-body]")].some((body) => body.inert),
    );
    expect(live2).toBe(false);
  });
});

test.describe("mouse and keyboard together", () => {
  test("a mouse drag of a card that was picked up with the keyboard is kept (the draft follows what is on screen), and the dragged card has no glide", async ({
    page,
  }) => {
    await openApp(page, { viewport: TALL });
    await live(page);
    await startEditing(page);
    await handle(page, "World news").focus();
    await page.keyboard.press("Enter");
    const system = await box(page.locator('[data-widget="system"]'));
    await dragTo(page, handle(page, "World news"), { x: system.x + 40, y: system.y - 30 }, false);
    const transition = await page.evaluate(
      () => getComputedStyle(document.querySelector('[data-widget="news"]') as Element).transitionDuration,
    );
    expect(Number.parseFloat(transition)).toBe(0);
    await page.mouse.up();
    await expect(page.getByRole("button", { name: "Done" })).toBeVisible();
    await done(page).click();
    await expect(done(page)).toHaveCount(0);
    await reload(page);
    await expect.poll(async () => (await cellOf(page, "news")).y).toBe(0);
  });
});

test.describe("the keyboard", () => {
  test("pick up, move, drop: every step is announced, and the result matches the mouse's", async ({
    page,
  }) => {
    await openApp(page, { viewport: TALL });
    await live(page);
    await startEditing(page);
    const news = handle(page, "World news");
    await news.focus();
    await page.keyboard.press("Enter");
    await expect(announcer(page)).toContainText("World news picked up. Column 1, row 17, 12 wide, 2 tall"); // wi-c: Overview grew by two rows
    for (let i = 0; i < 20; i += 1) {
      await page.keyboard.press("ArrowUp");
      if (((await announcer(page).textContent()) ?? "").includes("Can't move further")) break;
    }
    expect((await cellOf(page, "news")).y).toBe(0);
    await expectNoOverlap(page);
    await page.keyboard.press("Enter");
    await expect(announcer(page)).toContainText("World news dropped. Column 1, row 1, 12 wide, 2 tall");
    const byKeyboard = await cells(page);
    await page.getByRole("button", { name: "Cancel" }).click();
    await page.getByRole("button", { name: "Discard changes" }).click();

    // The same move with the mouse.
    await startEditing(page);
    const system = await box(page.locator('[data-widget="system"]'));
    await dragTo(page, handle(page, "World news"), { x: system.x + 40, y: system.y - 30 });
    expect(await cells(page)).toEqual(byKeyboard);
  });

  test("Shift+arrows resize within the minimum size and the 12 columns; Escape puts the card back", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    const before = await cellOf(page, "weather");
    const weather = handle(page, "Weather");
    await weather.focus();
    await page.keyboard.press("Space");
    await page.keyboard.press("Shift+ArrowRight");
    await expect(announcer(page)).toContainText("Weather resized. Column 6, row 1, 4 wide, 4 tall");
    await page.keyboard.press("Shift+ArrowDown");
    await expect(announcer(page)).toContainText("5 tall");
    await page.keyboard.press("Escape");
    await expect(announcer(page)).toContainText("Cancelled");
    expect(await cellOf(page, "weather")).toEqual(before);
    await expect(done(page)).toBeVisible(); // Escape only put the card back
    // Down to the minimum and no further.
    await page.keyboard.press("Enter");
    for (let i = 0; i < 6; i += 1) await page.keyboard.press("Shift+ArrowLeft");
    await expect(announcer(page)).toContainText("Already at the minimum width, 2");
    for (let i = 0; i < 6; i += 1) await page.keyboard.press("Shift+ArrowUp");
    await expect(announcer(page)).toContainText("Already at the minimum height, 3");
    await page.keyboard.press("Enter");
    const small = await cellOf(page, "weather");
    expect([small.w, small.h]).toEqual([2, 3]);
    await expectNoOverlap(page);
    // And at the right edge: Markets ends at column 12, so it cannot grow wider.
    const markets = handle(page, "Markets");
    await markets.focus();
    await page.keyboard.press("Enter");
    await page.keyboard.press("Shift+ArrowRight");
    await expect(announcer(page)).toContainText("Already at the full width");
    await page.keyboard.press("ArrowRight");
    await expect(announcer(page)).toContainText("Can't move further");
    await page.keyboard.press("Enter");
  });

  test("keyboard only: move a card, Done, reload, and it stays; Delete removes and Undo brings it back", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    await page.getByRole("button", { name: "Edit layout" }).focus();
    await page.keyboard.press("Enter");
    await expect(handle(page, "System")).toBeFocused();
    await page.keyboard.press("Tab"); // the remove button
    await page.keyboard.press("Tab"); // Weather's settings gear (it stays usable while editing)
    await page.keyboard.press("Tab"); // the next card's handle
    await expect(handle(page, "Weather")).toBeFocused();
    await page.keyboard.press("Enter");
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("Enter");
    const moved = await cellOf(page, "weather");
    await expectNoOverlap(page);
    await handle(page, "World news").focus();
    await page.keyboard.press("Delete");
    await expect(page.locator('[data-widget="news"]')).toHaveCount(0);
    await expect(announcer(page)).toContainText("World news removed");
    await expect(page.getByText("World news removed", { exact: true })).toBeVisible();
    await page.keyboard.press("Control+z");
    await expect(page.locator('[data-widget="news"]')).toBeVisible();
    await page.keyboard.press("Control+Shift+z"); // redo: removed again
    await expect(page.locator('[data-widget="news"]')).toHaveCount(0);
    await page.keyboard.press("Control+y"); // redo with nothing to redo: nothing
    await page.keyboard.press("Control+z");
    await expect(page.locator('[data-widget="news"]')).toBeVisible();
    await done(page).focus();
    await page.keyboard.press("Enter");
    await expect(done(page)).toHaveCount(0);
    await reload(page);
    await expect.poll(() => cellOf(page, "weather")).toEqual(moved);
    await expectNoOverlap(page);
  });
});

test.describe("remove, Undo, Cancel, Reset", () => {
  test("remove shows 'removed · Undo'; Undo brings the card back where it was", async ({ page }) => {
    await openApp(page);
    await live(page);
    const all = await cells(page);
    await startEditing(page);
    await page.getByRole("button", { name: "Remove Markets" }).click();
    await expect(page.locator('[data-widget="markets"]')).toHaveCount(0);
    await expectNoOverlap(page);
    await expect(handle(page, "World news")).toBeVisible();
    await page.getByRole("button", { name: "Undo", exact: true }).first().click();
    await expect(page.locator('[data-widget="markets"]')).toBeVisible();
    expect(await cells(page)).toEqual(all);
  });

  test("Cancel (after confirming) restores the saved layout; nothing was saved", async ({ page }) => {
    await openApp(page);
    await live(page);
    const before = await cells(page);
    await startEditing(page);
    await page.getByRole("button", { name: "Remove Weather" }).click();
    await page.getByRole("button", { name: "Cancel" }).click();
    await page.getByRole("button", { name: "Keep editing" }).click();
    await expect(done(page)).toBeVisible();
    await page.getByRole("button", { name: "Cancel" }).click();
    await page.getByRole("button", { name: "Discard changes" }).click();
    await expect(done(page)).toHaveCount(0);
    expect(await cells(page)).toEqual(before);
    await reload(page);
    await expect.poll(() => cells(page)).toEqual(before);
  });

  test("Reset to default on a preset puts the shipped positions back, and saving it removes the override", async ({
    page,
    request,
  }) => {
    await openApp(page);
    await live(page);
    const shipped = await cells(page);
    await startEditing(page);
    await expect(page.getByRole("button", { name: "Reset to default" })).toBeDisabled();
    await page.getByRole("button", { name: "Remove Weather" }).click();
    await page.getByRole("button", { name: "Remove Pipeline log" }).click();
    await done(page).click();
    await expect(done(page)).toHaveCount(0);
    const saved = (await (await request.get(`${BACKEND}/api/layouts`, { headers: ONE_SHOT })).json()) as {
      layouts: unknown[];
    };
    expect(saved.layouts).toHaveLength(1);
    expect(await cells(page)).toHaveLength(shipped.length - 2);

    await startEditing(page);
    await page.getByRole("button", { name: "Reset to default" }).click();
    expect(await cells(page)).toEqual(shipped);
    await page.getByRole("button", { name: "Undo", exact: true }).first().click(); // Reset is undoable
    expect(await cells(page)).toHaveLength(shipped.length - 2);
    await page.getByRole("button", { name: "Redo" }).click();
    await done(page).click();
    await expect(done(page)).toHaveCount(0);
    const cleared = (await (await request.get(`${BACKEND}/api/layouts`, { headers: ONE_SHOT })).json()) as {
      layouts: unknown[];
    };
    expect(cleared.layouts).toHaveLength(0);
    await reload(page);
    await expect.poll(() => cells(page)).toEqual(shipped);
  });

  test("a failed Done keeps the draft and says so; trying again works", async ({ page }) => {
    await openApp(page);
    await live(page);
    await startEditing(page);
    await page.getByRole("button", { name: "Remove Weather" }).click();
    let refuse = true;
    await page.route("**/api/layouts", async (route) => {
      if (route.request().method() === "PUT" && refuse) await route.fulfill({ status: 500, body: "{}" });
      else await route.continue();
    });
    await done(page).click();
    await expect(page.getByRole("alert")).toContainText(/Couldn't save|refused/);
    await expect(done(page)).toBeVisible();
    await expect(page.locator('[data-widget="weather"]')).toHaveCount(0);
    refuse = false;
    await done(page).click();
    await expect(done(page)).toHaveCount(0);
    await reload(page);
    await expect(page.locator('[data-widget="weather"]')).toHaveCount(0);
  });
});

test.describe("accessibility, privacy, pictures", () => {
  for (const theme of ["dark", "light"] as const) {
    test(`axe finds nothing serious or critical in edit mode (${theme}), also with a card picked up`, async ({
      page,
    }) => {
      await openApp(page, { theme });
      await live(page);
      await startEditing(page);
      const check = async () => {
        const results = await new AxeBuilder({ page }).analyze();
        const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
        expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
      };
      await check();
      await handle(page, "System").focus();
      await page.keyboard.press("Enter");
      await check();
    });
  }

  for (const level of ["semi", "full"] as const) {
    test(`the privacy scan finds nothing in edit mode at ${level}`, async ({ page }) => {
      await openApp(page, { privacyAtLaunch: level });
      await live(page);
      await startEditing(page);
      await expectNoPrivateText(page, level);
      await handle(page, "Deadlines").focus();
      await page.keyboard.press("Enter");
      await page.keyboard.press("ArrowRight");
      await expectNoPrivateText(page, level);
      await expect(announcer(page)).not.toContainText(/\d{4,}/);
    });
  }

  for (const theme of ["dark", "light"] as const) {
    test(`screenshots: edit mode, and a card mid-drag with its placeholder (${theme})`, async ({ page }) => {
      await openApp(page, { theme });
      await live(page);
      await startEditing(page);
      await page.mouse.move(5, 5);
      await shot(page, `edit-${theme}`);
      const system = await box(page.locator('[data-widget="system"]'));
      const target = { x: system.x + 60, y: system.y + 40 };
      await dragTo(page, handle(page, "Weather"), target, false);
      await expect(page.locator(".react-grid-placeholder")).toBeVisible();
      await shot(page, `drag-${theme}`);
      await page.mouse.up();
      await expectNoOverlap(page);
    });
  }
});
