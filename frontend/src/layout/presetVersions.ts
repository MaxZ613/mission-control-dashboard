import { z } from "zod";
import { create } from "zustand";
import { isEdited } from "./manage";
import { PRESETS, presetVersion } from "./presets";
import { MAX_ITEMS, PRESET_IDS, WIDGET_ID, type Layout } from "./schema";

/**
 * SS: which version of each built-in your saved copy of it was made from, so the Layouts manager can tell "the default
 * gained a card since" (offer it) from "you removed that card" (leave it alone).
 *
 * Where it lives: on this computer (`localStorage`), beside the layouts' own "active layout" choice. The backend's layouts
 * document refuses unknown fields (`core/layouts.py`, extra="forbid") and none of the fields it keeps can carry it without
 * showing up somewhere (a layout's hint is its subtitle; a card's settings go to the card), so changing the backend for it
 * is a question for the planner (see the step report). Losing it (cleared site data, another computer) only means the
 * copy counts as "may be out of date" again: the manager offers the new cards once more, nothing changes on its own.
 *
 * When it is recorded:
 * - a preset's copy is first made (the preset goes from untouched to edited by any save): the built-in it came from;
 * - you take the offer ("Add new cards") or turn it down ("Keep as is"): the built-in as it is now;
 * - every later save of the copy adds the built-in's cards the copy had before that save (record ∪ (built-in ∩ the
 *   cards before)): a card of the built-in you had and then removed is yours to have removed, never offered back, even
 *   one you added by hand and removed again (review finding 3);
 * - a Reset forgets it (an untouched preset needs none).
 * A copy with nothing recorded (saved before this step) is "may be out of date": every built-in card it lacks is offered.
 * Its first save after this step makes a record the same way, marked unsure (`unsure`): it says which cards the copy
 * had, not which version it came from, so the manager keeps the "may have changed" wording until you answer (Add new
 * cards, Keep as is or Reset; review finding 2).
 */

export const PRESET_VERSIONS_KEY = "mc.preset-versions.v1";

/** One preset's record as stored: its widgets (checked one by one, review finding 5). */
const entrySchema = z.array(z.string().regex(WIDGET_ID)).max(MAX_ITEMS);
const presetIds: readonly string[] = PRESET_IDS;

type Known = Partial<Record<string, readonly string[]>>;
/** The presets whose record came from a copy saved before this step (true), not from a built-in version. */
type Unsure = Partial<Record<string, boolean>>;

interface PresetVersionsState {
  /** The built-in's version each preset's saved copy was made from (or last brought up to date with), by preset id. */
  known: Known;
  /** The records made from an old copy, not yet confirmed by an answer: the manager says "may have changed" for them. */
  unsure: Unsure;
  /** Records the built-in `id` as it is now (sure), or the given `widgets` (sure unless `unsure`). */
  record: (id: string, widgets?: readonly string[], unsure?: boolean) => void;
  /** Forgets the record for `id` (its copy was reset). */
  forget: (id: string) => void;
  /** Puts every record back as it was (a failed save's rollback). */
  restore: (known: Known, unsure?: Unsure) => void;
}

type Storage = Pick<globalThis.Storage, "getItem" | "setItem">;

function defaultStorage(): Storage | undefined {
  try {
    return globalThis.localStorage;
  } catch {
    return undefined;
  }
}

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/**
 * What storage holds. A missing, unreadable or malformed document is the same as none, and inside a good one each
 * preset's entry is read on its own: a bad entry (an unknown preset, a bad widget id) is dropped, the others are kept
 * (review finding 5). Nothing throws.
 */
function read(storage: Storage | undefined): { known: Known; unsure: Unsure } {
  const none = { known: {}, unsure: {} };
  try {
    const raw = storage?.getItem(PRESET_VERSIONS_KEY) ?? null;
    if (raw === null) return none;
    const doc: unknown = JSON.parse(raw);
    if (!isObject(doc) || doc["version"] !== 1 || !isObject(doc["known"])) return none;
    const known: Known = {};
    for (const [id, value] of Object.entries(doc["known"])) {
      const entry = entrySchema.safeParse(value);
      if (presetIds.includes(id) && entry.success) known[id] = entry.data;
    }
    const unsure: Unsure = {};
    const marked = doc["unsure"];
    if (Array.isArray(marked))
      for (const id of marked) if (typeof id === "string" && known[id] !== undefined) unsure[id] = true;
    return { known, unsure };
  } catch {
    return none;
  }
}

