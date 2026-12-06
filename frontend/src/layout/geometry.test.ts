import { describe, expect, it } from "vitest";
import { overlaps, stackedPlacement, stackForNarrow, validateLayout } from "./geometry";
import type { LayoutItemV2 } from "./schema";

const item = (id: string, x: number, y: number, w: number, h: number): LayoutItemV2 => ({
  id,
  widget: "system",
  x,
  y,
  w,
  h,
});

describe("overlaps", () => {
  it("is true when two blocks share a cell", () => {
    expect(overlaps({ x: 0, y: 0, w: 4, h: 4 }, { x: 3, y: 3, w: 4, h: 4 })).toBe(true);
    expect(overlaps({ x: 0, y: 0, w: 12, h: 1 }, { x: 5, y: 0, w: 1, h: 1 })).toBe(true); // one inside the other
    expect(overlaps({ x: 2, y: 2, w: 1, h: 1 }, { x: 2, y: 2, w: 1, h: 1 })).toBe(true); // the same cell
  });

  it("is false for blocks that only touch, or are apart", () => {
    expect(overlaps({ x: 0, y: 0, w: 4, h: 4 }, { x: 4, y: 0, w: 4, h: 4 })).toBe(false); // side by side
    expect(overlaps({ x: 0, y: 0, w: 4, h: 4 }, { x: 0, y: 4, w: 4, h: 4 })).toBe(false); // one above the other
    expect(overlaps({ x: 0, y: 0, w: 2, h: 2 }, { x: 5, y: 5, w: 2, h: 2 })).toBe(false);
    expect(overlaps({ x: 0, y: 0, w: 4, h: 4 }, { x: 4, y: 4, w: 4, h: 4 })).toBe(false); // corner to corner
  });

  it("is symmetric", () => {
    const a = { x: 0, y: 0, w: 6, h: 2 };
    const b = { x: 5, y: 1, w: 3, h: 3 };
    expect(overlaps(a, b)).toBe(overlaps(b, a));
  });
});

describe("validateLayout", () => {
  it("accepts a layout that fits and has no overlaps, and an empty one", () => {
    expect(
      validateLayout({ items: [item("a", 0, 0, 6, 2), item("b", 6, 0, 6, 2), item("c", 0, 2, 12, 1)] }),
    ).toEqual([]);
    expect(validateLayout({ items: [] })).toEqual([]);
  });

  it("names two cards that overlap", () => {
    expect(validateLayout({ items: [item("a", 0, 0, 6, 2), item("b", 5, 1, 6, 2)] })).toEqual([
      "items 1 and 2 overlap",
    ]);
  });

  it("names a card outside the 12 columns", () => {
    expect(validateLayout({ items: [item("a", 8, 0, 6, 2)] })).toEqual(["item 1 is outside the 12 columns"]);
  });

  it("accepts a card that ends exactly at the 12th column", () => {
    expect(validateLayout({ items: [item("a", 6, 0, 6, 2)] })).toEqual([]);
  });

  it("names a negative position or an empty size", () => {
    const message = "item 1 has a negative position or an empty size";
    expect(validateLayout({ items: [item("a", -1, 0, 2, 2)] })).toContain(message);
    expect(validateLayout({ items: [item("a", 0, -1, 2, 2)] })).toContain(message);
    expect(validateLayout({ items: [item("a", 0, 0, 0, 2)] })).toContain(message);
    expect(validateLayout({ items: [item("a", 0, 0, 2, 0)] })).toContain(message);
  });

  it("names a position or size that is not a whole number", () => {
    const message = "item 1 has a position or size that is not a whole number";
    expect(validateLayout({ items: [item("a", 0.5, 0, 2, 2)] })).toContain(message);
    expect(validateLayout({ items: [item("a", 0, 0, 2, 1.5)] })).toContain(message);
  });

  it("names a repeated instance id", () => {
    expect(validateLayout({ items: [item("a", 0, 0, 6, 2), item("a", 6, 0, 6, 2)] })).toEqual([
      "item 2 repeats an id",
    ]);
  });

  it("puts no widget name or id in a message", () => {
    const secret = { ...item("secret-id", 0, 0, 6, 2), widget: "secret-widget" };
    const problems = validateLayout({ items: [secret, item("b", 3, 0, 6, 2)] });
    expect(problems.length).toBeGreaterThan(0);
    expect(problems.join(" ")).not.toMatch(/secret/);
  });
});

