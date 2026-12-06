import { beforeEach, describe, expect, it } from "vitest";
import { validateLayout } from "../geometry";
import { OVERVIEW } from "../presets";
import { MAX_ITEMS } from "../schema";
import { sameItems } from "./moves";
import { createEditStore, HISTORY_LIMIT, selectDirty } from "./store";

const OVER = OVERVIEW.items;
const at = (items: readonly { id: string }[], id: string) => items.find((i) => i.id === id);

let store: ReturnType<typeof createEditStore>;
const s = () => store.getState();
beforeEach(() => {
  store = createEditStore();
});

/** The same cards, one of them moved one row down (a change the history can see). */
const nudged = (n: number) => OVER.map((i) => (i.id === "news-1" ? { ...i, y: i.y + n } : i));

describe("begin and end", () => {
  it("starts from the layout in reading order, with nothing to undo and nothing changed", () => {
    store.getState().begin("overview", [...OVER].reverse());
    expect(s()).toMatchObject({ editing: true, layoutId: "overview", carry: null, saving: false });
    expect(s().draft.map((i) => i.id)).toEqual(OVER.map((i) => i.id));
    expect(s().past).toEqual([]);
    expect(selectDirty(s())).toBe(false);
    expect(s().announcement.text).toContain("Editing the layout");
  });

  it("end forgets everything and asks the Edit button to take focus back, once", () => {
    store.getState().begin("overview", OVER);
    store.getState().remove("system-1");
    store.getState().end();
    expect(s()).toMatchObject({
      editing: false,
      layoutId: null,
      draft: [],
      past: [],
      future: [],
      removed: null,
    });
    expect(selectDirty(s())).toBe(false);
    expect(s().takeReturnFocus()).toBe(true);
    expect(s().takeReturnFocus()).toBe(false);
  });
});

describe("history: commit, undo, redo", () => {
  beforeEach(() => {
    store.getState().begin("overview", OVER);
  });

  it("a change goes on the undo stack and is undone and redone step by step", () => {
    expect(s().commit(nudged(1))).toBe(true);
    expect(s().commit(nudged(2))).toBe(true);
    expect(selectDirty(s())).toBe(true);
    expect(at(s().draft, "news-1")).toMatchObject({ y: 18 });
    s().undo();
    expect(at(s().draft, "news-1")).toMatchObject({ y: 17 });
    expect(s().announcement.text).toBe("Undone");
    s().undo();
    expect(at(s().draft, "news-1")).toMatchObject({ y: 16 }); // wi-c: news starts on row 16 now
    expect(selectDirty(s())).toBe(false);
    s().undo(); // nothing left: nothing happens
    expect(s().past).toHaveLength(0);
    s().redo();
    s().redo();
    expect(at(s().draft, "news-1")).toMatchObject({ y: 18 });
    expect(s().announcement.text).toBe("Redone");
    s().redo(); // nothing to redo
    expect(at(s().draft, "news-1")).toMatchObject({ y: 18 });
  });

  it("a change that changes nothing is not a history step", () => {
    expect(s().commit(OVER)).toBe(false);
    expect(s().past).toHaveLength(0);
  });

  it("a new change after an undo clears Redo (the history branches)", () => {
    s().commit(nudged(1));
    s().commit(nudged(2));
    s().undo();
    expect(s().future).toHaveLength(1);
    s().commit(nudged(5));
    expect(s().future).toHaveLength(0);
    s().redo();
    expect(at(s().draft, "news-1")).toMatchObject({ y: 21 });
  });

  it("keeps the last 100 steps and drops the oldest", () => {
    for (let n = 1; n <= HISTORY_LIMIT + 20; n += 1) s().commit(nudged(n));
    expect(s().past).toHaveLength(HISTORY_LIMIT);
    for (let n = 0; n < HISTORY_LIMIT; n += 1) s().undo();
    // The oldest 20 steps fell off: undo stops 20 steps after the start.
    expect(at(s().draft, "news-1")).toMatchObject({ y: 16 + 20 });
    // Redo is capped too.
    for (let n = 0; n < HISTORY_LIMIT; n += 1) s().redo();
    expect(s().past.length).toBeLessThanOrEqual(HISTORY_LIMIT);
  });

  it("replace (Reset to default) is one undoable step, and a replace with the same cards is nothing", () => {
    s().replace(OVER);
    expect(s().past).toHaveLength(0);
    s().replace(nudged(3));
    expect(s().past).toHaveLength(1);
    s().undo();
    expect(sameItems(s().draft, OVER)).toBe(true);
  });

  it("setSaving and announce set their fields; the same sentence twice is a new announcement", () => {
    s().setSaving(true);
    expect(s().saving).toBe(true);
    s().announce("Layout saved");
    const first = s().announcement.n;
    s().announce("Layout saved");
    expect(s().announcement).toEqual({ text: "Layout saved", n: first + 1 });
  });
});

