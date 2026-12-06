import { moveElement, verticalCompactor, type LayoutItem as RglItem } from "react-grid-layout/core";
import { describe, expect, it } from "vitest";
import { validateLayout } from "../geometry";
import { OVERVIEW } from "../presets";
import type { LayoutItem } from "../schema";
import {
  bottomOf,
  firstFreeSpot,
  carryOf,
  layoutFor,
  moveStep,
  movedText,
  othersMoved,
  placeText,
  resizeStep,
  sameItems,
  settle,
  titleOf,
  widgetMin,
  type Carry,
  type MinOf,
} from "./moves";

const item = (id: string, widget: string, x: number, y: number, w: number, h: number): LayoutItem => ({
  id,
  widget,
  x,
  y,
  w,
  h,
});
const at = (items: readonly LayoutItem[], id: string) => {
  const found = items.find((i) => i.id === id);
  if (found === undefined) throw new Error(`no ${id}`);
  return found;
};
const cellsOf = (items: readonly LayoutItem[]) =>
  Object.fromEntries(items.map((i) => [i.id, [i.x, i.y, i.w, i.h]]));
const noMin: MinOf = () => ({ w: 1, h: 1 });
const OVER = OVERVIEW.items;

describe("the registry lookups", () => {
  it("knows each widget's minimum and title, and treats an unknown widget as one cell with its id as the title", () => {
    expect(widgetMin("system")).toEqual({ w: 3, h: 3 });
    expect(widgetMin("nope")).toEqual({ w: 1, h: 1 });
    expect(titleOf("system")).toBe("System");
    expect(titleOf("nope")).toBe("nope");
  });
});

describe("sameItems and bottomOf", () => {
  it("compares by id and cells, not by order", () => {
    const a = [item("a", "system", 0, 0, 3, 3), item("b", "weather", 3, 0, 3, 3)];
    expect(sameItems(a, [...a].reverse())).toBe(true);
    expect(sameItems(a, [item("a", "system", 0, 0, 3, 3)])).toBe(false);
    expect(sameItems(a, [a[0] as LayoutItem, item("b", "weather", 3, 1, 3, 3)])).toBe(false);
    expect(sameItems(a, [a[0] as LayoutItem, item("c", "weather", 3, 0, 3, 3)])).toBe(false);
    expect(sameItems(a, [a[0] as LayoutItem, item("b", "markets", 3, 0, 3, 3)])).toBe(false);
  });
  it("bottomOf is the last row any card covers", () => {
    expect(bottomOf(OVER)).toBe(18); // wi-c: the Git card made the Overview two rows taller
    expect(bottomOf([])).toBe(0);
  });
});

describe("settle", () => {
  it("floats cards up to close a gap and leaves a packed layout alone", () => {
    expect(sameItems(settle(OVER), OVER)).toBe(true);
    const gap = OVER.filter((i) => i.id !== "deadlines-1"); // wi-c: Hacker News now sits under Deadlines
    expect(at(settle(gap), "hn-1").y).toBe(4);
    expect(at(settle(gap), "log-1").y).toBe(10); // (held by the Git card)
  });
});