describe("stackForNarrow", () => {
  it("sorts by y, then x", () => {
    const items = [
      item("c", 6, 4, 6, 2),
      item("a", 0, 0, 6, 2),
      item("d", 0, 4, 6, 2),
      item("b", 6, 0, 6, 2),
    ];
    expect(stackForNarrow(items).map((i) => i.id)).toEqual(["a", "b", "d", "c"]);
  });

  it("keeps the layout's own order for two cards at the same spot, and does not change its input", () => {
    const items = [item("first", 0, 0, 6, 2), item("second", 0, 0, 6, 2)];
    const before = [...items];
    expect(stackForNarrow(items).map((i) => i.id)).toEqual(["first", "second"]);
    expect(items).toEqual(before);
  });

  it("handles no items", () => {
    expect(stackForNarrow([])).toEqual([]);
  });
});

describe("stackedPlacement", () => {
  const cards = [item("a", 0, 0, 5, 4), item("b", 5, 0, 3, 4), item("c", 8, 0, 4, 4), item("d", 0, 4, 12, 2)];

  it("one column: every card full width, in reading order, heights kept", () => {
    expect(stackedPlacement(cards, 1)).toEqual([
      { i: "a", x: 0, y: 0, w: 1, h: 4 },
      { i: "b", x: 0, y: 4, w: 1, h: 4 },
      { i: "c", x: 0, y: 8, w: 1, h: 4 },
      { i: "d", x: 0, y: 12, w: 1, h: 2 },
    ]);
  });

  it("two columns: a card of 6 or fewer takes one column, a wider one takes both", () => {
    const placed = stackedPlacement(
      [
        item("six", 0, 0, 6, 3),
        item("also-six", 6, 0, 6, 3),
        item("seven", 0, 3, 7, 2),
        item("small", 0, 5, 2, 2),
      ],
      2,
    );
    expect(placed).toEqual([
      { i: "six", x: 0, y: 0, w: 1, h: 3 },
      { i: "also-six", x: 1, y: 0, w: 1, h: 3 },
      { i: "seven", x: 0, y: 3, w: 2, h: 2 },
      { i: "small", x: 0, y: 5, w: 1, h: 2 },
    ]);
  });

  it("two columns: a card goes in the column that is free soonest, the left one on a tie", () => {
    const placed = stackedPlacement(
      [item("tall", 0, 0, 4, 6), item("b", 4, 0, 4, 2), item("c", 8, 0, 4, 2), item("d", 0, 2, 4, 2)],
      2,
    );
    expect(placed.map((p) => [p.i, p.x, p.y])).toEqual([
      ["tall", 0, 0],
      ["b", 1, 0],
      ["c", 1, 2],
      ["d", 1, 4],
    ]);
  });

  it("a full-width card starts below the taller column", () => {
    const placed = stackedPlacement(
      [item("a", 0, 0, 4, 3), item("b", 4, 0, 4, 1), item("wide", 0, 3, 12, 2)],
      2,
    );
    expect(placed[2]).toEqual({ i: "wide", x: 0, y: 3, w: 2, h: 2 });
  });

  it("never overlaps, whatever the layout", () => {
    const many = Array.from({ length: 12 }, (_, n) =>
      item(`c${String(n)}`, 0, n * 3, (n % 4) + 2, (n % 3) + 1),
    );
    for (const columns of [1, 2] as const) {
      const placed = stackedPlacement(many, columns);
      expect(placed).toHaveLength(many.length);
      for (const a of placed) {
        expect(a.x + a.w).toBeLessThanOrEqual(columns);
        for (const b of placed) if (a !== b) expect(overlaps(a, b)).toBe(false);
      }
    }
  });

  it("handles no items", () => {
    expect(stackedPlacement([], 2)).toEqual([]);
    expect(stackedPlacement([], 1)).toEqual([]);
  });
});
