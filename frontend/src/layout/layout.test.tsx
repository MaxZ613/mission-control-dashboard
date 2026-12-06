import { render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { stubMedia, unstubMedia } from "@/shell/test-utils";
import { useSettings, DEFAULT_SETTINGS } from "@/settings";
import { overlaps, validateLayout } from "./geometry";
import { LayoutGrid } from "./LayoutGrid";
import { DEFAULT_LAYOUT_ID, OVERVIEW, PRESETS } from "./presets";
import {
  layoutItemSchema,
  layoutSchema,
  layoutV2Schema,
  toWireLayout,
  type Layout,
  type LayoutItem,
} from "./schema";
import {
  ACTIVE_LAYOUT_KEY,
  createLayoutStore,
  loadLayouts,
  mergeSavedLayouts,
  presetIdMoves,
  REMOVED_WIDGETS,
  SAVED_LAYOUTS_KEY,
  selectActiveLayout,
  withoutRemovedWidgets,
} from "./store";

/** An in-memory `Storage`, with switches to make it throw. */
function memoryStorage(initial: Record<string, string> = {}, fail: { get?: boolean; set?: boolean } = {}) {
  const items = new Map(Object.entries(initial));
  return {
    items,
    getItem: (key: string) => {
      if (fail.get === true) throw new Error("blocked");
      return items.get(key) ?? null;
    },
    setItem: (key: string, value: string) => {
      if (fail.set === true) throw new Error("full");
      items.set(key, value);
    },
    removeItem: (key: string) => {
      items.delete(key);
    },
  };
}

const saved = (...layouts: unknown[]) => JSON.stringify({ version: 1, layouts });
const cell = (id: string, widget: string, x: number, y: number, w: number, h: number): LayoutItem => ({
  id,
  widget,
  x,
  y,
  w,
  h,
});
const custom: Layout = {
  id: "mine",
  name: "Mine",
  hint: "My own",
  version: 2,
  items: [cell("system-1", "system", 0, 0, 6, 4)],
};
const document = (active: string | null, ...layouts: unknown[]) => ({ version: 2 as const, active, layouts });

describe("layout schema (version 1, kept for reading old data)", () => {
  it("accepts a stage 1 layout, and x, y and h are optional", () => {
    const v1 = { id: "a", name: "A", hint: "", version: 1, items: [{ widget: "system", w: 5 }] };
    expect(layoutSchema.safeParse(v1).success).toBe(true);
    expect(layoutItemSchema.safeParse({ widget: "system", w: 5, h: 2, x: 0, y: 3 }).success).toBe(true);
  });

  it.each([
    ["a span of 0", { widget: "system", w: 0 }],
    ["a span of 13", { widget: "system", w: 13 }],
    ["a fractional span", { widget: "system", w: 2.5 }],
    ["an item with no widget id", { w: 4 }],
    ["a negative x", { widget: "system", w: 4, x: -1 }],
  ])("rejects %s", (_why, item) => {
    expect(layoutItemSchema.safeParse(item).success).toBe(false);
  });

  it("rejects a version 2 layout and a missing hint", () => {
    expect(layoutSchema.safeParse({ ...OVERVIEW }).success).toBe(false);
    expect(layoutSchema.safeParse({ id: "x", name: "X", version: 1, items: [] }).success).toBe(false);
  });
});

describe("layout schema (version 2)", () => {
  const valid = { ...custom };
  const withItem = (over: Record<string, unknown>) => ({
    ...custom,
    items: [{ ...cell("a-1", "system", 0, 0, 6, 4), ...over }],
  });

  it("accepts every preset and a custom layout, with or without settings", () => {
    for (const preset of PRESETS) expect(layoutV2Schema.safeParse(preset).success).toBe(true);
    expect(layoutV2Schema.safeParse(valid).success).toBe(true);
    expect(layoutV2Schema.safeParse(withItem({ settings: { symbols: ["VOO"] } })).success).toBe(true);
  });

  it.each([
    ["x of -1", withItem({ x: -1 })],
    ["w of 0", withItem({ w: 0 })],
    ["w of 13", withItem({ w: 13 })],
    ["h of 0", withItem({ h: 0 })],
    ["h of 25", withItem({ h: 25 })],
    ["y of 501", withItem({ y: 501 })],
    ["a fractional w", withItem({ w: 2.5 })],
    ["x + w over 12", withItem({ x: 8, w: 6 })],
    ["a widget id with capitals", withItem({ widget: "System" })],
    ["a 41-character widget id", withItem({ widget: "w".repeat(41) })],
    ["an item id with a space", withItem({ id: "a b" })],
    ["settings that are not an object", withItem({ settings: [1] })],
    ["an unknown builtin", { ...valid, builtin: "other" }],
    ["a builtin that is not the layout's own id", { ...valid, builtin: "focus" }],
    ["a layout id with an underscore", { ...valid, id: "my_layout" }],
    ["a 61-character name", { ...valid, name: "n".repeat(61) }],
    ["an empty name", { ...valid, name: "" }],
    ["a 121-character hint", { ...valid, hint: "h".repeat(121) }],
    ["version 1", { ...valid, version: 1 }],
    [
      "41 items",
      { ...valid, items: Array.from({ length: 41 }, (_, n) => cell(`s-${String(n)}`, "system", 0, n, 1, 1)) },
    ],
  ])("rejects %s", (_why, candidate) => {
    expect(layoutV2Schema.safeParse(candidate).success).toBe(false);
  });

  it("accepts the edges: x + w of 12, h of 24, y of 500, 40 items, 60-character name, 120-character hint", () => {
    expect(layoutV2Schema.safeParse(withItem({ x: 6, w: 6, h: 24, y: 500 })).success).toBe(true);
    const forty = Array.from({ length: 40 }, (_, n) => cell(`s-${String(n)}`, "system", 0, n, 1, 1));
    expect(
      layoutV2Schema.safeParse({ ...valid, items: forty, name: "n".repeat(60), hint: "h".repeat(120) })
        .success,
    ).toBe(true);
  });

  it("toWireLayout drops the version and nothing else", () => {
    const wire = toWireLayout(OVERVIEW);
    expect("version" in wire).toBe(false);
    expect(wire).toEqual({ ...OVERVIEW, version: undefined });
  });
});

describe("presets (plan §5, with positions)", () => {
  const widgets = (layout: Layout) => layout.items.map((item) => `${item.widget} ${String(item.w)}`);

  it("has Overview, Focus and Markets with the same names and hints, then Agents (stage 3), marked builtin", () => {
    expect(PRESETS.map((p) => [p.id, p.name, p.hint, p.builtin, p.version])).toEqual([
      ["overview", "Overview", "Everything at a glance", "overview", 2],
      ["focus", "Focus", "Deadlines and agents front and centre", "focus", 2],
      ["markets", "Markets", "Prices and the news", "markets", 2],
      ["agents", "Agents", "Live agents, usage and what needs you", "agents", 2],
    ]);
    expect(DEFAULT_LAYOUT_ID).toBe("overview");
  });

  it("shows stage 1's widgets less GCP usage (removed in W0), and Agents the agents widgets and the log", () => {
    expect(PRESETS.map((p) => p.items.map((i) => i.widget).sort())).toEqual([
      ["deadlines", "git", "hn", "log", "markets", "news", "system", "weather"], // wi-c: git
      ["deadlines", "log", "stages", "tests"], // wi-e: Stage progress joined Focus; wi-d: Build and test health beside it
      ["markets", "news", "weather"],
      ["agents-attention", "agents-status", "agents-usage", "log"],
    ]);
  });

  it("keeps stage 1's top row in Overview; Deadlines and Git share the middle row (W0, wi-c)", () => {
    expect(widgets(OVERVIEW)).toEqual([
      "system 5",
      "weather 3",
      "markets 4",
      "deadlines 6",
      "git 6",
      "hn 4",
      "log 8",
      "news 12",
    ]);
  });

  it.each(PRESETS.map((p) => [p.id, p] as const))(
    "%s: validateLayout is clean and the schema accepts it",
    (_id, preset) => {
      expect(validateLayout(preset)).toEqual([]);
      expect(layoutV2Schema.safeParse(preset).success).toBe(true);
      for (const a of preset.items)
        for (const b of preset.items) if (a !== b) expect(overlaps(a, b)).toBe(false);
    },
  );

  it.each(PRESETS.map((p) => [p.id, p] as const))(
    "%s packs without gaps: every cell from the top to the last row is covered",
    (_id, preset) => {
      const bottom = Math.max(...preset.items.map((i) => i.y + i.h));
      const empty: string[] = [];
      for (let y = 0; y < bottom; y += 1)
        for (let x = 0; x < 12; x += 1)
          if (!preset.items.some((i) => x >= i.x && x < i.x + i.w && y >= i.y && y < i.y + i.h))
            empty.push(`${String(x)},${String(y)}`);
      expect(empty).toEqual([]);
    },
  );

  it.each(PRESETS.map((p) => [p.id, p] as const))(
    "%s: the cards in a row are as tall as each other (no ragged bottoms)",
    (_id, preset) => {
      const rows = new Map<number, Set<number>>();
      for (const item of preset.items) rows.set(item.y, (rows.get(item.y) ?? new Set<number>()).add(item.h));
      for (const heights of rows.values()) expect(heights.size).toBe(1);
    },
  );
});

describe("LayoutGrid", () => {
  afterEach(() => {
    unstubMedia();
    useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
  });

  const items = [
    cell("system-1", "system", 0, 0, 6, 4),
    cell("weather-1", "weather", 6, 0, 6, 4),
    cell("news-1", "news", 0, 4, 12, 1),
  ];
  const panels = () => screen.getAllByText(/^panel /).map((p) => p.textContent);
  const itemOf = (name: string) => screen.getByText(name).parentElement as HTMLElement;

  it("renders the items in reading order (by position), whatever order the layout lists them", () => {
    const shuffled = [items[2], items[1], items[0]] as LayoutItem[];
    render(<LayoutGrid items={shuffled} renderItem={(item) => <p>{`panel ${item.widget}`}</p>} />);
    expect(panels()).toEqual(["panel system", "panel weather", "panel news"]);
  });

  it("renders nothing for no items, and the same widget twice", () => {
    const { container, rerender } = render(<LayoutGrid items={[]} renderItem={() => <p>x</p>} />);
    expect(within(container).queryByText("x")).not.toBeInTheDocument();
    rerender(
      <LayoutGrid
        items={[cell("a-1", "a", 0, 0, 6, 2), cell("a-2", "a", 6, 0, 6, 2)]}
        renderItem={() => <p>twin</p>}
      />,
    );
    expect(screen.getAllByText("twin")).toHaveLength(2);
  });

  it("sizes a card by rows: h rows of 80 px plus the 20 px gaps between them (comfortable)", () => {
    stubMedia(["(min-width: 1101px)", "(min-width: 721px)"]);
    render(<LayoutGrid items={items} renderItem={(item) => <p>{`panel ${item.widget}`}</p>} />);
    expect(itemOf("panel system").style.height).toBe("380px"); // 4 * 80 + 3 * 20
    expect(itemOf("panel news").style.height).toBe("80px");
  });

  it("is shorter in compact density: 64 px rows and 14 px gaps", () => {
    stubMedia(["(min-width: 1101px)", "(min-width: 721px)"]);
    useSettings.setState({ density: "compact" });
    render(<LayoutGrid items={items} renderItem={(item) => <p>{`panel ${item.widget}`}</p>} />);
    expect(itemOf("panel system").style.height).toBe("298px"); // 4 * 64 + 3 * 14
    expect(itemOf("panel news").style.height).toBe("64px");
  });

  it("puts cards where the layout says from 1100 px (two side by side, then one full width)", () => {
    stubMedia(["(min-width: 1101px)", "(min-width: 721px)"]);
    const { container } = render(
      <LayoutGrid items={items} renderItem={(item) => <p>{`panel ${item.widget}`}</p>} />,
    );
    expect(container.firstElementChild).toHaveAttribute("data-mode", "12");
    const [system, weather] = [itemOf("panel system"), itemOf("panel weather")];
    expect(system.style.transform).toBe("translate(0px)"); // the origin (jsdom drops the zero y)
    expect(weather.style.transform).not.toBe(system.style.transform);
    expect(weather.style.width).toBe(system.style.width);
    expect(itemOf("panel news").style.transform).toMatch(/translate\(0px, 400px\)/); // below 4 rows + a gap
  });

  it("stacks in two columns from 720 px: a card of 6 or fewer takes one, a wider one both", () => {
    stubMedia(["(min-width: 721px)"]);
    const { container } = render(
      <LayoutGrid items={items} renderItem={(item) => <p>{`panel ${item.widget}`}</p>} />,
    );
    expect(container.firstElementChild).toHaveAttribute("data-mode", "2");
    expect(itemOf("panel weather").style.transform).not.toBe(itemOf("panel system").style.transform);
    expect(itemOf("panel news").style.width).not.toBe(itemOf("panel system").style.width);
  });

  it("stacks in one column below 720 px, in reading order, heights kept", () => {
    const { container } = render(
      <LayoutGrid items={items} renderItem={(item) => <p>{`panel ${item.widget}`}</p>} />,
    );
    expect(container.firstElementChild).toHaveAttribute("data-mode", "1");
    const widths = ["panel system", "panel weather", "panel news"].map((n) => itemOf(n).style.width);
    expect(new Set(widths).size).toBe(1);
    expect(itemOf("panel weather").style.transform).toMatch(/translate\(0px, 400px\)/);
    expect(itemOf("panel weather").style.height).toBe("380px");
  });

  it("is read-only: nothing can be dragged or resized, and every card is marked as having no resize handle", () => {
    stubMedia(["(min-width: 1101px)", "(min-width: 721px)"]);
    const { container } = render(
      <LayoutGrid items={items} renderItem={(item) => <p>{`panel ${item.widget}`}</p>} />,
    );
    expect(container.querySelector(".react-draggable")).toBeNull();
    expect(container.querySelectorAll(".react-grid-item.react-resizable-hide")).toHaveLength(items.length);
  });
});

describe("loadLayouts", () => {
  it("is the three presets when nothing is saved", () => {
    expect(loadLayouts(memoryStorage()).map((l) => l.id)).toEqual(["overview", "focus", "markets", "agents"]);
  });

  it("migrates stage 1 layouts from localStorage over the presets by id, and adds new ids", () => {
    const edited = {
      id: "overview",
      name: "My overview",
      hint: "",
      version: 1,
      items: [{ widget: "system", w: 12 }],
    };
    const mine = {
      id: "mine",
      name: "Mine",
      hint: "My own",
      version: 1,
      items: [{ widget: "system", w: 6 }],
    };
    const layouts = loadLayouts(memoryStorage({ [SAVED_LAYOUTS_KEY]: saved(edited, mine) }), vi.fn(), () => ({
      defaultSize: { h: 4 },
    }));
    expect(layouts.map((l) => l.id)).toEqual(["overview", "focus", "markets", "agents", "mine"]);
    expect(layouts[0]?.name).toBe("My overview");
    expect(layouts[0]?.version).toBe(2);
    expect(layouts[4]?.items).toEqual([{ id: "system-1", widget: "system", x: 0, y: 0, w: 6, h: 4 }]);
  });

  it("a saved layout that fails the schema falls back to the preset of the same id, reported once", () => {
    const report = vi.fn();
    const broken = { id: "overview", name: "O", hint: "", version: 1, items: [{ widget: "system", w: 99 }] };
    const layouts = loadLayouts(memoryStorage({ [SAVED_LAYOUTS_KEY]: saved(broken, broken) }), report);
    expect(layouts[0]).toEqual(OVERVIEW);
    expect(report).toHaveBeenCalledTimes(1);
    expect(report).toHaveBeenCalledWith(
      `${SAVED_LAYOUTS_KEY} overview`,
      expect.stringContaining("the preset is used"),
    );
  });

  it("a broken layout with an unknown or missing id is ignored, and reported", () => {
    const report = vi.fn();
    const storage = memoryStorage({
      [SAVED_LAYOUTS_KEY]: saved({ id: "mine", items: "nope" }, "garbage", { name: "no id" }),
    });
    expect(loadLayouts(storage, report)).toHaveLength(PRESETS.length);
    expect(report).toHaveBeenCalledTimes(2); // the two without an id share one report
    expect(report).toHaveBeenCalledWith(`${SAVED_LAYOUTS_KEY} mine`, expect.stringContaining("ignored"));
    expect(report).toHaveBeenCalledWith(`${SAVED_LAYOUTS_KEY} (no id)`, expect.stringContaining("ignored"));
  });

  it.each([
    ["not JSON", "{oops"],
    ["not the saved shape", JSON.stringify({ layouts: [] })],
    ["a wrong version", JSON.stringify({ version: 2, layouts: [] })],
  ])("uses the presets and reports once when the saved value is %s", (_why, raw) => {
    const report = vi.fn();
    expect(loadLayouts(memoryStorage({ [SAVED_LAYOUTS_KEY]: raw }), report)).toEqual(PRESETS);
    expect(report).toHaveBeenCalledTimes(1);
  });

  it("uses the presets when storage throws or is missing", () => {
    expect(loadLayouts(memoryStorage({}, { get: true }))).toEqual(PRESETS);
    expect(loadLayouts(undefined)).toEqual(PRESETS);
  });
});

describe("mergeSavedLayouts (what the backend holds)", () => {
  it("a saved layout with a builtin id overrides that preset, in place", () => {
    const edited = { ...OVERVIEW, name: "My overview", items: [cell("system-1", "system", 0, 0, 12, 4)] };
    const merged = mergeSavedLayouts(PRESETS, document(null, toWireLayout(edited)));
    expect(merged.map((l) => l.id)).toEqual(["overview", "focus", "markets", "agents"]);
    expect(merged[0]).toEqual(edited);
  });

  it("adds a new id after the presets, in the saved order, and adds the version the document carries", () => {
    const second = { ...toWireLayout(custom), id: "second", name: "Second" };
    const merged = mergeSavedLayouts(PRESETS, document(null, toWireLayout(custom), second));
    expect(merged.map((l) => l.id)).toEqual(["overview", "focus", "markets", "agents", "mine", "second"]);
    expect(merged[4]).toEqual(custom);
  });

  it("with no saved layouts the presets show as today", () => {
    expect(mergeSavedLayouts(PRESETS, document(null))).toEqual(PRESETS);
  });

  it("a saved layout that fails validation falls back to the preset, reported once and naming no values", () => {
    const report = vi.fn();
    const broken = {
      ...toWireLayout(OVERVIEW),
      items: [{ ...cell("system-1", "SECRET-WIDGET", 0, 0, 6, 4) }],
    };
    const merged = mergeSavedLayouts(PRESETS, document(null, broken, broken), report);
    expect(merged[0]).toEqual(OVERVIEW);
    expect(report).toHaveBeenCalledTimes(1);
    expect(report).toHaveBeenCalledWith(
      "/api/layouts overview",
      expect.stringContaining("the preset is used"),
    );
    expect(JSON.stringify(report.mock.calls)).not.toContain("SECRET");
  });

  it("a saved layout whose cards overlap falls back too", () => {
    const report = vi.fn();
    const overlapping = {
      ...toWireLayout(OVERVIEW),
      items: [cell("a-1", "system", 0, 0, 6, 4), cell("b-1", "weather", 3, 0, 6, 4)],
    };
    expect(mergeSavedLayouts(PRESETS, document(null, overlapping), report)[0]).toEqual(OVERVIEW);
    expect(report).toHaveBeenCalledTimes(1);
  });

  it("a new broken layout is ignored; one that is not even an object is reported as having no id", () => {
    const report = vi.fn();
    const merged = mergeSavedLayouts(PRESETS, document(null, { id: "mine", items: "nope" }, 5), report);
    expect(merged).toEqual(PRESETS);
    expect(report).toHaveBeenCalledWith("/api/layouts mine", expect.stringContaining("ignored"));
    expect(report).toHaveBeenCalledWith("/api/layouts (no id)", expect.stringContaining("ignored"));
  });

  it("does not change the layouts it was given", () => {
    const base = [...PRESETS];
    mergeSavedLayouts(base, document(null, toWireLayout(custom)));
    expect(base).toEqual(PRESETS);
  });
});

describe("cards of removed widgets (widget improvements W0: GCP usage)", () => {
  const gcp = (x: number, y: number, w: number, h: number) => cell("gcp-1", "gcp", x, y, w, h);
  const oldOverview = {
    ...toWireLayout(OVERVIEW),
    items: [
      cell("system-1", "system", 0, 0, 5, 4),
      cell("weather-1", "weather", 5, 0, 3, 4),
      gcp(0, 4, 5, 6),
      cell("deadlines-1", "deadlines", 5, 4, 3, 6),
    ],
  };

  it("a saved layout drops its gcp card; the other cards keep their places, and nothing is reported", () => {
    const report = vi.fn();
    const mine = { ...toWireLayout(custom), items: [gcp(0, 0, 6, 4), cell("hn-1", "hn", 6, 0, 6, 4)] };
    const merged = mergeSavedLayouts(PRESETS, document(null, oldOverview, mine), report);
    expect(merged[0]?.items.map((i) => [i.widget, i.x, i.y, i.w, i.h])).toEqual([
      ["system", 0, 0, 5, 4],
      ["weather", 5, 0, 3, 4],
      ["deadlines", 5, 4, 3, 6],
    ]);
    expect(merged[0]?.name).toBe("Overview"); // still the saved copy (its own positions), not the new preset
    expect(merged[4]?.items.map((i) => i.id)).toEqual(["hn-1"]);
    expect(merged.flatMap((l) => l.items).some((i) => REMOVED_WIDGETS.has(i.widget))).toBe(false);
    expect(report).not.toHaveBeenCalled();
  });

  it("a layout left with no cards stays, empty, as any empty layout does (a preset's copy and a layout of yours)", () => {
    const report = vi.fn();
    const focusCopy = { ...toWireLayout(PRESETS[1] as Layout), items: [gcp(0, 0, 12, 6)] };
    const onlyGcp = { ...toWireLayout(custom), items: [gcp(0, 0, 12, 6)] };
    const merged = mergeSavedLayouts(PRESETS, document(null, focusCopy, onlyGcp), report);
    expect(merged.map((l) => [l.id, l.items.length])).toEqual([
      ["overview", OVERVIEW.items.length],
      ["focus", 0],
      ["markets", 3],
      ["agents", 4],
      ["mine", 0],
    ]);
    expect(mergeSavedLayouts(PRESETS, document(null, { ...onlyGcp, items: [] }))[4]?.items).toEqual([]); // the same as before W0
    expect(report).not.toHaveBeenCalled();
  });

  it("a stage 1 layout in localStorage drops its gcp card after the migration placed it, so the rest keep their places", () => {
    const storage = memoryStorage({
      [SAVED_LAYOUTS_KEY]: saved({
        id: "overview",
        name: "Overview",
        hint: "Everything at a glance",
        version: 1,
        items: [
          { widget: "system", w: 5 },
          { widget: "gcp", w: 7, h: 4 },
          { widget: "news", w: 12 },
        ],
      }),
    });
    const overview = loadLayouts(storage)[0];
    expect(overview?.items.map((i) => [i.widget, i.x, i.y, i.w])).toEqual([
      ["system", 0, 0, 5],
      ["news", 0, 4, 12],
    ]);
  });

  it("a layout with no removed widget comes back as the very same object", () => {
    expect(withoutRemovedWidgets(OVERVIEW)).toBe(OVERVIEW);
    expect(PRESETS.every((preset) => withoutRemovedWidgets(preset) === preset)).toBe(true);
    expect([...REMOVED_WIDGETS]).toEqual(["gcp"]);
  });
});

describe("a saved layout that holds a preset's id without being its copy (review S3)", () => {
  // made before the preset existed: a layout named "Agents" saved before stage 3 has the id `agents`
  const yoursCalledAgents = { ...toWireLayout(custom), id: "agents", name: "Agents" };

  it("moves to the first free id; the preset keeps its place and its id", () => {
    const merged = mergeSavedLayouts(PRESETS, document(null, yoursCalledAgents));
    expect(merged.map((l) => l.id)).toEqual(["overview", "focus", "markets", "agents", "agents-2"]);
    expect(merged[3]).toEqual(PRESETS[3]);
    expect(merged[4]).toEqual({ ...custom, id: "agents-2", name: "Agents" });
  });

  it("the free id skips every id in the document and the presets, and the same document always gives the same ids", () => {
    const taken = { ...toWireLayout(custom), id: "agents-2", name: "Taken" };
    const overview = { ...toWireLayout(custom), id: "overview", name: "Mine too" };
    const entries = [yoursCalledAgents, taken, overview];
    expect([...presetIdMoves(entries)]).toEqual([
      ["agents", "agents-3"],
      ["overview", "overview-2"],
    ]);
    expect([...presetIdMoves(entries)]).toEqual([...presetIdMoves(entries)]);
    const once = mergeSavedLayouts(PRESETS, document(null, ...entries));
    const twice = mergeSavedLayouts(once, document(null, ...entries)); // a refetch merges the same document again
    expect(twice.map((l) => l.id)).toEqual(once.map((l) => l.id));
    expect(twice.map((l) => l.id)).toEqual([
      "overview",
      "focus",
      "markets",
      "agents",
      "agents-3",
      "agents-2",
      "overview-2",
    ]);
    expect(twice[0]).toEqual(OVERVIEW);
  });

  it("a preset's own saved copy (builtin is the id) is not moved, and nothing else is", () => {
    const editedAgents = { ...toWireLayout(PRESETS[3] as Layout), name: "My agents" };
    expect(presetIdMoves([editedAgents, toWireLayout(custom), 5, null, { id: 7 }]).size).toBe(0);
    const merged = mergeSavedLayouts(PRESETS, document(null, editedAgents));
    expect(merged.map((l) => l.id)).toEqual(["overview", "focus", "markets", "agents"]);
    expect(merged[3]?.name).toBe("My agents");
  });

  it("with a preset's copy and a layout of yours on the same id, only yours moves (A8 review)", () => {
    const editedAgents = { ...toWireLayout(PRESETS[3] as Layout), name: "My agents" };
    const merged = mergeSavedLayouts(PRESETS, document(null, editedAgents, yoursCalledAgents));
    expect(merged.map((l) => l.id)).toEqual(["overview", "focus", "markets", "agents", "agents-2"]);
    expect(merged[3]?.name).toBe("My agents");
    expect(merged[4]).toEqual({ ...custom, id: "agents-2", name: "Agents" });
    // the other order gives the same result
    const reversed = mergeSavedLayouts(PRESETS, document(null, yoursCalledAgents, editedAgents));
    expect(reversed.map((l) => [l.id, l.name])).toEqual(merged.map((l) => [l.id, l.name]));
  });

  it("the saved active id follows the move", () => {
    const store = createLayoutStore(memoryStorage());
    store.getState().applyDocument(document("agents", yoursCalledAgents));
    expect(store.getState().activeId).toBe("agents-2");
    expect(selectActiveLayout(store.getState()).name).toBe("Agents");
    expect(store.getState().layouts.find((l) => l.id === "agents")).toEqual(PRESETS[3]);
  });
});

describe("layout store", () => {
  it("starts on Overview, remembers the active layout, and restores it", () => {
    const storage = memoryStorage();
    const first = createLayoutStore(storage);
    expect(first.getState().activeId).toBe("overview");
    first.getState().setActive("markets");
    expect(storage.items.get(ACTIVE_LAYOUT_KEY)).toContain("markets");
    expect(createLayoutStore(storage).getState().activeId).toBe("markets");
  });

  it("ignores an unknown id, and falls back to Overview when the saved id no longer exists", () => {
    const storage = memoryStorage({
      [ACTIVE_LAYOUT_KEY]: JSON.stringify({ state: { activeId: "gone" }, version: 1 }),
    });
    const store = createLayoutStore(storage);
    expect(store.getState().activeId).toBe("overview");
    store.getState().setActive("nope");
    expect(store.getState().activeId).toBe("overview");
  });

  it("a migrated layout can be the active one, and a corrupt active value is ignored", () => {
    const mine = {
      id: "mine",
      name: "Mine",
      hint: "My own",
      version: 1,
      items: [{ widget: "system", w: 6 }],
    };
    const storage = memoryStorage({
      [SAVED_LAYOUTS_KEY]: saved(mine),
      [ACTIVE_LAYOUT_KEY]: JSON.stringify({ state: { activeId: "mine" }, version: 1 }),
    });
    expect(
      selectActiveLayout(createLayoutStore(storage, vi.fn(), () => ({ defaultSize: { h: 4 } })).getState())
        .id,
    ).toBe("mine");
    const corrupt = createLayoutStore(
      memoryStorage({ [ACTIVE_LAYOUT_KEY]: JSON.stringify({ state: 5, version: 1 }) }),
    );
    expect(corrupt.getState().activeId).toBe("overview");
  });

  it("works when storage throws on every read and write", () => {
    const store = createLayoutStore(memoryStorage({}, { get: true, set: true }));
    store.getState().setActive("focus");
    expect(store.getState().activeId).toBe("focus");
    expect(createLayoutStore(undefined).getState().activeId).toBe("overview");
  });

  it("selectActiveLayout falls back to Overview for an id that vanished", () => {
    const state = createLayoutStore(memoryStorage()).getState();
    expect(selectActiveLayout({ ...state, activeId: "gone" })).toBe(state.layouts[0]);
    expect(selectActiveLayout({ ...state, activeId: "gone", layouts: [] })).toBe(OVERVIEW);
  });

  describe("applyDocument", () => {
    it("merges the saved layouts in, and the saved active layout becomes the active one", () => {
      const store = createLayoutStore(memoryStorage());
      store.getState().applyDocument(document("mine", toWireLayout(custom)));
      expect(store.getState().layouts.map((l) => l.id)).toEqual([
        "overview",
        "focus",
        "markets",
        "agents",
        "mine",
      ]);
      expect(store.getState().activeId).toBe("mine");
    });

    it("with active null the local last-used layout stays", () => {
      const storage = memoryStorage();
      const store = createLayoutStore(storage);
      store.getState().setActive("markets");
      store.getState().applyDocument(document(null, toWireLayout(custom)));
      expect(store.getState().activeId).toBe("markets");
    });

    it("an active id that does not exist is ignored", () => {
      const store = createLayoutStore(memoryStorage());
      store.getState().setActive("focus");
      store.getState().applyDocument(document("gone"));
      expect(store.getState().activeId).toBe("focus");
    });

    it("the active layout can be a preset that has no saved copy", () => {
      const store = createLayoutStore(memoryStorage());
      store.getState().applyDocument(document("markets"));
      expect(store.getState().activeId).toBe("markets");
    });

    it("an invalid saved layout leaves the preset in place and is reported", () => {
      const report = vi.fn();
      const store = createLayoutStore(memoryStorage(), report);
      store.getState().applyDocument(document("overview", { ...toWireLayout(OVERVIEW), items: "nope" }));
      expect(store.getState().layouts[0]).toEqual(OVERVIEW);
      expect(report).toHaveBeenCalledTimes(1);
    });
  });
});