describe("layoutFor: the same calls the mouse makes", () => {
  it("dropping the news strip at the top pushes everything down by its height and nothing overlaps", () => {
    const next = layoutFor(OVER, "news-1", { x: 0, y: 0, w: 12, h: 2 });
    expect(at(next, "news-1").y).toBe(0);
    expect(at(next, "system-1").y).toBe(2);
    expect(at(next, "log-1").y).toBe(12);
    expect(validateLayout({ items: next })).toEqual([]);
  });

  it("is exactly what react-grid-layout's own functions give for the same drop (moveElement, then the compactor)", () => {
    const rgl = (items: readonly LayoutItem[]): RglItem[] =>
      items.map((i) => ({ i: i.id, x: i.x, y: i.y, w: i.w, h: i.h, minW: 1, minH: 1 }));
    for (const [id, x, y] of [
      ["weather-1", 0, 1],
      ["system-1", 4, 6],
      ["log-1", 0, 0],
      ["hn-1", 2, 9],
    ] as const) {
      const layout = rgl(OVER);
      const target = layout.find((l) => l.i === id) as RglItem;
      const mouse = verticalCompactor.compact(
        moveElement(layout, target, x, y, true, false, "vertical", 12, false),
        12,
      );
      const key = layoutFor(OVER, id, { x, y, w: at(OVER, id).w, h: at(OVER, id).h }, noMin);
      expect(cellsOf(key)).toEqual(Object.fromEntries(mouse.map((m) => [m.i, [m.x, m.y, m.w, m.h]])));
    }
  });

  it("a resize sets the size, pushes the cards below down and keeps the rest of each card", () => {
    const withSettings = OVER.map((i) => (i.id === "system-1" ? { ...i, settings: { a: 1 } } : i));
    const next = layoutFor(withSettings, "system-1", { x: 0, y: 0, w: 5, h: 6 });
    expect(at(next, "system-1")).toMatchObject({ h: 6, settings: { a: 1 } });
    expect(at(next, "deadlines-1").y).toBe(6);
    expect(validateLayout({ items: next })).toEqual([]);
  });

  it("a card that is not there changes nothing", () => {
    expect(layoutFor(OVER, "ghost", { x: 0, y: 0, w: 1, h: 1 })).toEqual(OVER);
  });
});

describe("moveStep (the arrow keys)", () => {
  const carry = (id: string, items: readonly LayoutItem[] = OVER): Carry => {
    const made = carryOf(items, id);
    if (made === null) throw new Error("no card");
    return made;
  };

  it("carryOf finds the card or nothing", () => {
    expect(carryOf(OVER, "system-1")?.pos).toEqual({ x: 0, y: 0, w: 5, h: 4 });
    expect(carryOf(OVER, "ghost")).toBeNull();
  });

  it("right and left move one cell and stop at the edges", () => {
    const c = carry("weather-1");
    const right = moveStep(c, OVER, "right");
    expect(right.moved).toBe(true);
    if (!right.moved) return;
    expect(right.carry.pos.x).toBe(6);
    expect(validateLayout({ items: right.items })).toEqual([]);
    const back = moveStep(right.carry, right.items, "left");
    expect(back.moved && sameItems(back.items, OVER)).toBe(true);

    const atLeft = moveStep(carry("system-1"), OVER, "left");
    expect(atLeft.moved).toBe(false);
    if (!atLeft.moved) expect(atLeft.reason).toContain("left edge");
    const atRight = moveStep(carry("markets-1"), OVER, "right");
    expect(atRight.moved).toBe(false);
    if (!atRight.moved) expect(atRight.reason).toContain("right edge");
  });

  it("up at the top is refused", () => {
    const result = moveStep(carry("system-1"), OVER, "up");
    expect(result).toMatchObject({ moved: false });
    if (!result.moved) expect(result.reason).toContain("top");
  });

  it("down is never absorbed: a card above another keeps looking until the layout really changes, and up undoes it", () => {
    const first = moveStep(carry("system-1"), OVER, "down");
    expect(first.moved).toBe(true);
    if (!first.moved) return;
    expect(first.items).not.toEqual(OVER);
    expect(validateLayout({ items: first.items })).toEqual([]);
    expect(first.carry.pos.y).toBeGreaterThan(1); // one cell was absorbed by compaction, so it travelled further
    const up = moveStep(first.carry, first.items, "up");
    expect(up.moved && sameItems(up.items, OVER)).toBe(true);
  });

  it("down at the bottom is refused", () => {
    expect(moveStep(carry("news-1"), OVER, "down")).toMatchObject({ moved: false });
  });

  it("the same position always gives the same layout, whatever path led there (computed from the layout at pick-up)", () => {
    let state: { carry: Carry; items: readonly LayoutItem[] } = { carry: carry("weather-1"), items: OVER };
    for (const direction of ["down", "left", "down", "right", "up"] as const) {
      const step = moveStep(state.carry, state.items, direction);
      if (step.moved) state = { carry: step.carry, items: step.items };
    }
    expect(cellsOf(layoutFor(OVER, "weather-1", state.carry.pos))).toEqual(cellsOf(state.items));
  });

  it("keeps a layout with no overlaps after every key", () => {
    let state: { carry: Carry; items: readonly LayoutItem[] } = { carry: carry("deadlines-1"), items: OVER };
    for (const direction of [
      "right",
      "right",
      "down",
      "up",
      "left",
      "up",
      "right",
      "down",
      "down",
    ] as const) {
      const step = moveStep(state.carry, state.items, direction);
      if (step.moved) state = { carry: step.carry, items: step.items };
      expect(validateLayout({ items: [...state.items] })).toEqual([]);
    }
  });
});

