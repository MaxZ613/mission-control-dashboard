import { describe, expect, it } from "vitest";
import type { LayoutItem } from "../schema";
import { sameItems } from "./moves";
import { createEditStore } from "./store";

const item = (id: string, settings?: Record<string, unknown>): LayoutItem => ({
  id,
  widget: "markets",
  x: 0,
  y: 0,
  w: 4,
  h: 4,
  ...(settings === undefined ? {} : { settings }),
});

describe("sameItems with per-card settings", () => {
  it("cards with different settings are different, whatever their cells", () => {
    expect(sameItems([item("a", { symbols: ["X"] })], [item("a", { symbols: ["Y"] })])).toBe(false);
    expect(sameItems([item("a")], [item("a", { symbols: ["Y"] })])).toBe(false);
  });

  it("the same settings are the same, in any key order", () => {
    expect(sameItems([item("a", { a: 1, b: 2 })], [item("a", { b: 2, a: 1 })])).toBe(true);
    expect(sameItems([item("a")], [item("a")])).toBe(true);
  });
});

describe("the edit store's setItemSettings", () => {
  const started = (...items: LayoutItem[]) => {
    const store = createEditStore();
    store.getState().begin("mine", items);
    return store;
  };

  it("gives one card its settings: one undo step, dirty, redoable", () => {
    const store = started(item("a"), item("b"));
    expect(store.getState().setItemSettings("a", { symbols: ["X"] })).toBe(true);
    expect(store.getState().draft.find((i) => i.id === "a")?.settings).toEqual({ symbols: ["X"] });
    expect(store.getState().draft.find((i) => i.id === "b")?.settings).toBeUndefined();
    expect(store.getState().past).toHaveLength(1);
    store.getState().undo();
    expect(store.getState().draft.find((i) => i.id === "a")?.settings).toBeUndefined();
    store.getState().redo();
    expect(store.getState().draft.find((i) => i.id === "a")?.settings).toEqual({ symbols: ["X"] });
  });

  it("does nothing for the same settings, an unknown card, or while a card is picked up", () => {
    const store = started(item("a", { symbols: ["X"] }));
    expect(store.getState().setItemSettings("a", { symbols: ["X"] })).toBe(false);
    expect(store.getState().setItemSettings("nope", { symbols: ["Y"] })).toBe(false);
    store.getState().pickUp("a");
    expect(store.getState().setItemSettings("a", { symbols: ["Y"] })).toBe(false);
    expect(store.getState().past).toHaveLength(0);
  });

  it("clears the 'removed' toast like any other change", () => {
    const store = started(item("a"), item("b"));
    store.getState().remove("b");
    expect(store.getState().removed).not.toBeNull();
    store.getState().setItemSettings("a", { symbols: ["X"] });
    expect(store.getState().removed).toBeNull();
  });
});
