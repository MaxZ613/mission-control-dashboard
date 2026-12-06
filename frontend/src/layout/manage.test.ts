import { describe, expect, it } from "vitest";
import {
  checkName,
  createLayout,
  deleteLayout,
  duplicateLayout,
  freshItems,
  isEdited,
  MAX_LAYOUTS,
  moveLayout,
  renameLayout,
  reorderLayouts,
  replaceLayout,
  resetPreset,
  restoreLayout,
  savableLayouts,
  sameData,
  setActiveLayout,
  slugify,
  uniqueId,
  userLayouts,
  type LayoutsState,
} from "./manage";
import { OVERVIEW, PRESETS } from "./presets";
import { LAYOUT_ID, type Layout } from "./schema";

const mk = (id: string, name = id): Layout => ({
  id,
  name,
  hint: "h",
  version: 2,
  items: [
    { id: "system-1", widget: "system", x: 0, y: 0, w: 6, h: 4 },
    { id: "weather-1", widget: "weather", x: 6, y: 0, w: 3, h: 4 },
  ],
});
const state = (...mine: Layout[]): LayoutsState => ({ layouts: [...PRESETS, ...mine], activeId: "overview" });
const ids = (s: LayoutsState) => s.layouts.map((l) => l.id);
const counter = () => {
  let n = 0;
  return () => `t${String(++n)}`;
};
function ok<T extends { ok: boolean }>(result: T): Extract<T, { ok: true }> {
  if (!result.ok) throw new Error(`expected ok, got ${JSON.stringify(result)}`);
  return result as Extract<T, { ok: true }>;
}
const full = () => state(...Array.from({ length: MAX_LAYOUTS }, (_, i) => mk(`l${String(i)}`)));

describe("names and ids", () => {
  it("slugs keep to the backend pattern", () => {
    expect(slugify("My Layout!")).toBe("my-layout");
    expect(slugify("  ---  ")).toBe("layout");
    expect(slugify("Café déjà vu")).toBe("cafe-deja-vu");
    expect(slugify("日本語")).toBe("layout");
    expect(slugify("x".repeat(80))).toHaveLength(40);
    const cut = slugify(`${"a".repeat(39)}-b`);
    expect(LAYOUT_ID.test(cut)).toBe(true);
  });
  it("ids are made unique with a counter, inside 40 characters", () => {
    expect(uniqueId("Mine", state(mk("mine")).layouts)).toBe("mine-2");
    expect(uniqueId("Mine", state(mk("mine"), mk("mine-2")).layouts)).toBe("mine-3");
    expect(uniqueId("Focus!", state().layouts)).toBe("focus-2");
    const long = "x".repeat(40);
    const next = uniqueId(long, state(mk(long)).layouts);
    expect(next).toHaveLength(40);
    expect(next.endsWith("-2")).toBe(true);
    expect(LAYOUT_ID.test(next)).toBe(true);
  });
  it("a name is 1 to 60 characters, trimmed, unique without regard to case", () => {
    const layouts = state(mk("a", "Morning")).layouts;
    expect(checkName("   ", layouts)).toMatch(/enter a name/i);
    expect(checkName("x".repeat(61), layouts)).toMatch(/60 characters/);
    expect(checkName("x".repeat(60), layouts)).toBeNull();
    expect(checkName("  morning ", layouts)).toMatch(/already exists/);
    expect(checkName("FOCUS", layouts)).toMatch(/already exists/);
    expect(checkName("Morning", layouts, "a")).toBeNull();
  });
});

