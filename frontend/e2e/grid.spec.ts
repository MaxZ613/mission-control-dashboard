import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { connectionPill, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// Stage 2, G1: the read-only grid. Every preset lays out without overlapping cards and without a sideways scroll at
// 1440, 1100 (the layout's own positions), 900 (two columns) and 600 px (one column); the row unit follows the density;
// a card's content fits its default height; there are no handles; nothing glides on the first paint.
const PRESETS = [
  { id: "overview", cards: 8 }, // W0: GCP usage removed; W2 (wi-c): git card added
  { id: "focus", cards: 4 }, // wi-e: Stage progress joined Focus; wi-d: Build and test health
  { id: "markets", cards: 3 },
] as const;
const WIDTHS = [1440, 1100, 900, 600] as const;
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");

interface Rect {
  widget: string;
  left: number;
  top: number;
  right: number;
  bottom: number;
}

async function cardRects(page: Page): Promise<Rect[]> {
  return page.evaluate(() =>
    [...document.querySelectorAll<HTMLElement>("[data-widget]")].map((cell) => {
      const box = cell.getBoundingClientRect();
      return {
        widget: cell.dataset["widget"] ?? "",
        left: box.left,
        top: box.top + window.scrollY,
        right: box.right,
        bottom: box.bottom + window.scrollY,
      };
    }),
  );
}

for (const preset of PRESETS) {
  for (const width of WIDTHS) {
    test(`${preset.id} at ${String(width)}: no overlapping cards, nothing outside the grid, no horizontal scroll`, async ({
      page,
    }) => {
      await openApp(page, { layout: preset.id, viewport: { width, height: 900 } });
      await live(page);
      const rects = await cardRects(page);
      expect(rects).toHaveLength(preset.cards);
      const grid = await page.evaluate(() => {
        const box = document.querySelector("[data-widget]")?.parentElement?.getBoundingClientRect();
        return { left: box?.left ?? 0, right: box?.right ?? 0 };
      });
      for (const a of rects) {
        expect(a.right - a.left, `${a.widget} has a width`).toBeGreaterThan(50);
        expect(a.bottom - a.top, `${a.widget} has a height`).toBeGreaterThan(50);
        expect(a.left, `${a.widget} left of the grid`).toBeGreaterThanOrEqual(grid.left - 0.5);
        expect(a.right, `${a.widget} right of the grid`).toBeLessThanOrEqual(grid.right + 0.5);
        for (const b of rects) {
          if (a === b) continue;
          const apart =
            a.right <= b.left + 0.5 ||
            b.right <= a.left + 0.5 ||
            a.bottom <= b.top + 0.5 ||
            b.bottom <= a.top + 0.5;
          expect(apart, `${a.widget} and ${b.widget} overlap`).toBe(true);
        }
      }
      const scroll = await page.evaluate(() => ({
        page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        body: document.body.scrollWidth - document.documentElement.clientWidth,
      }));
      expect(scroll.page).toBeLessThanOrEqual(0);
      expect(scroll.body).toBeLessThanOrEqual(0);
    });
  }
}

test("from 1100 px the cards sit where the preset puts them: system, weather and markets share the top row", async ({
  page,
}) => {
  await openApp(page, { viewport: { width: 1440, height: 900 } });
  await live(page);
  const rects = await cardRects(page);
  const by = (widget: string) => rects.find((r) => r.widget === widget) as Rect;
  expect(by("system").top).toBeCloseTo(by("weather").top, 0);
  expect(by("weather").top).toBeCloseTo(by("markets").top, 0);
  expect(by("system").left).toBeLessThan(by("weather").left);
  expect(by("weather").left).toBeLessThan(by("markets").left);
  // the second row starts below the first and the three cards of a row end at the same height (no ragged bottoms)
  expect(by("deadlines").top).toBeGreaterThan(by("system").bottom);
  expect(by("system").bottom).toBeCloseTo(by("markets").bottom, 0);
  expect(by("deadlines").top).toBeCloseTo(by("git").top, 0); // wi-c: deadlines and git share the second row
  expect(by("deadlines").bottom).toBeCloseTo(by("git").bottom, 0);
  expect(by("hn").bottom).toBeCloseTo(by("log").bottom, 0);
  expect(by("log").top).toBeGreaterThan(by("deadlines").bottom);
  expect(by("news").top).toBeGreaterThan(by("log").bottom);
});

test("below 1100 px the cards stack in reading order: two columns at 900, one at 600", async ({ page }) => {
  await openApp(page, { viewport: { width: 900, height: 900 } });
  await live(page);
  const two = await cardRects(page);
  const order = [...two].sort((a, b) => a.top - b.top || a.left - b.left).map((r) => r.widget);
  expect(order).toEqual(["system", "weather", "markets", "deadlines", "git", "hn", "log", "news"]);
  expect(new Set(two.map((r) => Math.round(r.left))).size).toBe(2); // two columns
  const full = two.find((r) => r.widget === "log") as Rect;
  const half = two.find((r) => r.widget === "system") as Rect;
  expect(full.right - full.left).toBeGreaterThan((half.right - half.left) * 1.9); // a card wider than 6 takes both

  await page.setViewportSize({ width: 600, height: 900 });
  await expect.poll(async () => new Set((await cardRects(page)).map((r) => Math.round(r.left))).size).toBe(1);
  const one = await cardRects(page);
  expect(new Set(one.map((r) => Math.round(r.right - r.left))).size).toBe(1);
});

test("the density switch changes the card heights: 4 rows are 380 px comfortable and 298 px compact", async ({
  page,
}) => {
  const heightOf = async (widget: string) =>
    Math.round(
      (await cardRects(page)).filter((r) => r.widget === widget).map((r) => r.bottom - r.top)[0] ?? 0,
    );
  await openApp(page, { density: "comfortable" });
  await live(page);
  const comfortable = {
    system: await heightOf("system"),
    deadlines: await heightOf("deadlines"),
    news: await heightOf("news"),
  };
  expect(comfortable).toEqual({ system: 380, deadlines: 580, news: 180 }); // 4, 6 and 2 rows of 80 px with 20 px gaps
  await openApp(page, { density: "compact" });
  await live(page);
  const compact = {
    system: await heightOf("system"),
    deadlines: await heightOf("deadlines"),
    news: await heightOf("news"),
  };
  expect(compact).toEqual({ system: 298, deadlines: 454, news: 142 }); // rows of 64 px with 14 px gaps
});

for (const density of ["comfortable", "compact"] as const) {
  test(`at the default sizes every card's content fits its card (overview, ${density})`, async ({ page }) => {
    await openApp(page, { density });
    await live(page);
    await page.waitForTimeout(400); // the charts finish their first draw
    const clipped = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>("[data-widget]")].flatMap((cell) => {
        const body = cell.querySelector<HTMLElement>("[data-card-body]");
        const widget = cell.dataset["widget"] ?? "";
        if (body === null) return [`${widget}: no body`];
        return body.scrollHeight > body.clientHeight + 1
          ? [`${widget}: ${String(body.scrollHeight)} > ${String(body.clientHeight)}`]
          : [];
      }),
    );
    // G6 tuned the Overview to the comfortable density (6 rows for Deadlines and Hacker News). At compact the demo's six
    // deadlines (474 px of rows in a 401 px body) scroll inside their card, by design (the body scrolls, the header stays);
    // everything else must still fit.
    const allowed = density === "compact" ? ["deadlines"] : [];
    expect(clipped.filter((line) => !allowed.some((widget) => line.startsWith(`${widget}:`)))).toEqual([]);
  });
}

