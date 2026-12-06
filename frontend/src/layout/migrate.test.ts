import { describe, expect, it } from "vitest";
import { overlaps, validateLayout } from "./geometry";
import { migrateV1toV2, UNKNOWN_WIDGET_ROWS, type HeightLookup } from "./migrate";
import { layoutV2Schema, type LayoutV1 } from "./schema";

const HEIGHTS: Record<string, number> = { system: 4, weather: 4, markets: 4, deadlines: 6, log: 4, news: 1 };
const registry: HeightLookup = (id) => {
  const h = HEIGHTS[id];
  return h === undefined ? undefined : { defaultSize: { h } };
};

const v1 = (items: LayoutV1["items"]): LayoutV1 => ({
  id: "old",
  name: "Old",
  hint: "From stage 1",
  version: 1,
  items,
});

describe("migrateV1toV2", () => {
  it("places items left to right, wrapping at 12 columns, each row as tall as its tallest card", () => {
    const result = migrateV1toV2(
      v1([
        { widget: "system", w: 5 },
        { widget: "weather", w: 3 },
        { widget: "markets", w: 4 },
        { widget: "deadlines", w: 5 },
        { widget: "log", w: 12 },
        { widget: "news", w: 12 },
      ]),
      registry,
    );
    expect(result.items.map((i) => [i.widget, i.x, i.y, i.w, i.h])).toEqual([
      ["system", 0, 0, 5, 4],
      ["weather", 5, 0, 3, 4],
      ["markets", 8, 0, 4, 4],
      ["deadlines", 0, 4, 5, 6],
      ["log", 0, 10, 12, 4],
      ["news", 0, 14, 12, 1],
    ]);
  });

  it("a row is as tall as its tallest card, and the next row starts below it", () => {
    const result = migrateV1toV2(
      v1([
        { widget: "news", w: 6 },
        { widget: "deadlines", w: 6 },
        { widget: "system", w: 12 },
      ]),
      registry,
    );
    expect(result.items.map((i) => i.y)).toEqual([0, 0, 6]);
  });

  it("keeps the order and the spans, and the result has no overlaps and fits the 12 columns", () => {
    const widgets = Object.keys(HEIGHTS);
    const items = [5, 3, 4, 7, 5, 12, 2, 9, 3].map((w, n) => ({
      widget: widgets[n % widgets.length] ?? "system",
      w,
    }));
    const result = migrateV1toV2(v1(items), registry);
    expect(result.items.map((i) => i.widget)).toEqual(items.map((i) => i.widget));
    expect(result.items.map((i) => i.w)).toEqual(items.map((i) => i.w));
    expect(validateLayout(result)).toEqual([]);
    for (const a of result.items)
      for (const b of result.items) if (a !== b) expect(overlaps(a, b)).toBe(false);
  });

  it("an item with its own h keeps it; an unknown widget is 4 rows tall", () => {
    const result = migrateV1toV2(
      v1([
        { widget: "system", w: 6, h: 2 },
        { widget: "from-the-future", w: 6 },
      ]),
      registry,
    );
    expect(result.items.map((i) => i.h)).toEqual([2, UNKNOWN_WIDGET_ROWS]);
    expect(UNKNOWN_WIDGET_ROWS).toBe(4);
  });

  it("gives deterministic instance ids, counting each widget from 1, and is stable when run twice", () => {
    const input = v1([
      { widget: "system", w: 4 },
      { widget: "weather", w: 4 },
      { widget: "system", w: 4 },
      { widget: "system", w: 12 },
    ]);
    const first = migrateV1toV2(input, registry);
    expect(first.items.map((i) => i.id)).toEqual(["system-1", "weather-1", "system-2", "system-3"]);
    expect(migrateV1toV2(input, registry)).toEqual(first);
  });

  it("keeps the layout's id, name and hint, makes it version 2 with no builtin, and does not change its input", () => {
    const input = v1([{ widget: "system", w: 12 }]);
    const before = structuredClone(input);
    const result = migrateV1toV2(input, registry);
    expect([result.id, result.name, result.hint, result.version]).toEqual(["old", "Old", "From stage 1", 2]);
    expect("builtin" in result).toBe(false);
    expect(input).toEqual(before);
  });

  it("the result passes the version 2 schema", () => {
    const result = migrateV1toV2(
      v1([
        { widget: "system", w: 12 },
        { widget: "weather", w: 6 },
      ]),
      registry,
    );
    expect(layoutV2Schema.safeParse(result).success).toBe(true);
  });

  it("an empty layout stays empty", () => {
    expect(migrateV1toV2(v1([]), registry).items).toEqual([]);
  });
});
