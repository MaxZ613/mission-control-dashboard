import { describe, expect, it } from "vitest";
import { locationKey } from "@/lib/locationKey";
import {
  cardPlaceKey,
  cardSymbols,
  limitMessage,
  MAX_FINANCE_SYMBOLS,
  MAX_WEATHER_LOCATIONS,
  toTypeLevel,
  type TypeLevel,
} from "./limits";
import { PRESETS } from "./presets";
import type { Layout, LayoutItem } from "./schema";

const TYPE: TypeLevel = { markets: ["VOO", "SCHD"], weather: { latitude: 42.37, longitude: -71.11 } };

const card = (id: string, widget: string, settings?: Record<string, unknown>): LayoutItem => ({
  id,
  widget,
  x: 0,
  y: 0,
  w: 4,
  h: 4,
  ...(settings === undefined ? {} : { settings }),
});
const layout = (id: string, items: LayoutItem[]): Layout => ({ id, name: id, hint: "", version: 2, items });
const symbols = (...list: string[]) => ({ symbols: list });
const place = (n: number) => ({ location: { name: `P${String(n)}`, latitude: 10 + 5 * n, longitude: 20 } });
const names = (from: number, count: number) =>
  Array.from({ length: count }, (_, n) => `S${String(from + n)}`);

describe("cardSymbols / cardPlaceKey", () => {
  it("a card with its own valid settings follows them", () => {
    expect(cardSymbols(card("m", "markets", symbols("AAPL")), TYPE)).toEqual(["AAPL"]);
    expect(cardPlaceKey(card("w", "weather", place(1)), TYPE)).toBe(locationKey(15, 20));
  });

  it("a card without settings, or with unreadable ones, follows the type-level default", () => {
    expect(cardSymbols(card("m", "markets"), TYPE)).toEqual(["VOO", "SCHD"]);
    expect(cardSymbols(card("m", "markets", { symbols: [] }), TYPE)).toEqual(["VOO", "SCHD"]);
    expect(cardPlaceKey(card("w", "weather"), TYPE)).toBe("4237_-7111");
    expect(cardPlaceKey(card("w", "weather", { location: 5 }), TYPE)).toBe("4237_-7111");
  });

  it("a weather card has no place when neither it nor the default has one", () => {
    expect(cardPlaceKey(card("w", "weather"), { markets: [], weather: null })).toBeNull();
  });
});

describe("toTypeLevel", () => {
  it("reads the type-level settings by widget id, leaving out what cannot be read", () => {
    const location = { name: "X", latitude: 1, longitude: 2, station: null };
    expect(toTypeLevel({ markets: symbols("A"), weather: { location } })).toEqual({
      markets: ["A"],
      weather: location,
    });
    expect(toTypeLevel({ markets: "no", weather: 3 })).toEqual({ markets: [], weather: null });
    expect(toTypeLevel(undefined)).toEqual({ markets: [], weather: null });
  });
});