test("the header stays put while a card's body scrolls", async ({ page }) => {
  await openApp(page, { density: "compact", viewport: { width: 1440, height: 900 } });
  await live(page);
  // shrink one card's body artificially: the Panel keeps its header and the body scrolls inside
  const result = await page.evaluate(() => {
    const cell = document.querySelector<HTMLElement>('[data-widget="deadlines"]');
    const body = cell?.querySelector<HTMLElement>("[data-card-body]");
    const heading = cell?.querySelector<HTMLElement>("h2");
    if (!cell || !body || !heading) return null;
    cell.style.transition = "none";
    cell.style.height = "200px";
    const before = heading.getBoundingClientRect().top;
    body.scrollTop = 50;
    return {
      scrolls: body.scrollHeight > body.clientHeight,
      top: heading.getBoundingClientRect().top - before,
      y: getComputedStyle(body).overflowY,
    };
  });
  expect(result).toEqual({ scrolls: true, top: 0, y: "auto" });
});

test("a read-only grid shows no resize handle and does not drag", async ({ page }) => {
  await openApp(page);
  await live(page);
  await expect(page.locator(".react-resizable-handle").first()).toBeHidden();
  expect(await page.locator("[data-widget] .react-draggable").count()).toBe(0);
  const system = page.locator('[data-widget="system"]');
  const before = await system.boundingBox();
  const box = before ?? { x: 0, y: 0, width: 0, height: 0 };
  await page.mouse.move(box.x + box.width / 2, box.y + 10);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width / 2 + 200, box.y + 250, { steps: 6 });
  await page.mouse.up();
  const after = await system.boundingBox();
  expect(after).toEqual(before);
});

