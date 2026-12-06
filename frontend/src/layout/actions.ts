import type { QueryClient } from "@tanstack/react-query";
import { create } from "zustand";
import { ApiError } from "@/api/client";
import { buildDocument, LAYOUTS_KEY, saveLayouts } from "./api";
import {
  addPresetCards,
  createLayout,
  deleteLayout,
  duplicateLayout,
  moveLayout,
  renameLayout,
  reorderLayouts,
  replaceLayout,
  resetPreset,
  restoreLayout,
  savableLayouts,
  setActiveLayout,
  type LayoutsState,
  type OpResult,
  type Removed,
} from "./manage";
import { materializeState, typeLevelSettings } from "./materialize";
import type { Layout, LayoutsDocument } from "./schema";
import { sameItems } from "./edit/moves";
import { notePresetCopies, usePresetVersions } from "./presetVersions";
import { presetIdMoves, useLayoutStore } from "./store";

/** The sentence for a failed save: the backend's own words (they never contain a layout), or why it could not be asked. */
export function layoutSaveError(error: unknown, undone: boolean): string {
  const tail = undone ? " The change was undone." : "";
  if (error instanceof ApiError && error.status === 422)
    return `The backend refused your layouts${error.error === null ? "" : ` (${error.error})`}.${tail}`;
  if (error instanceof ApiError) return `Couldn't save your layouts: ${error.message}.${tail}`;
  return `Couldn't save your layouts.${tail}`;
}

interface NoticeState {
  /** The last failed save, shown near the sidebar until dismissed or until a save works. */
  error: string | null;
  setError: (error: string | null) => void;
}

export const useLayoutNotice = create<NoticeState>()((set) => ({
  error: null,
  setError: (error) => {
    set({ error });
  },
}));

export type Saver = typeof saveLayouts;

type Store = Pick<typeof useLayoutStore, "getState" | "setState">;

const LOADING = "Your layouts are still loading. Try again in a moment.";

/**
 * The layout operations. Each one changes the store at once (an optimistic update) and then sends the **whole** document
 * (`PUT /api/layouts`) through a single serial queue: only one request is in flight, and edits made meanwhile ride along
 * in the next one (the queue always sends the store's latest state, so a late request can never overwrite a newer one).
 * When a request fails, the store goes back to the last state the backend confirmed and an error is shown: nothing is
 * lost silently, and a failed save never leaves a layout that only exists on screen. The active layout is kept if it
 * still exists (switching layouts is never undone by a failed save of something else).
 */
