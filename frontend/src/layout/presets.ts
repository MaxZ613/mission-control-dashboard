import type { LayoutItemV2, LayoutV2, PresetId } from "./schema";

/** `{ widget-1 at x, y, w by h }`: the id is `<widget>-1` because a preset shows each widget once. */
const card = (widget: string, x: number, y: number, w: number, h: number): LayoutItemV2 => ({
  id: `${widget}-1`,
  widget,
  x,
  y,
  w,
  h,
});

/**
 * Plan §5's three presets with explicit positions (stage 2 plan §3.1). They are designed to pack without ragged gaps:
 * every card in a row is as tall as its neighbours, and every row fills the 12 columns. Row heights are in rows of the
 * grid (80 px comfortable, 64 px compact). `src/layout/layout.test.tsx` runs `validateLayout` on each and checks that no
 * cell of the covered area is empty.
 */
export const OVERVIEW: LayoutV2 = {
  id: "overview",
  name: "Overview",
  hint: "Everything at a glance",
  version: 2,
  builtin: "overview",
  items: [
    card("system", 0, 0, 5, 4),
    card("weather", 5, 0, 3, 4),
    card("markets", 8, 0, 4, 4),
    // wi-c: Deadlines and the new Git and projects card share the middle row half and half; Hacker News moved down
    // beside the log (both 6 rows tall), so every row still fills the 12 columns.
    card("deadlines", 0, 4, 6, 6),
    card("git", 6, 4, 6, 6),
    card("hn", 0, 10, 4, 6),
    card("log", 4, 10, 8, 6),
    card("news", 0, 16, 12, 2),
  ],
};

const FOCUS: LayoutV2 = {
  id: "focus",
  name: "Focus",
  hint: "Deadlines and agents front and centre",
  version: 2,
  builtin: "focus",
  items: [
    card("deadlines", 0, 0, 4, 6),
    card("log", 4, 0, 8, 6),
    card("stages", 0, 6, 6, 5), // wi-e (W4): stage progress below, in the row the removed GCP card left
    card("tests", 6, 6, 6, 5), // wi-d (W3): build and test health beside it (planner's placement at merge)
  ],
};

const MARKETS: LayoutV2 = {
  id: "markets",
  name: "Markets",
  hint: "Prices and the news",
  version: 2,
  builtin: "markets",
  items: [card("markets", 0, 0, 8, 4), card("weather", 8, 0, 4, 4), card("news", 0, 4, 12, 2)],
};

/** Stage 3 (A3): the agents widgets and the pipeline log. The sidebar's "Agents" entry opens it (not the Layouts list). */
export const AGENTS: LayoutV2 = {
  id: "agents",
  name: "Agents",
  hint: "Live agents, usage and what needs you",
  version: 2,
  builtin: "agents",
  items: [
    card("agents-status", 0, 0, 8, 6),
    card("agents-attention", 8, 0, 4, 6),
    card("agents-usage", 0, 6, 5, 5),
    card("log", 5, 6, 7, 5),
  ],
};

export const PRESETS: readonly LayoutV2[] = [OVERVIEW, FOCUS, MARKETS, AGENTS];

/**
 * SS: a built-in's version, as what tells "the default changed" from "you removed that card": the widgets on its cards,
 * sorted, each once (a preset shows each widget once). Moving or resizing a built-in's cards is not a new version; adding
 * or removing one is. Recorded for a preset's saved copy by `presetVersions.ts`.
 */
export function presetVersion(preset: Pick<LayoutV2, "items">): string[] {
  return [...new Set(preset.items.map((item) => item.widget))].sort();
}

/** The preset the sidebar shows as its own "Agents" entry instead of a row under "Layouts". */
export const AGENTS_LAYOUT_ID: PresetId = "agents";

export const DEFAULT_LAYOUT_ID: PresetId = OVERVIEW.id as PresetId;
