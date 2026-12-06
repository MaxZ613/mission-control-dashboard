import { describe, expect, it } from "vitest";
import { addPresetCards, newPresetCards, resetPreset, type LayoutsState } from "./manage";
import { OVERVIEW, PRESETS, presetVersion } from "./presets";
import { createPresetVersions, notePresetCopies, PRESET_VERSIONS_KEY, recordIsSure } from "./presetVersions";
import { validateLayout } from "./geometry";
import type { Layout } from "./schema";

/** A Map-backed storage; `broken` makes every call throw (blocked site data). */
function memory(initial: Record<string, string> = {}, broken = false) {
  const data = new Map(Object.entries(initial));
  return {
    data,
    getItem: (key: string) => {
      if (broken) throw new Error("blocked");
      return data.get(key) ?? null;
    },
    setItem: (key: string, value: string) => {
      if (broken) throw new Error("blocked");
      data.set(key, value);
    },
  };
}

const without = (layout: Layout, ...widgets: string[]): Layout => ({
  ...layout,
  items: layout.items.filter((item) => !widgets.includes(item.widget)),
});
const state = (...layouts: Layout[]): LayoutsState => ({
  layouts: PRESETS.map((preset) => layouts.find((layout) => layout.id === preset.id) ?? preset),
  activeId: "overview",
});
const overviewOf = (s: LayoutsState) => s.layouts.find((layout) => layout.id === "overview") as Layout;

describe("a built-in's version", () => {
  it("is its cards' widgets, sorted, each once: moving a card is not a new version, adding one is", () => {
    expect(presetVersion(OVERVIEW)).toEqual([...OVERVIEW.items.map((item) => item.widget)].sort());
    const moved = { items: OVERVIEW.items.map((item) => ({ ...item, y: item.y + 1 })) };
    expect(presetVersion(moved)).toEqual(presetVersion(OVERVIEW));
    expect(presetVersion(without(OVERVIEW, "git"))).not.toEqual(presetVersion(OVERVIEW));
  });
});

describe("the recorded versions", () => {
  it("record the built-in as it is now, survive a reload, and forget on request", () => {
    const storage = memory();
    const versions = createPresetVersions(storage);
    versions.getState().record("overview");
    expect(versions.getState().known["overview"]).toEqual(presetVersion(OVERVIEW));
    expect(createPresetVersions(storage).getState().known).toEqual({ overview: presetVersion(OVERVIEW) });
    versions.getState().forget("overview");
    expect(createPresetVersions(storage).getState().known).toEqual({});
  });

  it("record a given list of cards (sorted) and restore a whole set, both kept on a reload", () => {
    const storage = memory();
    const versions = createPresetVersions(storage);
    versions.getState().record("focus", ["tests", "log"]);
    expect(createPresetVersions(storage).getState().known).toEqual({ focus: ["log", "tests"] });
    versions.getState().restore({ markets: ["news"] });
    expect(createPresetVersions(storage).getState().known).toEqual({ markets: ["news"] });
  });

  it("ignore an id that is not a preset", () => {
    const versions = createPresetVersions(memory());
    versions.getState().record("mine");
    expect(versions.getState().known).toEqual({});
  });

  it.each([
    ["not JSON", "{"],
    ["the wrong shape", JSON.stringify({ version: 2, known: {} })],
    ["a bad widget id", JSON.stringify({ version: 1, known: { overview: ["NOT OK"] } })],
    ["an unknown preset", JSON.stringify({ version: 1, known: { mine: ["system"] } })],
  ])("read %s as nothing recorded", (_, raw) => {
    expect(createPresetVersions(memory({ [PRESET_VERSIONS_KEY]: raw })).getState().known).toEqual({});
  });

  it("read each preset's entry on its own: a bad entry is dropped, the good ones are kept (review finding 5)", () => {
    const raw = JSON.stringify({
      version: 1,
      known: { overview: ["NOT OK"], focus: ["log", "tests"], mine: ["system"], markets: "news" },
      unsure: ["focus", "overview", 7],
    });
    const versions = createPresetVersions(memory({ [PRESET_VERSIONS_KEY]: raw })).getState();
    expect(versions.known).toEqual({ focus: ["log", "tests"] });
    // an unsure mark is kept only beside a good entry
    expect(versions.unsure).toEqual({ focus: true });
  });

  it("mark a record made from an old copy unsure until it is recorded again, kept on a reload (review finding 2)", () => {
    const storage = memory();
    const versions = createPresetVersions(storage);
    expect(recordIsSure(versions.getState(), "focus")).toBe(false); // nothing recorded
    versions.getState().record("focus", ["tests", "log"], true);
    expect(recordIsSure(versions.getState(), "focus")).toBe(false);
    expect(createPresetVersions(storage).getState().unsure).toEqual({ focus: true });
    versions.getState().record("focus"); // Add new cards or Keep as is
    expect(recordIsSure(versions.getState(), "focus")).toBe(true);
    expect(createPresetVersions(storage).getState().unsure).toEqual({});
    versions.getState().record("focus", ["log"], true);
    versions.getState().forget("focus"); // Reset
    expect(createPresetVersions(storage).getState()).toMatchObject({ known: {}, unsure: {} });
  });

  it("never throw when storage is blocked (the record just lives until the page closes)", () => {
    const versions = createPresetVersions(memory({}, true));
    expect(versions.getState().known).toEqual({});
    versions.getState().record("focus");
    expect(versions.getState().known["focus"]).toBeDefined();
  });
});