export function createLayoutActions(
  client: QueryClient,
  store: Store = useLayoutStore,
  save: Saver = saveLayouts,
) {
  const notice = useLayoutNotice;
  let confirmed: LayoutsState | null = null;
  /**
   * SS (review finding 3): the preset version records that saves not yet confirmed changed, with the value each had
   * before them. A failed save puts those back with the layouts; records changed in other ways (Keep as is, Add new
   * cards once its save was confirmed) are left alone.
   */
  let unconfirmedRecords = new Map<string, { widgets: readonly string[] | undefined; unsure: boolean }>();
  const q = { running: false, dirty: false };
  const pending = (): boolean => q.dirty;
  /** True when something other than the active layout changed since the last confirmed save. */
  let layoutsChanged = false;

  /**
   * Entries of the backend's document that the store could not take (they failed the schema or overlap, so the preset
   * or nothing is shown for them). They are sent back untouched, so saving something else never erases them. Found once,
   * from the document that was loaded, as the entries whose id the store does not hold as a saved layout.
   */
  let kept: unknown[] | null = null;
  const keptEntries = (layouts: readonly Layout[]): unknown[] => {
    if (kept === null) {
      const loaded = client.getQueryData<LayoutsDocument>(LAYOUTS_KEY);
      const entries = loaded?.layouts ?? [];
      // an entry the store holds under a new id (it had a preset's id, review S3) is saved under that id, not kept
      const moves = presetIdMoves(entries);
      const held = new Set(savableLayouts(layouts).map((layout) => layout.id));
      kept = entries.filter((entry) => {
        const id = (entry as { id?: unknown } | null)?.id;
        if (typeof id !== "string" || held.has(id)) return false;
        const next = moves.get(id);
        return next === undefined || !held.has(next);
      });
    }
    const held = new Set(savableLayouts(layouts).map((layout) => layout.id));
    return kept.filter((entry) => !held.has((entry as { id: string }).id));
  };

  const snapshot = (): LayoutsState => {
    const { layouts, activeId } = store.getState();
    return { layouts, activeId };
  };

  const flush = async (): Promise<void> => {
    if (q.running) {
      q.dirty = true;
      return;
    }
    q.running = true;
    try {
      do {
        q.dirty = false;
        const sent = snapshot();
        const sentRecords = unconfirmedRecords;
        unconfirmedRecords = new Map();
        const changed = layoutsChanged;
        layoutsChanged = false;
        try {
          const document = buildDocument(savableLayouts(sent.layouts), sent.activeId);
          await save(client, { ...document, layouts: [...document.layouts, ...keptEntries(sent.layouts)] });
          confirmed = sent;
          notice.getState().setError(null);
        } catch (error: unknown) {
          q.dirty = false;
          // Layout changes made while this request was in flight go back too (they were never confirmed).
          const undone = changed || layoutsChanged;
          layoutsChanged = false;
          if (confirmed !== null) {
            const now = store.getState();
            const keep = confirmed.layouts.some((layout) => layout.id === now.activeId);
            store.setState({
              layouts: [...confirmed.layouts],
              activeId: keep ? now.activeId : confirmed.activeId,
            });
          }
          // SS (review finding 3): the version records these saves changed go back with the layouts (oldest value wins)
          const undo = new Map([...unconfirmedRecords, ...sentRecords]);
          unconfirmedRecords = new Map();
          if (undo.size > 0) {
            const versions = usePresetVersions.getState();
            const known = { ...versions.known };
            const unsure = { ...versions.unsure };
            for (const [id, value] of undo) {
              known[id] = value.widgets;
              unsure[id] = value.unsure;
            }
            versions.restore(
              Object.fromEntries(Object.entries(known).filter(([, value]) => value !== undefined)),
              Object.fromEntries(
                Object.entries(unsure).filter(([key, value]) => value === true && known[key] !== undefined),
              ),
            );
          }
          // An active-layout-only failure loses nothing: the choice stays on this machine.
          notice.getState().setError(layoutSaveError(error, undone));
        }
      } while (pending());
    } finally {
      q.running = false;
    }
  };

  /** Runs `op` on the store's state, applies it and queues the save. A refused operation changes nothing. */
  const run = <E>(op: (state: LayoutsState) => OpResult<E>, changesLayouts = true): OpResult<E> => {
    if (client.getQueryData(LAYOUTS_KEY) === undefined) return { ok: false, error: LOADING };
    const before = snapshot();
    const outcome = op(before);
    if (!outcome.ok) return outcome;
    if (outcome.state === before) return outcome;
    // A save writes each saved layout's cards' settings in (the stage 1 migration: cards without settings take the
    // type-level ones), so the store, the backend's union and the cards agree whatever the default becomes later.
    const state = changesLayouts ? materializeState(outcome.state, typeLevelSettings(client)) : outcome.state;
    const result = { ...outcome, state };
    confirmed ??= before;
    keptEntries(before.layouts);
    // SS: a preset's copy made by this save records the built-in it came from; a reset copy forgets it
    if (changesLayouts) {
      const was = usePresetVersions.getState();
      notePresetCopies(before.layouts, result.state.layouts);
      const now = usePresetVersions.getState();
      for (const id of new Set([...Object.keys(was.known), ...Object.keys(now.known)]))
        if (
          (was.known[id] !== now.known[id] || was.unsure[id] !== now.unsure[id]) &&
          !unconfirmedRecords.has(id)
        )
          unconfirmedRecords.set(id, { widgets: was.known[id], unsure: was.unsure[id] === true });
    }
    store.setState({ layouts: [...result.state.layouts], activeId: result.state.activeId });
    if (changesLayouts) layoutsChanged = true;
    void flush();
    return result;
  };

  const idle = async (): Promise<void> => {
    while (q.running) await new Promise((resolve) => setTimeout(resolve, 0));
  };

  return {
    create: (name: string, from?: string) => run((state) => createLayout(state, name, from)),
    rename: (id: string, name: string) => run((state) => renameLayout(state, id, name)),
    duplicate: (id: string) => run((state) => duplicateLayout(state, id)),
    remove: (id: string) => run((state) => deleteLayout(state, id)),
    restore: (removed: Removed) => run((state) => restoreLayout(state, removed)),
    reorder: (ids: readonly string[]) => run((state) => reorderLayouts(state, ids)),
    move: (id: string, step: -1 | 1) => run((state) => moveLayout(state, id, step)),
    reset: (id: string) => run((state) => resetPreset(state, id)),
    activate: (id: string) => run((state) => setActiveLayout(state, id), false),
    /** Saves a changed copy of a layout (for edit mode's Done). */
    replace: (layout: Layout) => run((state) => replaceLayout(state, layout)),
    /**
     * Edit mode's Done: saves a changed copy of a layout through the queue and resolves once it is settled. Resolves
     * `{ ok: false, error }` (the store is back at the last confirmed state, the draft is the caller's to keep) when the
     * save failed or was refused, so a later failed operation can never roll back past this edit.
     */
    commit: async (layout: Layout): Promise<{ ok: true } | { ok: false; error: string }> => {
      // An earlier operation still in flight settles first: if it fails, its rollback must not swallow this edit.
      await idle();
      const result = run((state) => replaceLayout(state, layout));
      if (!result.ok) return { ok: false, error: result.error };
      await idle();
      const held = store.getState().layouts.find((candidate) => candidate.id === layout.id);
      const expected =
        materializeState({ layouts: [layout], activeId: layout.id }, typeLevelSettings(client)).layouts[0] ??
        layout;
      if (held !== undefined && sameItems(held.items, expected.items)) return { ok: true };
      // The draft is the caller's and is kept, so "undone" would mislead.
      const why = notice.getState().error?.replace(/ The change was undone.$/, "");
      return { ok: false, error: `${why ?? "Couldn't save the layout."} Your changes are still here.` };
    },
    /**
     * SS, the Layouts manager's "Add new cards": adds to a preset's saved copy the built-in's cards that are new to it
     * (nothing removed or moved) and saves. Once the save is confirmed the copy is up to date with the built-in, so the
     * offer goes; a failed save leaves the offer (and the error) standing.
     */
    addPresetCards: async (id: string): Promise<{ ok: true } | { ok: false; error: string }> => {
      await idle();
      const known = usePresetVersions.getState().known[id];
      const result = run((state) => addPresetCards(state, id, known));
      if (!result.ok) return result;
      await idle();
      const held = store.getState().layouts.find((candidate) => candidate.id === id);
      const widgets = new Set(held?.items.map((item) => item.widget));
      if (!result.added.every((widget) => widgets.has(widget)))
        return { ok: false, error: notice.getState().error ?? "Couldn't save the layout." };
      usePresetVersions.getState().record(id);
      return { ok: true };
    },
    /** Resolves when nothing is queued or in flight (tests and `beforeunload` use it). */
    settled: idle,
  };
}

export type LayoutActions = ReturnType<typeof createLayoutActions>;

const perClient = new WeakMap<QueryClient, LayoutActions>();

/** One set of actions (and so one queue) per query client, shared by every component that uses them. */
export function layoutActionsFor(client: QueryClient): LayoutActions {
  let actions = perClient.get(client);
  if (actions === undefined) {
    actions = createLayoutActions(client);
    perClient.set(client, actions);
  }
  return actions;
}