describe("resizeStep (Shift + arrows)", () => {
  const carry = (id: string): Carry => carryOf(OVER, id) as Carry;

  it("grows and shrinks by one cell, pushing the cards below down", () => {
    const grow = resizeStep(carry("system-1"), OVER, "down");
    expect(grow.moved).toBe(true);
    if (!grow.moved) return;
    expect(at(grow.items, "system-1").h).toBe(5);
    expect(at(grow.items, "deadlines-1").y).toBeGreaterThanOrEqual(5);
    const wider = resizeStep(grow.carry, grow.items, "right");
    expect(wider.moved && at(wider.items, "system-1").w).toBe(6);
    const shrink = resizeStep(carry("system-1"), OVER, "up");
    expect(shrink.moved && at(shrink.items, "system-1").h).toBe(3);
    const narrower = resizeStep(carry("system-1"), OVER, "left");
    expect(narrower.moved && at(narrower.items, "system-1").w).toBe(4);
  });

  it("stops at the widget's minimum size and at the 12 columns", () => {
    const min = resizeStep(carry("weather-1"), OVER, "left"); // weather: min 2 wide, 3 tall, 3 wide now
    expect(min.moved).toBe(true);
    if (!min.moved) return;
    const tooNarrow = resizeStep(min.carry, min.items, "left");
    expect(tooNarrow).toMatchObject({ moved: false });
    if (!tooNarrow.moved) expect(tooNarrow.reason).toBe("Already at the minimum width, 2");
    const low = resizeStep({ ...carry("weather-1"), pos: { x: 5, y: 0, w: 3, h: 3 } }, OVER, "up");
    expect(low).toMatchObject({ moved: false });
    if (!low.moved) expect(low.reason).toBe("Already at the minimum height, 3");
    const edge = resizeStep(carry("markets-1"), OVER, "right");
    expect(edge).toMatchObject({ moved: false });
    if (!edge.moved) expect(edge.reason).toBe("Already at the full width");
    const tall = resizeStep({ ...carry("system-1"), pos: { x: 0, y: 0, w: 5, h: 24 } }, OVER, "down");
    expect(tall).toMatchObject({ moved: false });
    if (!tall.moved) expect(tall.reason).toBe("Already at the maximum height");
  });

  it("a card of an unknown widget can shrink to one cell", () => {
    const items = [item("x-1", "mystery", 0, 0, 2, 2)];
    const c = carryOf(items, "x-1") as Carry;
    const down = resizeStep(c, items, "left", widgetMin);
    expect(down.moved && at(down.items, "x-1").w).toBe(1);
    // No current card at all: the guard falls back to one cell.
    expect(resizeStep(c, [], "left", widgetMin)).toMatchObject({ moved: true });
  });
});