describe("noting preset copies after a save", () => {
  const recorder = (
    known: Partial<Record<string, readonly string[]>> = {},
    unsure: Partial<Record<string, boolean>> = {},
  ) => {
    const log: string[] = [];
    return {
      log,
      known,
      unsure,
      record: (id: string, widgets?: readonly string[], doubt?: boolean) =>
        log.push(
          widgets === undefined
            ? `record ${id}`
            : `record ${id} ${[...widgets].sort().join(",")}${doubt === true ? " (unsure)" : ""}`,
        ),
      forget: (id: string) => log.push(`forget ${id}`),
    };
  };

  it("records a preset whose copy was just made, forgets one just reset, and leaves the rest", () => {
    const versions = recorder();
    const edited = without(OVERVIEW, "news");
    notePresetCopies(state().layouts, state(edited).layouts, versions);
    expect(versions.log).toEqual(["record overview"]);
    // saving the copy again (another card removed) keeps what was recorded
    const recorded = recorder({ overview: presetVersion(OVERVIEW) });
    notePresetCopies(state(edited).layouts, state(without(OVERVIEW, "news", "hn")).layouts, recorded);
    expect(recorded.log).toEqual([]);
    notePresetCopies(state(edited).layouts, state().layouts, recorded);
    expect(recorded.log).toEqual(["forget overview"]);
  });

  it("a copy with no record that a save changes records the cards it still had: a card removed now is not offered back", () => {
    const versions = recorder();
    const old = without(OVERVIEW, "git"); // saved before this step, before the built-in gained Git
    notePresetCopies(state(old).layouts, state(without(OVERVIEW, "git", "weather")).layouts, versions);
    const had = presetVersion(OVERVIEW).filter((widget) => widget !== "git");
    // marked unsure: it says which cards the copy had, not which version it came from (review finding 2)
    expect(versions.log).toEqual([`record overview ${had.join(",")} (unsure)`]);
    // so Git (maybe new) is still offered and Weather (removed now) is not
    expect(newPresetCards(without(OVERVIEW, "git", "weather"), had).map((item) => item.widget)).toEqual([
      "git",
    ]);
  });

  it("every save adds the built-in's cards the copy had before it: a card added by hand and removed again is not offered back (review finding 3)", () => {
    const old = presetVersion(without(OVERVIEW, "git")); // recorded from a built-in without Git
    const lacking = without(OVERVIEW, "git", "weather"); // the copy: no Git yet, Weather removed
    const withGit = without(OVERVIEW, "weather"); // Git added by hand
    // adding Git: the copy did not have it before this save, so the record stays
    const adding = recorder({ overview: old });
    notePresetCopies(state(lacking).layouts, state(withGit).layouts, adding);
    expect(adding.log).toEqual([]);
    // removing it again: it was on the copy before this save, so it joins the record (and is never offered back)
    const removing = recorder({ overview: old });
    notePresetCopies(state(withGit).layouts, state(lacking).layouts, removing);
    const both = [...new Set([...old, "git"])].sort();
    expect(removing.log).toEqual([`record overview ${both.join(",")}`]);
    expect(newPresetCards(lacking, both)).toEqual([]);
  });

  it("adding to an unsure record keeps it unsure", () => {
    const old = presetVersion(without(OVERVIEW, "git", "weather"));
    const versions = recorder({ overview: old }, { overview: true });
    notePresetCopies(
      state(without(OVERVIEW, "git")).layouts,
      state(without(OVERVIEW, "git", "weather")).layouts,
      versions,
    );
    const now = [...new Set([...old, "weather"])].sort();
    expect(versions.log).toEqual([`record overview ${now.join(",")} (unsure)`]);
  });

  it("an unchanged copy with no record records nothing", () => {
    const versions = recorder();
    const old = without(OVERVIEW, "git");
    const layouts = state(old).layouts;
    notePresetCopies(layouts, layouts, versions);
    expect(versions.log).toEqual([]);
  });
});