describe("createLayout", () => {
  it("makes a blank layout at the end of yours and activates it", () => {
    const r = ok(createLayout(state(mk("a")), "  New one ", undefined, counter()));
    expect(r.id).toBe("new-one");
    expect(ids(r.state)).toEqual(["overview", "focus", "markets", "agents", "a", "new-one"]);
    expect(r.state.activeId).toBe("new-one");
    expect(r.state.layouts.at(-1)).toMatchObject({ name: "New one", items: [], version: 2 });
  });
  it("copies the cards of another layout with fresh instance ids", () => {
    const r = ok(createLayout(state(), "Copy", "overview", counter()));
    const made = r.state.layouts.at(-1) as Layout;
    expect(made.items.map((i) => i.widget)).toEqual(OVERVIEW.items.map((i) => i.widget));
    expect(made.items.map(({ x, y, w, h }) => ({ x, y, w, h }))).toEqual(
      OVERVIEW.items.map(({ x, y, w, h }) => ({ x, y, w, h })),
    );
    for (const item of made.items) expect(OVERVIEW.items.map((i) => i.id)).not.toContain(item.id);
    expect(new Set(made.items.map((i) => i.id)).size).toBe(made.items.length);
    expect(made.builtin).toBeUndefined();
  });
  it("refuses a bad or taken name, an unknown source and the 31st layout", () => {
    expect(createLayout(state(), "").ok).toBe(false);
    expect(createLayout(state(), "overview").ok).toBe(false);
    expect(createLayout(state(), "Fine", "gone")).toEqual({
      ok: false,
      error: "That layout no longer exists.",
    });
    const r = createLayout(full(), "One more");
    expect(!r.ok && r.error).toMatch(/up to 30 layouts/);
  });
  it("counts only what is saved: unedited presets do not use up the limit", () => {
    const edge = state(...Array.from({ length: MAX_LAYOUTS - 1 }, (_, i) => mk(`l${String(i)}`)));
    expect(createLayout(edge, "Last one").ok).toBe(true);
    const edited: LayoutsState = {
      layouts: [{ ...OVERVIEW, items: [] }, ...edge.layouts.slice(1)],
      activeId: "overview",
    };
    expect(createLayout(edited, "Too many").ok).toBe(false);
  });
});

describe("renameLayout", () => {
  it("renames one of yours and keeps the id", () => {
    const r = ok(renameLayout(state(mk("a", "A")), "a", "  Better  "));
    expect(r.state.layouts.find((l) => l.id === "a")).toMatchObject({ id: "a", name: "Better" });
  });
  it("refuses presets, empty and taken names (any case) and unknown ids; the same name for itself is fine", () => {
    const s = state(mk("a", "A"), mk("b", "B"));
    expect(renameLayout(s, "overview", "X").ok).toBe(false);
    expect(renameLayout(s, "a", " ").ok).toBe(false);
    expect(renameLayout(s, "a", "b").ok).toBe(false);
    expect(renameLayout(s, "nope", "X").ok).toBe(false);
    expect(renameLayout(s, "a", "a").ok).toBe(true);
  });
});

describe("duplicateLayout", () => {
  it("makes a copy named after the source, then copy 2, with fresh item ids, and activates it", () => {
    const first = ok(duplicateLayout(state(mk("a", "Alpha")), "a", counter()));
    const copy = first.state.layouts.at(-1) as Layout;
    expect(copy.name).toBe("Alpha copy");
    expect(copy.id).toBe("alpha-copy");
    expect(first.state.activeId).toBe("alpha-copy");
    expect(copy.items.map((i) => i.id)).not.toEqual(mk("a").items.map((i) => i.id));
    const second = ok(duplicateLayout(first.state, "a", counter()));
    expect((second.state.layouts.at(-1) as Layout).name).toBe("Alpha copy 2");
  });
  it("duplicates a preset into your own layout (no builtin) and cuts long names to 60", () => {
    const copy = ok(duplicateLayout(state(), "overview")).state.layouts.at(-1) as Layout;
    expect(copy).toMatchObject({ name: "Overview copy", hint: OVERVIEW.hint });
    expect(copy.builtin).toBeUndefined();
    const long = ok(duplicateLayout(state(mk("l", "n".repeat(60))), "l")).state.layouts.at(-1) as Layout;
    expect(long.name).toHaveLength(60);
    expect(long.name.endsWith(" copy")).toBe(true);
  });
  it("refuses at the limit and for an unknown layout", () => {
    expect(duplicateLayout(full(), "l0").ok).toBe(false);
    expect(duplicateLayout(state(), "nope").ok).toBe(false);
  });
});