describe("the sentences", () => {
  it("placeText counts columns and rows from 1", () => {
    expect(placeText({ x: 0, y: 2, w: 5, h: 4 })).toBe("Column 1, row 3, 5 wide, 4 tall");
  });

  it("othersMoved counts the other cards that changed cells", () => {
    const next = layoutFor(OVER, "news-1", { x: 0, y: 0, w: 12, h: 2 });
    expect(othersMoved(OVER, next, "news-1")).toBe(7); // wi-c: the Git card is one more
    expect(othersMoved(OVER, OVER, "news-1")).toBe(0);
  });

  it("movedText names the card, the place and how many others moved (singular and plural)", () => {
    const next = layoutFor(OVER, "news-1", { x: 0, y: 0, w: 12, h: 2 });
    expect(movedText("World news", "moved", OVER, next, "news-1")).toBe(
      "World news moved. Column 1, row 1, 12 wide, 2 tall. 7 other cards moved",
    );
    expect(movedText("World news", "resized", OVER, OVER, "news-1")).toBe(
      "World news resized. Column 1, row 17, 12 wide, 2 tall",
    );
    const one = OVER.map((i) =>
      i.id === "news-1" ? { ...i, y: 16 } : i.id === "log-1" ? { ...i, y: 11 } : i,
    );
    expect(movedText("World news", "moved", OVER, one, "news-1")).toContain("1 other card moved");
    expect(movedText("World news", "moved", OVER, OVER, "ghost")).toBe("World news moved");
  });
});

describe("firstFreeSpot", () => {
  it("an empty grid: the top-left corner", () => {
    expect(firstFreeSpot([], { w: 5, h: 4 })).toEqual({ x: 0, y: 0 });
  });

  it("a full first row: the row below it", () => {
    expect(firstFreeSpot([item("a", "system", 0, 0, 12, 2)], { w: 4, h: 3 })).toEqual({ x: 0, y: 2 });
  });

  it("a gap in the middle of a row: the first gap that fits, scanning rows top to bottom and columns left to right", () => {
    const items = [item("a", "system", 0, 0, 3, 4), item("b", "weather", 8, 0, 4, 4)];
    expect(firstFreeSpot(items, { w: 5, h: 4 })).toEqual({ x: 3, y: 0 });
    expect(firstFreeSpot(items, { w: 3, h: 2 })).toEqual({ x: 3, y: 0 });
  });

  it("a gap too narrow or too short is skipped", () => {
    const items = [
      item("a", "system", 0, 0, 3, 4),
      item("b", "weather", 5, 0, 7, 2),
      item("c", "hn", 5, 2, 7, 2),
    ];
    // two free columns between a and b: a 3-wide card does not fit, so it goes below everything
    expect(firstFreeSpot(items, { w: 3, h: 2 })).toEqual({ x: 0, y: 4 });
    // a 2-wide, 4-tall card fits the gap
    expect(firstFreeSpot(items, { w: 2, h: 4 })).toEqual({ x: 3, y: 0 });
  });

  it("wider than every gap: at the bottom, in column 1", () => {
    const items = [item("a", "system", 0, 0, 6, 3), item("b", "weather", 8, 1, 4, 5)];
    expect(firstFreeSpot(items, { w: 12, h: 2 })).toEqual({ x: 0, y: 6 });
  });

  it("a card wider than the grid is clamped to 12 columns", () => {
    expect(firstFreeSpot([item("a", "system", 0, 0, 1, 1)], { w: 20, h: 1 })).toEqual({ x: 0, y: 1 });
  });

  it("never overlaps anything (every size against the Overview preset)", () => {
    for (let w = 1; w <= 12; w += 1)
      for (let h = 1; h <= 5; h += 1) {
        const spot = firstFreeSpot(OVERVIEW.items, { w, h });
        const next = [...OVERVIEW.items, item("new", "x", spot.x, spot.y, w, h)];
        expect(validateLayout({ items: next })).toEqual([]);
      }
  });
});
