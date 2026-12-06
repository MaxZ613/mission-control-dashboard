import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";
import { defaultReport, reportOnce, type Reporter } from "@/api/client";
import { getWidget } from "@/widgets/registry";
import { validateLayout } from "./geometry";
import { migrateV1toV2, type HeightLookup } from "./migrate";
import { DEFAULT_LAYOUT_ID, OVERVIEW, PRESETS } from "./presets";
import {
  layoutSchema,
  layoutV2Schema,
  PRESET_IDS,
  savedLayoutsSchema,
  type Layout,
  type LayoutsDocument,
} from "./schema";

export const SAVED_LAYOUTS_KEY = "mc.layouts.v1";
export const ACTIVE_LAYOUT_KEY = "mc.layout-active.v1";

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null;

/** `localStorage`, or nothing: reading it can throw (blocked site data, private windows). */
function readItem(storage: Pick<Storage, "getItem"> | undefined, key: string): string | null {
  try {
    return storage?.getItem(key) ?? null;
  } catch {
    return null;
  }
}

function defaultStorage(): Storage | undefined {
  try {
    return globalThis.localStorage;
  } catch {
    return undefined;
  }
}

function idOf(candidate: unknown): string {
  return isRecord(candidate) && typeof candidate["id"] === "string" ? candidate["id"] : "(no id)";
}

const PRESET_ID_SET: ReadonlySet<string> = new Set(PRESET_IDS);

/**
 * Widgets the app no longer has (widget improvements W0, 2026-11-22: `gcp`, GCP usage). A saved card of one is dropped
 * when the layouts load, so you never see a "Widget not available" card for it; the other cards keep their places. The
 * layouts file changes only with the next normal save, never at startup (stage 2's rule). A layout left with no cards
 * stays an empty layout, as any empty layout does (a preset's copy can be reset to the preset from its menu).
 */
export const REMOVED_WIDGETS: ReadonlySet<string> = new Set(["gcp"]);

/** `layout` without the cards of removed widgets (the same object when it has none). */
export function withoutRemovedWidgets(layout: Layout): Layout {
  if (!layout.items.some((item) => REMOVED_WIDGETS.has(item.widget))) return layout;
  return { ...layout, items: layout.items.filter((item) => !REMOVED_WIDGETS.has(item.widget)) };
}

/**
 * Saved layouts that hold a preset's id without being that preset's copy (`builtin` is not the id), mapped to the id each
 * one moves to. They were made by you before that preset existed: a layout named "Agents" saved before stage 3 has the
 * id `agents`, and would otherwise replace the Agents preset (review S3). Each moves to the first free `<id>-2`,
 * `<id>-3`, …, free among the presets and every id in the same list, so the same document always gives the same ids
 * (it is merged again on every refetch). The move is saved by the next save, like the stage 1 settings migration. Only
 * the backend's document needs it: an early build's local (version 1) layouts were all preset copies.
 */
export function presetIdMoves(entries: readonly unknown[]): Map<string, string> {
  const taken = new Set<string>([...PRESET_ID_SET, ...entries.map(idOf)]);
  const moves = new Map<string, string>();
  for (const entry of entries) {
    if (!isRecord(entry)) continue;
    const id = entry["id"];
    if (typeof id !== "string" || !PRESET_ID_SET.has(id) || entry["builtin"] === id || moves.has(id))
      continue;
    for (let n = 2; ; n += 1) {
      const next = `${id}-${String(n)}`;
      if (taken.has(next)) continue;
      taken.add(next);
      moves.set(id, next);
      break;
    }
  }
  return moves;
}

/**
 * `candidate` under its moved id (see presetIdMoves), or as it is. A preset's own copy (`builtin` is the id) never moves,
 * even when a layout of yours in the same document holds that id too (A8 review: both would land on `<id>-2`).
 */
function moved(candidate: unknown, moves: ReadonlyMap<string, string>): unknown {
  if (!isRecord(candidate) || candidate["builtin"] === candidate["id"]) return candidate;
  const next = moves.get(idOf(candidate));
  return next === undefined ? candidate : { ...candidate, id: next };
}

/**
 * The layouts the app starts with: the presets, with layouts from an early build's `mc.layouts.v1` (version 1, in
 * localStorage) migrated to version 2 and merged over them by id. A layout that fails the schema is reported once and the
 * preset of the same id stays. Nothing in storage can make this throw. (The layouts the backend holds come later, through
 * `mergeSavedLayouts`.)
 */