describe("deleteLayout and restoreLayout", () => {
  it("deletes one of yours; a preset cannot be deleted", () => {
    const s = state(mk("a"), mk("b"));
    const r = ok(deleteLayout(s, "a"));
    expect(ids(r.state)).toEqual(["overview", "focus", "markets", "agents", "b"]);
    expect(r.removed).toMatchObject({ index: 0, wasActive: false });
    expect(deleteLayout(s, "focus").ok).toBe(false);
    expect(deleteLayout(s, "zzz").ok).toBe(false);
  });
  it("deleting the active layout switches to Overview", () => {
    const s: LayoutsState = { ...state(mk("a")), activeId: "a" };
    const r = ok(deleteLayout(s, "a"));
    expect(r.state.activeId).toBe("overview");
    expect(r.removed.wasActive).toBe(true);
  });
  it("Undo puts the layout back in the same place and makes it active again if it was", () => {
    const s: LayoutsState = { ...state(mk("a"), mk("b"), mk("c")), activeId: "b" };
    const del = ok(deleteLayout(s, "b"));
    const back = ok(restoreLayout(del.state, del.removed));
    expect(back.state.layouts).toEqual(s.layouts);
    expect(back.state.activeId).toBe("b");
  });
  it("Undo leaves the active layout alone if it was not the deleted one", () => {
    const s: LayoutsState = { ...state(mk("a"), mk("b")), activeId: "focus" };
    const del = ok(deleteLayout(s, "a"));
    expect(ok(restoreLayout(del.state, del.removed)).state.activeId).toBe("focus");
  });
  it("Undo does nothing when the layout is still there (the delete was rolled back)", () => {
    const s = state(mk("a", "Alpha"));
    const del = ok(deleteLayout(s, "a"));
    const back = ok(restoreLayout(s, del.removed));
    expect(back.state).toBe(s);
  });
  it("Undo never overwrites: a taken id or name is changed, and the limit is respected", () => {
    const del = ok(deleteLayout(state(mk("a", "Alpha")), "a"));
    const taken = ok(createLayout(del.state, "Alpha", undefined, counter()));
    const back = ok(restoreLayout(taken.state, del.removed));
    expect(userLayouts(back.state.layouts).map((l) => l.name)).toEqual(["Alpha (restored)", "Alpha"]);
    expect(new Set(ids(back.state)).size).toBe(ids(back.state).length);
    expect(restoreLayout(full(), del.removed).ok).toBe(false);
  });
});

describe("reorder", () => {
  const s = state(mk("a"), mk("b"), mk("c"));
  it("puts your layouts in the given order, presets first and untouched", () => {
    const r = ok(reorderLayouts(s, ["c", "a", "b"]));
    expect(ids(r.state)).toEqual(["overview", "focus", "markets", "agents", "c", "a", "b"]);
    expect(r.state.activeId).toBe(s.activeId);
  });
  it("refuses a list that is not exactly your layouts", () => {
    for (const bad of [
      ["a", "b"],
      ["a", "b", "c", "d"],
      ["a", "a", "b"],
      ["a", "b", "overview"],
    ])
      expect(reorderLayouts(s, bad).ok).toBe(false);
  });
  it("moves one step; the ends stay put", () => {
    expect(ids(ok(moveLayout(s, "b", -1)).state).slice(4)).toEqual(["b", "a", "c"]);
    expect(ids(ok(moveLayout(s, "b", 1)).state).slice(4)).toEqual(["a", "c", "b"]);
    expect(ok(moveLayout(s, "a", -1)).state).toBe(s);
    expect(ok(moveLayout(s, "c", 1)).state).toBe(s);
    expect(moveLayout(s, "focus", 1).ok).toBe(false);
  });
});