describe("remove", () => {
  beforeEach(() => {
    store.getState().begin("overview", OVER);
  });

  it("removes the card, floats the rest up, shows the toast, announces it, and is undoable", () => {
    s().remove("deadlines-1"); // wi-c: Hacker News sits under Deadlines in the Overview now
    expect(at(s().draft, "deadlines-1")).toBeUndefined();
    expect(at(s().draft, "hn-1")).toMatchObject({ y: 4 });
    expect(s().removed).toMatchObject({ id: "deadlines-1", title: "Deadlines" });
    expect(s().announcement.text).toBe("Deadlines removed. Undo brings it back.");
    s().undo();
    expect(sameItems(s().draft, OVER)).toBe(true);
    expect(s().removed).toBeNull();
  });

  it("a second removal is a new toast, and clearRemoved dismisses it", () => {
    s().remove("markets-1");
    const first = s().removed?.n ?? 0;
    s().remove("weather-1");
    expect(s().removed?.n).toBe(first + 1);
    s().clearRemoved();
    expect(s().removed).toBeNull();
  });

  it("any later change dismisses the toast, so its Undo can only mean the removal", () => {
    s().remove("markets-1");
    s().commit(nudged(1));
    expect(s().removed).toBeNull();
  });

  it("an unknown card is ignored", () => {
    s().remove("ghost");
    expect(s().past).toHaveLength(0);
    expect(s().removed).toBeNull();
  });

  it("removing the card that is picked up abandons the pick-up first: undo brings back the layout as it was", () => {
    s().pickUp("weather-1");
    s().carryStep("down", false);
    s().remove("weather-1");
    expect(s().carry).toBeNull();
    expect(at(s().draft, "weather-1")).toBeUndefined();
    s().undo();
    expect(sameItems(s().draft, OVER)).toBe(true);
  });
});