function write(storage: Storage | undefined, known: Known, unsure: Unsure): void {
  try {
    const marked = Object.keys(unsure).filter((id) => unsure[id] === true && known[id] !== undefined);
    storage?.setItem(PRESET_VERSIONS_KEY, JSON.stringify({ version: 1, known, unsure: marked }));
  } catch {
    /* storage may be full or blocked: the copy just counts as "may be out of date" next time */
  }
}

const without = <T>(record: Partial<Record<string, T>>, id: string): Partial<Record<string, T>> =>
  Object.fromEntries(Object.entries(record).filter(([key]) => key !== id));

/** The store (a factory so a test can have its own storage). */
export function createPresetVersions(storage: Storage | undefined = defaultStorage()) {
  return create<PresetVersionsState>()((set, get) => ({
    ...read(storage),
    record: (id, widgets, unsure = false) => {
      const preset = PRESETS.find((candidate) => candidate.id === id);
      if (preset === undefined) return;
      const known = {
        ...get().known,
        [id]: widgets === undefined ? presetVersion(preset) : [...new Set(widgets)].sort(),
      };
      const marks =
        unsure && widgets !== undefined ? { ...get().unsure, [id]: true } : without(get().unsure, id);
      set({ known, unsure: marks });
      write(storage, known, marks);
    },
    forget: (id) => {
      if (get().known[id] === undefined) return;
      const known = without(get().known, id);
      const unsure = without(get().unsure, id);
      set({ known, unsure });
      write(storage, known, unsure);
    },
    restore: (known, unsure = {}) => {
      if (known === get().known && unsure === get().unsure) return;
      set({ known, unsure });
      write(storage, known, unsure);
    },
  }));
}

/** Whether `id`'s record says which built-in version its copy came from (not none, not one made from an old copy). */
export const recordIsSure = (state: Pick<PresetVersionsState, "known" | "unsure">, id: string): boolean =>
  state.known[id] !== undefined && state.unsure[id] !== true;

const widgetsOf = (layout: Layout): Set<string> => new Set(layout.items.map((item) => item.widget));

export const usePresetVersions = createPresetVersions();

/**
 * After a layout operation (`before` → `after`): a preset whose copy was just made records the built-in it came from, and
 * a preset whose copy was just reset forgets its record. Any other save that changes a copy adds to its record the
 * built-in's cards the copy had before this save (review finding 3): a card removed now is yours to have removed and is
 * never offered back, while the cards it already lacked (maybe new to it) stay offered. A copy with no record (saved
 * before this step) gets one this way, marked unsure (review finding 2). Every other change leaves the records alone.
 */
export function notePresetCopies(
  before: readonly Layout[],
  after: readonly Layout[],
  versions: Pick<
    PresetVersionsState,
    "record" | "forget" | "known" | "unsure"
  > = usePresetVersions.getState(),
): void {
  for (const preset of PRESETS) {
    const was = before.find((layout) => layout.id === preset.id);
    const now = after.find((layout) => layout.id === preset.id);
    const wasEdited = was !== undefined && isEdited(was);
    const nowEdited = now !== undefined && isEdited(now);
    if (!wasEdited && nowEdited) versions.record(preset.id);
    else if (wasEdited && !nowEdited) versions.forget(preset.id);
    else if (wasEdited && nowEdited && was !== now) {
      const had = widgetsOf(was);
      const recorded = versions.known[preset.id];
      const seen = new Set([
        ...(recorded ?? []),
        ...presetVersion(preset).filter((widget) => had.has(widget)),
      ]);
      if (recorded === undefined) versions.record(preset.id, [...seen], true);
      else if (seen.size > new Set(recorded).size)
        versions.record(preset.id, [...seen], versions.unsure[preset.id] === true);
    }
  }
}
