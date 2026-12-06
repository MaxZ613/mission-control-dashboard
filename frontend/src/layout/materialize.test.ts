import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import { marketsSettingsSchema, weatherSettingsSchema } from "@/api/schemas";
import { WIDGET_SETTINGS_KEY } from "@/api/widgetSettings";
import {
  materializeItem,
  materializeLayout,
  materializeState,
  typeLevelSettings,
  type SettingsLookup,
} from "./materialize";
import { PRESETS } from "./presets";
import type { Layout, LayoutItem } from "./schema";

const TYPE = {
  markets: { symbols: ["AAPL", "MSFT"] },
  weather: { location: { name: "Paris", latitude: 48.85, longitude: 2.35, station: "LFPG" } },
};
const lookup: SettingsLookup = (widget) =>
  widget === "markets"
    ? { settings: { schema: marketsSettingsSchema } }
    : widget === "weather"
      ? { settings: { schema: weatherSettingsSchema } }
      : widget === "news"
        ? {}
        : undefined;

const item = (id: string, widget: string, settings?: Record<string, unknown>): LayoutItem => ({
  id,
  widget,
  x: 0,
  y: 0,
  w: 3,
  h: 3,
  ...(settings === undefined ? {} : { settings }),
});
const mine = (...items: LayoutItem[]): Layout => ({ id: "mine", name: "Mine", hint: "", version: 2, items });

describe("typeLevelSettings", () => {
  it("reads the cached settings, and is undefined until they loaded", () => {
    const client = new QueryClient();
    expect(typeLevelSettings(client)).toBeUndefined();
    client.setQueryData(WIDGET_SETTINGS_KEY, { settings: TYPE, defaults: {} });
    expect(typeLevelSettings(client)).toEqual(TYPE);
  });
});

describe("materializeItem: a card without settings takes the type-level ones", () => {
  it("writes the type-level value into a Markets and a Weather card", () => {
    expect(materializeItem(item("m", "markets"), TYPE, lookup).settings).toEqual({
      symbols: ["AAPL", "MSFT"],
    });
    expect(materializeItem(item("w", "weather"), TYPE, lookup).settings).toEqual(TYPE.weather);
  });

  it("leaves a card that has settings, a widget without a settings spec and an unknown widget alone (same object)", () => {
    const own = item("m", "markets", { symbols: ["X"] });
    const news = item("n", "news");
    const unknown = item("u", "mystery");
    expect(materializeItem(own, TYPE, lookup)).toBe(own);
    expect(materializeItem(news, TYPE, lookup)).toBe(news);
    expect(materializeItem(unknown, TYPE, lookup)).toBe(unknown);
  });

  it("leaves a card alone when the type-level value is missing or does not pass the schema", () => {
    const card = item("m", "markets");
    expect(materializeItem(card, {}, lookup)).toBe(card);
    expect(materializeItem(card, { markets: { symbols: [] } }, lookup)).toBe(card);
  });

  it("copies the value, so a later change of the cache cannot reach the card", () => {
    const typeLevel = { markets: { symbols: ["AAPL"] } };
    const done = materializeItem(item("m", "markets"), typeLevel, lookup);
    typeLevel.markets.symbols.push("X");
    expect(done.settings).toEqual({ symbols: ["AAPL"] });
  });
});

describe("materializeLayout", () => {
  it("returns the same layout when there is nothing to write or the settings have not loaded", () => {
    const layout = mine(item("m", "markets", { symbols: ["X"] }), item("n", "news"));
    expect(materializeLayout(layout, TYPE, lookup)).toBe(layout);
    expect(
      materializeLayout(mine(item("m", "markets")), undefined, lookup).items[0]?.settings,
    ).toBeUndefined();
  });

  it("returns a new layout with only the changed cards new", () => {
    const own = item("m1", "markets", { symbols: ["X"] });
    const layout = mine(own, item("m2", "markets"));
    const done = materializeLayout(layout, TYPE, lookup);
    expect(done).not.toBe(layout);
    expect(done.items[0]).toBe(own);
    expect(done.items[1]?.settings).toEqual({ symbols: ["AAPL", "MSFT"] });
  });
});

describe("materializeState: only layouts that are saved, and only when a save happens", () => {
  const overview = PRESETS[0] as Layout;

  it("writes into your layouts", () => {
    const state = { layouts: [...PRESETS, mine(item("m", "markets"))], activeId: "mine" };
    const done = materializeState(state, TYPE, lookup);
    expect(done.layouts.at(-1)?.items[0]?.settings).toEqual({ symbols: ["AAPL", "MSFT"] });
  });

  it("leaves a preset that equals its built-in alone: it is not saved, so nothing is written for it", () => {
    const state = { layouts: [...PRESETS], activeId: "overview" };
    const done = materializeState(state, TYPE, lookup);
    expect(done).toBe(state);
    expect(done.layouts[0]).toBe(overview);
    expect(done.layouts[0]?.items.some((i) => i.settings !== undefined)).toBe(false);
  });

  it("writes into a preset once it is edited (it is saved then)", () => {
    const edited: Layout = { ...overview, items: overview.items.slice(0, -1) };
    const done = materializeState({ layouts: [edited, ...PRESETS.slice(1)], activeId: "overview" }, TYPE);
    const markets = done.layouts[0]?.items.filter((i) => i.widget === "markets") ?? [];
    expect(markets.length).toBeGreaterThan(0);
    expect(markets.every((i) => i.settings !== undefined)).toBe(true);
  });

  it("is the identity until the type-level settings have loaded", () => {
    const state = { layouts: [...PRESETS, mine(item("m", "markets"))], activeId: "mine" };
    expect(materializeState(state, undefined, lookup)).toBe(state);
  });
});
