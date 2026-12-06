import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it } from "vitest";
import { ApiError } from "@/api/client";
import { WIDGET_SETTINGS_KEY } from "@/api/widgetSettings";
import { createLayoutActions, useLayoutNotice, type Saver } from "./actions";
import { LAYOUTS_KEY } from "./api";
import { PRESETS } from "./presets";
import type { Layout, LayoutItem, LayoutsDocument } from "./schema";
import { createLayoutStore } from "./store";

const memory = () => ({ getItem: () => null, setItem: () => undefined, removeItem: () => undefined });
const TYPE = {
  markets: { symbols: ["AAPL", "MSFT"] },
  weather: { location: { name: "Paris", latitude: 48.85, longitude: 2.35, station: "LFPG" } },
};

interface Sent {
  document: LayoutsDocument;
  resolve: () => void;
  reject: (error: unknown) => void;
}

function setup(options: { typeLevel?: boolean } = {}) {
  const store = createLayoutStore(memory());
  const client = new QueryClient();
  client.setQueryData(LAYOUTS_KEY, { version: 2, active: null, layouts: [] });
  if (options.typeLevel !== false) client.setQueryData(WIDGET_SETTINGS_KEY, { settings: TYPE, defaults: {} });
  const sent: Sent[] = [];
  const save: Saver = (_client, document) =>
    new Promise<LayoutsDocument>((resolve, reject) => {
      sent.push({
        document,
        resolve: () => {
          resolve(document);
        },
        reject,
      });
    });
  return { store, client, sent, actions: createLayoutActions(client, store, save) };
}

const mineLayout = (items: LayoutItem[]): Layout => ({
  id: "mine",
  name: "Mine",
  hint: "",
  version: 2,
  items,
});
const card = (id: string, widget: string, settings?: Record<string, unknown>): LayoutItem => ({
  id,
  widget,
  x: 0,
  y: 0,
  w: 3,
  h: 3,
  ...(settings === undefined ? {} : { settings }),
});
const itemsOf = (document: LayoutsDocument, id: string): LayoutItem[] =>
  (document.layouts as Layout[]).find((layout) => layout.id === id)?.items ?? [];

beforeEach(() => {
  useLayoutNotice.setState({ error: null });
});

describe("the stage 1 migration: settings are written only when the user saves", () => {
  it("loading the layouts writes nothing and changes no card (cards without settings keep following the type-level ones)", () => {
    const { store, sent } = setup();
    store.getState().applyDocument({
      version: 2,
      active: null,
      layouts: [
        {
          id: "mine",
          name: "Mine",
          hint: "",
          items: [card("m1", "markets"), { ...card("w1", "weather"), y: 3 }],
        },
      ],
    });
    const items = store.getState().layouts.find((layout) => layout.id === "mine")?.items ?? [];
    expect(items.every((item) => item.settings === undefined)).toBe(true);
    expect(sent).toEqual([]);
  });

  it("the next save writes the type-level settings into every card of the saved layouts, in the store and in the PUT", async () => {
    const { store, sent, actions } = setup();
    store.setState({
      layouts: [...PRESETS, mineLayout([card("m1", "markets"), card("w1", "weather"), card("n1", "news")])],
    });
    actions.rename("mine", "Renamed");
    expect(sent).toHaveLength(1);
    const wire = itemsOf(sent[0]?.document as LayoutsDocument, "mine");
    expect(wire.map((item) => item.settings)).toEqual([TYPE.markets, TYPE.weather, undefined]);
    expect(
      store
        .getState()
        .layouts.find((l) => l.id === "mine")
        ?.items.map((i) => i.settings),
    ).toEqual([TYPE.markets, TYPE.weather, undefined]);
    sent[0]?.resolve();
    await actions.settled();
  });

  it("a card that has its own settings keeps them", () => {
    const { store, sent, actions } = setup();
    store.setState({ layouts: [...PRESETS, mineLayout([card("m1", "markets", { symbols: ["X"] })])] });
    actions.rename("mine", "Renamed");
    expect(itemsOf(sent[0]?.document as LayoutsDocument, "mine")[0]?.settings).toEqual({ symbols: ["X"] });
  });

  it("presets that are not edited are not written, and so get no settings", () => {
    const { store, sent, actions } = setup();
    actions.create("Mine");
    expect(sent).toHaveLength(1);
    expect((sent[0]?.document.layouts as Layout[]).map((layout) => layout.id)).toEqual(["mine"]);
    expect(
      store
        .getState()
        .layouts.slice(0, 3)
        .every((l) => l.items.every((i) => i.settings === undefined)),
    ).toBe(true);
  });

  it("a copy of a layout is saved with its cards' settings written in (a copy made from presets too)", () => {
    const { sent, actions } = setup();
    actions.create("Mine", "overview");
    const items = itemsOf(sent[0]?.document as LayoutsDocument, "mine");
    const markets = items.filter((item) => item.widget === "markets");
    expect(markets.length).toBeGreaterThan(0);
    expect(markets.every((item) => item.settings !== undefined)).toBe(true);
  });

  it("switching the active layout is not a layout change: it writes no settings", () => {
    const { store, sent, actions } = setup();
    store.setState({ layouts: [...PRESETS, mineLayout([card("m1", "markets")])] });
    actions.activate("mine");
    expect(sent).toHaveLength(1);
    expect(itemsOf(sent[0]?.document as LayoutsDocument, "mine")[0]?.settings).toBeUndefined();
    expect(store.getState().layouts.find((l) => l.id === "mine")?.items[0]?.settings).toBeUndefined();
  });

  it("nothing is written into cards until the type-level settings have loaded", () => {
    const { store, sent, actions } = setup({ typeLevel: false });
    store.setState({ layouts: [...PRESETS, mineLayout([card("m1", "markets")])] });
    actions.rename("mine", "Renamed");
    expect(itemsOf(sent[0]?.document as LayoutsDocument, "mine")[0]?.settings).toBeUndefined();
  });

  it("a later change of the type-level default does not reach cards that were saved", () => {
    const { store, client, sent, actions } = setup();
    store.setState({ layouts: [...PRESETS, mineLayout([card("m1", "markets")])] });
    actions.rename("mine", "Renamed");
    sent[0]?.resolve();
    client.setQueryData(WIDGET_SETTINGS_KEY, {
      settings: { ...TYPE, markets: { symbols: ["ZZ"] } },
      defaults: {},
    });
    expect(store.getState().layouts.find((l) => l.id === "mine")?.items[0]?.settings).toEqual(TYPE.markets);
  });
});