describe("picking a card up with the keyboard", () => {
  beforeEach(() => {
    store.getState().begin("overview", OVER);
  });

  it("pick up announces the place and the keys; nothing is in the history until the drop", () => {
    s().pickUp("weather-1");
    expect(s().carry?.id).toBe("weather-1");
    expect(s().announcement.text).toBe(
      "Weather picked up. Column 6, row 1, 3 wide, 4 tall. Arrow keys move it, Shift plus arrow keys resize it, Enter drops it, Escape puts it back.",
    );
    s().carryStep("right", false);
    expect(s().announcement.text).toMatch(/^Weather moved\. Column 7, row 1/);
    expect(s().past).toHaveLength(0);
    expect(s().commit(nudged(1))).toBe(false); // the mouse cannot commit while a card is picked up
  });

  it("drop is one history step for the whole carry; Undo and Redo do nothing while a card is picked up", () => {
    s().pickUp("weather-1");
    s().carryStep("right", false);
    s().carryStep("right", false);
    s().undo();
    s().redo();
    expect(s().carry).not.toBeNull();
    s().drop();
    expect(s().carry).toBeNull();
    expect(s().past).toHaveLength(1);
    expect(s().announcement.text).toMatch(/^Weather dropped\. Column 8/);
    s().undo();
    expect(sameItems(s().draft, OVER)).toBe(true);
  });

  it("a drop where nothing changed adds no history step", () => {
    s().pickUp("weather-1");
    s().drop();
    expect(s().past).toHaveLength(0);
    expect(s().announcement.text).toContain("Weather dropped");
  });

  it("cancel puts everything back as it was and announces it", () => {
    s().pickUp("weather-1");
    s().carryStep("down", false);
    s().carryStep("right", false);
    s().cancelCarry();
    expect(s().carry).toBeNull();
    expect(sameItems(s().draft, OVER)).toBe(true);
    expect(s().past).toHaveLength(0);
    expect(s().announcement.text).toBe("Cancelled. Weather is back. Column 6, row 1, 3 wide, 4 tall");
  });

  it("a refused step is announced as a sentence and changes nothing", () => {
    s().pickUp("system-1");
    s().carryStep("left", false);
    expect(s().announcement.text).toMatch(/^Can't move further: this is the left edge/);
    s().carryStep("up", true);
    s().carryStep("up", true);
    expect(s().announcement.text).toBe("Already at the minimum height, 3.");
    expect(at(s().draft, "system-1")).toMatchObject({ h: 3 });
  });

  it("resizing announces the new size", () => {
    s().pickUp("weather-1");
    s().carryStep("right", true);
    expect(s().announcement.text).toMatch(/^Weather resized\. Column 6, row 1, 4 wide, 4 tall/);
  });

  it("pick up, steps, drop and cancel with nothing picked up (or an unknown card) do nothing", () => {
    s().carryStep("down", false);
    s().drop();
    s().cancelCarry();
    s().pickUp("ghost");
    expect(s().carry).toBeNull();
    s().pickUp("weather-1");
    s().pickUp("system-1"); // already carrying
    expect(s().carry?.id).toBe("weather-1");
  });
});

describe("add", () => {
  const SIZE = { w: 5, h: 4 };

  it("puts the card in the first free spot at its size, undoable in one step, and announces where", () => {
    store.getState().begin("overview", OVER);
    store.getState().remove("weather-1"); // opens a gap
    const gap = OVER.find((i) => i.id === "weather-1");
    const placed = store.getState().add("weather", { w: gap?.w ?? 3, h: gap?.h ?? 4 });
    expect(placed).not.toBeNull();
    expect(s().draft).toContainEqual(placed);
    expect(validateLayout({ items: [...s().draft] })).toEqual([]);
    expect(s().announcement.text).toBe(
      `Weather added at column ${String((placed?.x ?? 0) + 1)}, row ${String((placed?.y ?? 0) + 1)}`,
    );
    const pastBefore = s().past.length;
    s().undo();
    expect(s().draft.some((i) => i.id === placed?.id)).toBe(false);
    expect(s().past.length).toBe(pastBefore - 1);
    s().redo();
    expect(s().draft.find((i) => i.id === placed?.id)).toBeDefined();
  });

  it("an empty layout: the card is at column 1, row 1", () => {
    store.getState().begin("mine", []);
    const placed = store.getState().add("system", SIZE);
    expect(placed).toMatchObject({ widget: "system", x: 0, y: 0, w: 5, h: 4 });
    expect(s().announcement.text).toBe("System added at column 1, row 1");
  });

  it("when nothing fits, the card goes below everything", () => {
    store.getState().begin("overview", OVER);
    const bottom = OVER.reduce((max, i) => Math.max(max, i.y + i.h), 0);
    const placed = store.getState().add("log", { w: 12, h: 3 });
    expect(placed).toMatchObject({ x: 0, y: bottom });
    expect(s().announcement.text).toBe(`Pipeline log added at column 1, row ${String(bottom + 1)}`);
  });

  it("gives every added card a fresh instance id, also for the same widget twice", () => {
    store.getState().begin("mine", []);
    const ids = Array.from({ length: 12 }, () => store.getState().add("markets", SIZE)?.id);
    expect(new Set(ids).size).toBe(12);
    expect(ids.every((id) => typeof id === "string" && /^[a-z0-9_-]{1,48}$/.test(id))).toBe(true);
    expect(validateLayout({ items: [...s().draft] })).toEqual([]);
  });

  it("refuses when a card is picked up, and at the most cards a layout holds", () => {
    store.getState().begin("overview", OVER);
    store.getState().pickUp("system-1");
    expect(store.getState().add("system", SIZE)).toBeNull();
    store.getState().cancelCarry();
    const many = Array.from({ length: MAX_ITEMS }, (_, n) => ({
      id: `n-${String(n)}`,
      widget: "news",
      x: n % 12,
      y: Math.floor(n / 12),
      w: 1,
      h: 1,
    }));
    store.getState().begin("full", many);
    expect(store.getState().add("system", SIZE)).toBeNull();
    expect(s().draft).toHaveLength(MAX_ITEMS);
  });

  it("reveal asks the grid to focus a card and clearAdded takes the request back", () => {
    store.getState().reveal("x-1");
    expect(s().added).toMatchObject({ id: "x-1", n: 1 });
    store.getState().reveal("x-1");
    expect(s().added?.n).toBe(2);
    store.getState().clearAdded();
    expect(s().added).toBeNull();
    store.getState().reveal("y");
    store.getState().end();
    expect(s().added).toBeNull();
  });
});