test("nothing glides on the first paint: every card is at its final place from the first frame it exists", async ({
  page,
}) => {
  await page.addInitScript(() => {
    const seen = new Map<string, Set<string>>();
    (window as unknown as { __seen: Map<string, Set<string>> }).__seen = seen;
    const sample = () => {
      for (const cell of document.querySelectorAll<HTMLElement>("[data-widget]")) {
        const box = cell.getBoundingClientRect();
        const origin = (cell.parentElement as HTMLElement).getBoundingClientRect(); // the page above may shift by a pixel: measure inside the grid
        const key = cell.dataset["widget"] ?? "";
        const set = seen.get(key) ?? new Set<string>();
        set.add(
          [box.left - origin.left, box.top - origin.top, box.width, box.height]
            .map((n) => n.toFixed(1))
            .join(","),
        );
        seen.set(key, set);
      }
      requestAnimationFrame(sample);
    };
    requestAnimationFrame(sample);
  });
  await page.setViewportSize({ width: 1440, height: 980 });
  await page.goto("/");
  await live(page);
  await page.waitForTimeout(1200);
  const places = await page.evaluate(() =>
    [...(window as unknown as { __seen: Map<string, Set<string>> }).__seen.entries()].map(
      ([widget, set]) => [widget, [...set]] as const,
    ),
  );
  expect(places.length).toBe(8);
  for (const [widget, seen] of places)
    expect(seen, `${widget} moved or resized after it appeared`).toHaveLength(1);
});

test("a later change glides, and prefers-reduced-motion turns the glide off", async ({ page }) => {
  const duration = () =>
    page.evaluate(
      () => getComputedStyle(document.querySelector('[data-widget="system"]') as Element).transitionDuration,
    );
  await openApp(page);
  await live(page);
  await expect.poll(duration).toBe("0.34s");
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect.poll(async () => Number.parseFloat(await duration())).toBeLessThan(0.01);
});

// The screenshots of this step (SHOTS_TO_DOCS=1): next to stage 1's names in docs/briefs/stage-1-shots.
const SHOTS = shotsDir("fe2-g01");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage: true });

for (const preset of PRESETS) {
  for (const theme of ["dark", "light"] as const) {
    test(`shot: ${preset.id} at 1440 (${theme})`, async ({ page }) => {
      await openApp(page, { theme, layout: preset.id });
      await live(page);
      await shot(page, `${preset.id}-1440-${theme}`);
    });
  }
  for (const width of [900, 600]) {
    test(`shot: ${preset.id} at ${String(width)} (dark)`, async ({ page }) => {
      await openApp(page, { layout: preset.id, viewport: { width, height: 900 } });
      await live(page);
      await shot(page, `${preset.id}-${String(width)}-dark`);
    });
  }
}

test("shot: overview at 1440, compact (dark)", async ({ page }) => {
  await openApp(page, { density: "compact" });
  await live(page);
  await shot(page, "overview-1440-compact-dark");
});