describe("saving one card's settings through the queue (commit)", () => {
  const layoutWith = (settings: Record<string, unknown>) =>
    mineLayout([card("m1", "markets", settings), card("m2", "markets")]);

  it("sends one PUT and resolves ok once it is saved; the store holds the card's settings", async () => {
    const { store, sent, actions } = setup();
    store.setState({ layouts: [...PRESETS, mineLayout([card("m1", "markets"), card("m2", "markets")])] });
    const done = actions.commit(layoutWith({ symbols: ["NEW"] }));
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(sent).toHaveLength(1);
    sent[0]?.resolve();
    await expect(done).resolves.toEqual({ ok: true });
    expect(
      store
        .getState()
        .layouts.find((l) => l.id === "mine")
        ?.items.map((i) => i.settings),
    ).toEqual([{ symbols: ["NEW"] }, TYPE.markets]);
  });

  it("rolls the store back and resolves with the reason when the backend refuses", async () => {
    const { store, sent, actions } = setup();
    const before = mineLayout([
      card("m1", "markets", { symbols: ["OLD"] }),
      card("m2", "markets", TYPE.markets),
    ]);
    store.setState({ layouts: [...PRESETS, before] });
    // the first save settles, so `confirmed` is this state
    actions.rename("mine", "Mine");
    sent[0]?.resolve();
    await actions.settled();
    store.setState({ layouts: [...PRESETS, before] });
    const done = actions.commit({
      ...before,
      items: [card("m1", "markets", { symbols: ["NEW"] }), before.items[1] as LayoutItem],
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
    sent[1]?.reject(new ApiError(422, "invalid", "invalid x"));
    const result = await done;
    expect(result.ok).toBe(false);
    expect(!result.ok && result.error).toMatch(/refused your layouts/);
    expect(!result.ok && result.error).toMatch(/Your changes are still here\./);
    expect(store.getState().layouts.find((l) => l.id === "mine")?.items[0]?.settings).toEqual({
      symbols: ["OLD"],
    });
  });

  it("is refused before anything is sent when the layout is gone", async () => {
    const { sent, actions } = setup();
    const result = await actions.commit(layoutWith({ symbols: ["NEW"] }));
    expect(result).toEqual({ ok: false, error: "That layout no longer exists." });
    expect(sent).toEqual([]);
  });
});