export function loadLayouts(
  storage: Pick<Storage, "getItem"> | undefined = defaultStorage(),
  report: Reporter = defaultReport,
  heights: HeightLookup = getWidget,
): Layout[] {
  const layouts = new Map(PRESETS.map((layout) => [layout.id, layout]));
  const raw = readItem(storage, SAVED_LAYOUTS_KEY);
  if (raw === null) return [...layouts.values()];

  let json: unknown;
  try {
    json = JSON.parse(raw);
  } catch {
    reportOnce(SAVED_LAYOUTS_KEY, "not JSON; the presets are used", report);
    return [...layouts.values()];
  }
  const saved = savedLayoutsSchema.safeParse(json);
  if (!saved.success) {
    reportOnce(SAVED_LAYOUTS_KEY, "unexpected shape; the presets are used", report);
    return [...layouts.values()];
  }
  // version 1 had no layouts of yours (stage 1 had no layout management): an entry with a preset's id IS that preset's
  // copy, so this path keeps overriding by id (presetIdMoves is for the backend's document only)
  for (const candidate of saved.data.layouts) {
    const parsed = layoutSchema.safeParse(candidate);
    const migrated = parsed.success ? layoutV2Schema.safeParse(migrateV1toV2(parsed.data, heights)) : null;
    if (migrated?.success === true && validateLayout(migrated.data).length === 0) {
      layouts.set(migrated.data.id, withoutRemovedWidgets(migrated.data));
      continue;
    }
    const id = idOf(candidate);
    const fallback = layouts.has(id) ? "the preset is used" : "it is ignored";
    reportOnce(`${SAVED_LAYOUTS_KEY} ${id}`, `failed the layout schema; ${fallback}`, report);
  }
  return [...layouts.values()];
}

/**
 * Merges the layouts the backend holds (`GET /api/layouts`) into `base`: a saved layout replaces the one with its id (a
 * preset's saved copy overrides the preset, plan D3) and a new id is added after the others. A saved layout that fails the
 * schema or has overlapping cards is reported once (no values in the message) and the layout it would have replaced
 * stays; a new id that fails is ignored. Cards of removed widgets are dropped (`REMOVED_WIDGETS`).
 */
export function mergeSavedLayouts(
  base: readonly Layout[],
  document: LayoutsDocument,
  report: Reporter = defaultReport,
): Layout[] {
  const layouts = new Map(base.map((layout) => [layout.id, layout]));
  const moves = presetIdMoves(document.layouts);
  for (const original of document.layouts) {
    const candidate = moved(original, moves);
    const parsed = layoutV2Schema.safeParse(isRecord(candidate) ? { ...candidate, version: 2 } : candidate);
    if (parsed.success && validateLayout(parsed.data).length === 0) {
      layouts.set(parsed.data.id, withoutRemovedWidgets(parsed.data));
      continue;
    }
    const id = idOf(candidate);
    const fallback = layouts.has(id) ? "the preset is used" : "it is ignored";
    reportOnce(`/api/layouts ${id}`, `failed the layout schema; ${fallback}`, report);
  }
  return [...layouts.values()];
}

export interface LayoutState {
  /** Presets plus saved layouts. */
  layouts: Layout[];
  activeId: string;
  /** Switches layout (remembered on this machine). Nothing saves it to the backend until stage 2's layout management. */
  setActive: (id: string) => void;
  /** Merges the backend's layouts in; its `active` layout becomes the active one when it exists (else the local choice stays). */
  applyDocument: (document: LayoutsDocument) => void;
}

/** The layout store. `persist` keeps only the active id; an id that no longer exists falls back to Overview. */
export function createLayoutStore(
  storage: Pick<Storage, "getItem" | "setItem" | "removeItem"> | undefined = defaultStorage(),
  report: Reporter = defaultReport,
  heights: HeightLookup = getWidget,
) {
  const layouts = loadLayouts(storage, report, heights);
  return create<LayoutState>()(
    persist(
      (set, get) => ({
        layouts,
        activeId: DEFAULT_LAYOUT_ID,
        setActive: (id) => {
          if (get().layouts.some((layout) => layout.id === id)) set({ activeId: id });
        },
        applyDocument: (document) => {
          const { layouts: current, activeId } = get();
          const merged = mergeSavedLayouts(current, document, report);
          const wanted =
            document.active === null
              ? null
              : (presetIdMoves(document.layouts).get(document.active) ?? document.active);
          const nextActive =
            wanted !== null && merged.some((layout) => layout.id === wanted) ? wanted : activeId;
          // Nothing saved (the usual first run) changes nothing: no state update, so nothing is written to storage either.
          const same =
            merged.length === current.length && merged.every((layout, index) => layout === current[index]);
          if (same && nextActive === activeId) return;
          set({ layouts: merged, activeId: nextActive });
        },
      }),
      {
        name: ACTIVE_LAYOUT_KEY,
        version: 1,
        storage: createJSONStorage(() => ({
          getItem: (name) => readItem(storage, name),
          setItem: (name, value) => {
            try {
              storage?.setItem(name, value);
            } catch {
              /* storage may be full or blocked: the choice just is not remembered */
            }
          },
          removeItem: (name) => {
            try {
              storage?.removeItem(name);
            } catch {
              /* nothing to remove */
            }
          },
        })),
        partialize: (state) => ({ activeId: state.activeId }),
        merge: (persisted, current) => {
          const id = isRecord(persisted) ? persisted["activeId"] : undefined;
          const known = typeof id === "string" && current.layouts.some((layout) => layout.id === id);
          return { ...current, activeId: known ? id : current.activeId };
        },
      },
    ),
  );
}

export const useLayoutStore = createLayoutStore();

/** The layout to show: the active one, or Overview if the active id vanished. */
export function selectActiveLayout(state: LayoutState): Layout {
  return (
    state.layouts.find((layout) => layout.id === state.activeId) ??
    state.layouts.find((layout) => layout.id === DEFAULT_LAYOUT_ID) ??
    OVERVIEW
  );
}