describe("limitMessage: the caps (16 symbols, 4 places) across all cards", () => {
  it("lets a change through that stays within the cap", () => {
    const layouts = [
      layout("a", [card("m1", "markets", symbols(...names(0, 8))), card("m2", "markets", symbols("S0"))]),
    ];
    expect(limitMessage(layouts, "a", "m2", "markets", symbols(...names(8, 8)), TYPE)).toBeNull();
  });

  it("refuses a change that would pass 16 different symbols, naming the cap and the total", () => {
    const layouts = [
      layout("a", [
        card("m1", "markets", symbols(...names(0, 8))),
        card("m2", "markets", symbols(...names(8, 8))),
        card("m3", "markets", symbols("S0")),
      ]),
    ];
    const message = limitMessage(layouts, "a", "m3", "markets", symbols("EXTRA"), TYPE);
    expect(message).toMatch(/at most 16 different symbols/);
    expect(message).toMatch(/would make 17/);
    expect(MAX_FINANCE_SYMBOLS).toBe(16);
  });

  it("counts a symbol that is on several cards once", () => {
    const layouts = [
      layout("a", [
        card("m1", "markets", symbols(...names(0, 8))),
        card("m2", "markets", symbols(...names(8, 8))),
        card("m3", "markets", symbols("S0")),
      ]),
    ];
    expect(limitMessage(layouts, "a", "m3", "markets", symbols("S1", "S9"), TYPE)).toBeNull();
  });

  it("counts the cards of every saved layout, not only the one shown", () => {
    const layouts = [
      layout("a", [card("m1", "markets", symbols(...names(0, 8)))]),
      layout("b", [card("m2", "markets", symbols(...names(8, 8)))]),
      layout("c", [card("m3", "markets", symbols("S0"))]),
    ];
    expect(limitMessage(layouts, "c", "m3", "markets", symbols("EXTRA"), TYPE)).toMatch(/would make 17/);
  });

  it("does not count the cards of a preset that is not saved (the backend does not hold them)", () => {
    const [overview] = PRESETS;
    if (overview === undefined) throw new Error("no preset");
    const pristine: Layout = {
      ...overview,
      items: overview.items.map((i) =>
        i.widget === "markets" ? { ...i, settings: symbols(...names(0, 8)) } : i,
      ),
    };
    // A preset with settings differs from its built-in, so it counts; the unchanged presets do not.
    const mine = layout("mine", [
      card("m1", "markets", symbols(...names(8, 8))),
      card("m2", "markets", symbols("S0")),
    ]);
    expect(limitMessage([pristine, mine], "mine", "m2", "markets", symbols("EXTRA"), TYPE)).toMatch(
      /would make 17/,
    );
    expect(limitMessage([...PRESETS, mine], "mine", "m2", "markets", symbols("EXTRA"), TYPE)).toBeNull();
  });

  it("counts the layout the card is in even when it is a preset that is not saved yet (the change saves it)", () => {
    const focus = PRESETS.find((p) => p.id === "markets");
    const markets = focus?.items.find((i) => i.widget === "markets");
    if (focus === undefined || markets === undefined) throw new Error("no markets card");
    expect(
      limitMessage([...PRESETS], "markets", markets.id, "markets", symbols(...names(0, 8)), TYPE),
    ).toBeNull();
  });

  it("a card without settings counts as the type-level default symbols", () => {
    const layouts = [
      layout("a", [
        card("m1", "markets", symbols(...names(0, 8))),
        card("m2", "markets", symbols(...names(9, 6))),
        card("m3", "markets"),
      ]),
    ];
    expect(limitMessage(layouts, "a", "m2", "markets", symbols(...names(8, 7)), TYPE)).toMatch(
      /would make 17/,
    );
  });

  it("refuses a fifth place and allows a place another card already shows", () => {
    const layouts = [
      layout("a", [
        ...[1, 2, 3, 4].map((n) => card(`w${String(n)}`, "weather", place(n))),
        card("w5", "weather", place(1)),
      ]),
    ];
    expect(limitMessage(layouts, "a", "w5", "weather", place(1), TYPE)).toBeNull();
    expect(limitMessage(layouts, "a", "w5", "weather", place(5), TYPE)).toMatch(/at most 4 different places/);
    expect(MAX_WEATHER_LOCATIONS).toBe(4);
  });

  it("a card with no place of its own counts as the default place", () => {
    const layouts = [
      layout("a", [
        ...[1, 2, 3].map((n) => card(`w${String(n)}`, "weather", place(n))),
        card("w4", "weather"),
      ]),
    ];
    expect(limitMessage(layouts, "a", "w1", "weather", place(9), TYPE)).toBeNull();
    const more = [layout("b", [card("w5", "weather", place(1))])];
    expect(limitMessage([...layouts, ...more], "b", "w5", "weather", place(9), TYPE)).toMatch(/would make 5/);
  });

  it("says nothing for a widget without a limit, an unknown layout or an unknown card", () => {
    const layouts = [layout("a", [card("n1", "news")])];
    expect(limitMessage(layouts, "a", "n1", "news", { x: 1 }, TYPE)).toBeNull();
    expect(limitMessage(layouts, "nope", "n1", "markets", symbols("A"), TYPE)).toBeNull();
  });

  it("never refuses a change that adds nothing, so a dashboard already over a cap can be brought down card by card", () => {
    const layouts = [
      layout("a", [
        card("m1", "markets", symbols(...names(0, 8))),
        card("m2", "markets", symbols(...names(8, 8))),
        card("m3", "markets", symbols("X1", "X2", "X3", "X4")),
      ]),
    ];
    expect(limitMessage(layouts, "a", "m3", "markets", symbols("X1", "X2"), TYPE)).toBeNull(); // 20 -> 18: still over, but fewer
    expect(limitMessage(layouts, "a", "m3", "markets", symbols("X1", "X2", "X3", "X4", "X5"), TYPE)).toMatch(
      /at most 16/,
    );
    const places = [1, 2, 3, 4, 5].map((n) => card(`w${String(n)}`, "weather", place(n)));
    expect(limitMessage([layout("b", places)], "b", "w5", "weather", place(1), TYPE)).toBeNull();
  });
});