describe("resetPreset", () => {
  const edited: Layout = { ...OVERVIEW, items: OVERVIEW.items.slice(1) };
  it("removes the override: the built-in is back, the rest untouched", () => {
    const s: LayoutsState = { layouts: [edited, ...PRESETS.slice(1), mk("a")], activeId: "overview" };
    expect(isEdited(edited)).toBe(true);
    const r = ok(resetPreset(s, "overview"));
    expect(r.state.layouts[0]).toBe(OVERVIEW);
    expect(r.state.layouts.at(-1)).toBe(s.layouts.at(-1));
    expect(r.state.activeId).toBe("overview");
  });
  it("is a no-op for an unedited preset (the same state comes back), and refuses what is not a preset", () => {
    const s = state(mk("a"));
    expect(ok(resetPreset(s, "overview")).state).toBe(s);
    expect(resetPreset(s, "a").ok).toBe(false);
  });
});

describe("edited presets and what is saved", () => {
  it("a preset equal to its built-in is not edited, whatever its key order", () => {
    const reordered = {
      items: OVERVIEW.items.map((i) => ({ h: i.h, w: i.w, y: i.y, x: i.x, widget: i.widget, id: i.id })),
      hint: OVERVIEW.hint,
      name: OVERVIEW.name,
      builtin: "overview",
      id: "overview",
      version: 2,
    } as Layout;
    expect(isEdited(reordered)).toBe(false);
    expect(isEdited(mk("a"))).toBe(false);
  });
  it("only yours and edited presets are saved", () => {
    const edited: Layout = { ...OVERVIEW, name: "Mine now" };
    expect(savableLayouts(state(mk("a")).layouts).map((l) => l.id)).toEqual(["a"]);
    expect(savableLayouts([edited, ...PRESETS.slice(1)]).map((l) => l.id)).toEqual(["overview"]);
  });
  it("sameData compares JSON by value", () => {
    expect(sameData({ a: [1, { b: 2 }] }, { a: [1, { b: 2 }] })).toBe(true);
    expect(sameData({ a: 1 }, { a: 2 })).toBe(false);
    expect(sameData([1], { 0: 1 })).toBe(false);
    expect(sameData({ a: 1, b: undefined }, { a: 1 })).toBe(true);
    expect(sameData(null, {})).toBe(false);
  });
});

describe("active and replace", () => {
  it("setActive refuses an unknown id and keeps the same state for the current one", () => {
    const s = state(mk("a"));
    expect(setActiveLayout(s, "zzz").ok).toBe(false);
    expect(ok(setActiveLayout(s, "overview")).state).toBe(s);
    expect(ok(setActiveLayout(s, "a")).state.activeId).toBe("a");
  });
  it("replaceLayout swaps a layout by id and refuses an unknown one", () => {
    const s = state(mk("a"));
    const changed = { ...mk("a"), name: "Changed" };
    expect(ok(replaceLayout(s, changed)).state.layouts.at(-1)).toBe(changed);
    expect(replaceLayout(s, mk("nope")).ok).toBe(false);
  });
});

describe("freshItems", () => {
  it("gives every item a new unique id inside the 48-character pattern", () => {
    const items = freshItems([
      { id: "a-1", widget: "w".repeat(40), x: 0, y: 0, w: 2, h: 2 },
      { id: "a-2", widget: "w".repeat(40), x: 2, y: 0, w: 2, h: 2 },
    ]);
    expect(new Set(items.map((i) => i.id)).size).toBe(2);
    for (const item of items) expect(item.id.length).toBeLessThanOrEqual(48);
  });
  it("retries a repeated tail", () => {
    const tails = ["same", "same", "other"];
    const items = freshItems(
      [
        { id: "a", widget: "x", x: 0, y: 0, w: 2, h: 2 },
        { id: "b", widget: "x", x: 2, y: 0, w: 2, h: 2 },
      ],
      () => tails.shift() ?? "z",
    );
    expect(items.map((i) => i.id)).toEqual(["x-same", "x-other"]);
  });
});