describe("new built-in cards", () => {
  const before = presetVersion(without(OVERVIEW, "git")); // the version the copy was made from: no Git card yet

  it("are the built-in's cards the copy lacks and that are not in the version it was made from", () => {
    const copy = without(OVERVIEW, "git", "news"); // news removed by you; git added to the built-in since
    expect(newPresetCards(copy, before).map((item) => item.widget)).toEqual(["git"]);
  });

  it("a card you removed after the version was recorded is not offered back", () => {
    const copy = without(OVERVIEW, "hn");
    expect(newPresetCards(copy, presetVersion(OVERVIEW))).toEqual([]);
  });

  it("with no recorded version (saved before this step) every card the copy lacks is offered", () => {
    const copy = without(OVERVIEW, "git", "news");
    expect(newPresetCards(copy, undefined).map((item) => item.widget)).toEqual(["git", "news"]);
  });

  it("none for an untouched preset or a layout of yours", () => {
    expect(newPresetCards(OVERVIEW, undefined)).toEqual([]);
    const yours: Layout = { ...without(OVERVIEW, "git"), id: "mine", name: "Mine", builtin: undefined };
    expect(newPresetCards(yours, undefined)).toEqual([]);
  });

  it("Add new cards adds only those, at the built-in's size in free space, and moves nothing", () => {
    // the copy was made before the built-in gained Git: the right half of the middle row is free
    const copy = without(OVERVIEW, "git");
    const result = addPresetCards(state(copy), "overview", before);
    expect(result.ok).toBe(true);
    if (!result.ok) return;
    expect(result.added).toEqual(["git"]);
    const next = overviewOf(result.state);
    // every card that was there is where it was
    for (const item of copy.items) expect(next.items).toContainEqual(item);
    const git = next.items.find((item) => item.widget === "git");
    const builtin = OVERVIEW.items.find((item) => item.widget === "git");
    expect(git).toMatchObject({ id: "git-1", w: builtin?.w, h: builtin?.h, x: 6, y: 4 });
    expect(validateLayout(next)).toEqual([]);
    expect(next.items).toHaveLength(copy.items.length + 1);
  });

  it("an id already taken gets a fresh one; a full row goes below the last card", () => {
    const crowded: Layout = {
      ...OVERVIEW,
      items: [{ id: "git-1", widget: "system", x: 0, y: 0, w: 12, h: 4 }],
    };
    const result = addPresetCards(state(crowded), "overview", ["system"], () => "abc123");
    if (!result.ok) throw new Error(result.error);
    const added = overviewOf(result.state).items.slice(1);
    expect(added.map((item) => item.id)).toContain("git-abc123");
    expect(validateLayout(overviewOf(result.state))).toEqual([]);
    expect(added.every((item) => item.y >= 4)).toBe(true);
  });

  it("nothing new: the same state comes back; an unknown id is refused", () => {
    const copy = without(OVERVIEW, "hn");
    const s = state(copy);
    const same = addPresetCards(s, "overview", presetVersion(OVERVIEW));
    expect(same).toMatchObject({ ok: true, added: [] });
    expect(same.ok && same.state).toBe(s);
    expect(addPresetCards(s, "gone", undefined)).toEqual({
      ok: false,
      error: "That layout no longer exists.",
    });
  });

  it("refuses to go past the most cards a layout holds", () => {
    const full: Layout = {
      ...OVERVIEW,
      items: Array.from({ length: 40 }, (_, i) => ({
        id: `system-${String(i)}`,
        widget: "system",
        x: 0,
        y: i,
        w: 1,
        h: 1,
      })),
    };
    const result = addPresetCards(state(full), "overview", undefined);
    expect(result).toEqual({ ok: false, error: "A layout holds up to 40 cards. Remove one to make room." });
  });

  it("Reset is unchanged: it puts the built-in back", () => {
    const copy = without(OVERVIEW, "git");
    const result = resetPreset(state(copy), "overview");
    expect(result.ok && overviewOf(result.state)).toBe(OVERVIEW);
  });
});
