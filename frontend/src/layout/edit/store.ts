import { create } from "zustand";
import { stackForNarrow } from "../geometry";
import { randomTail } from "../manage";
import { COLUMNS, MAX_ITEMS, type LayoutItem } from "../schema";
import {
  carryOf,
  firstFreeSpot,
  moveStep,
  movedText,
  placeText,
  resizeStep,
  sameItems,
  settle,
  titleOf,
  widgetMin,
  type Carry,
  type Direction,
  type MinOf,
} from "./moves";

/** The most steps Undo can go back (older ones fall off). */
export const HISTORY_LIMIT = 100;

/** A card the grid should scroll to, highlight and focus; `n` makes it a new request each time. */
export interface Added {
  id: string;
  n: number;
}

/** The card just removed, for the "removed · Undo" toast; `n` makes a second removal of the same card a new toast. */
export interface Removed {
  id: string;
  title: string;
  n: number;
}

export interface EditState {
  editing: boolean;
  /** The layout being edited. */
  layoutId: string | null;
  /** The cards as they were when editing began (what Cancel restores and what "changed" is measured against). */
  baseline: readonly LayoutItem[];
  /** The cards as edited. The grid draws these while editing. */
  draft: readonly LayoutItem[];
  /** Earlier drafts, newest last (Undo). */
  past: readonly (readonly LayoutItem[])[];
  /** Drafts Undo stepped back from (Redo); any new change clears it. */
  future: readonly (readonly LayoutItem[])[];
  /** A card picked up with the keyboard: not in the history until it is dropped. */
  carry: Carry | null;
  /** True while Done's save is in flight: the grid stops taking changes. */
  saving: boolean;
  removed: Removed | null;
  /** The card the picker just added (the grid takes it and clears it). */
  added: Added | null;
  /** Set when editing ends: the Edit layout button takes focus back (and clears it). */
  returnFocus: boolean;
  /** The live region's text; `n` makes the same sentence twice in a row announce twice. */
  announcement: { text: string; n: number };

  /** Starts editing `layoutId` from `items` (put in reading order, so the tab order follows what the eye reads). */
  begin: (layoutId: string, items: readonly LayoutItem[]) => void;
  /** Leaves edit mode and forgets everything. */
  end: () => void;
  /** Makes `next` the draft (a mouse drop or a resize), keeping the old one for Undo. Returns whether anything changed. */
  commit: (next: readonly LayoutItem[]) => boolean;
  undo: () => void;
  redo: () => void;
  /** Removes a card and floats the rest up; undoable. */
  remove: (id: string) => void;
  /**
   * Adds a card of `widget` at its default `size` in the first free spot, then floats everything up; one undo step.
   * Returns the new card, or null when the layout already holds the most cards (or a card is picked up).
   */
  add: (widget: string, size: { w: number; h: number }) => LayoutItem | null;
  /** Asks the grid to scroll to, highlight and focus a card (the picker does this once it has closed). */
  reveal: (id: string) => void;
  clearAdded: () => void;
  /** Replaces the draft (Reset to default); undoable. */
  replace: (next: readonly LayoutItem[]) => void;
  /** Gives one card its own settings (the settings dialog while editing); one undo step. False when nothing changed. */
  setItemSettings: (id: string, settings: Record<string, unknown>) => boolean;
  setSaving: (saving: boolean) => void;
  announce: (text: string) => void;
  clearRemoved: () => void;
  takeReturnFocus: () => boolean;

  pickUp: (id: string) => void;
  /** Moves (or, with `resize`, resizes) the picked-up card one step. */
  carryStep: (direction: Direction, resize: boolean, minOf?: MinOf) => void;
  /** Puts the card down where it is; one history step for the whole carry. */
  drop: () => void;
  /** Puts everything back as it was before the pick-up. */
  cancelCarry: () => void;
}

const noAnnouncement = { text: "", n: 0 };

/** The edit store (a factory so a test can have its own). */
export function createEditStore() {
  return create<EditState>()((set, get) => {
    const say = (text: string) => {
      set((s) => ({ announcement: { text, n: s.announcement.n + 1 } }));
    };
    const push = (next: readonly LayoutItem[]) => {
      const { draft, past } = get();
      set({ draft: next, past: [...past, draft].slice(-HISTORY_LIMIT), future: [], removed: null });
    };
    return {
      editing: false,
      layoutId: null,
      baseline: [],
      draft: [],
      past: [],
      future: [],
      carry: null,
      saving: false,
      removed: null,
      added: null,
      returnFocus: false,
      announcement: noAnnouncement,

      begin: (layoutId, items) => {
        const ordered = stackForNarrow(items);
        set({
          editing: true,
          layoutId,
          baseline: ordered,
          draft: ordered,
          past: [],
          future: [],
          carry: null,
          saving: false,
          removed: null,
          added: null,
          returnFocus: false,
        });
        say("Editing the layout. Tab to a card's move handle and press Enter to pick it up.");
      },
      end: () => {
        set({
          editing: false,
          layoutId: null,
          baseline: [],
          draft: [],
          past: [],
          future: [],
          carry: null,
          saving: false,
          removed: null,
          added: null,
          returnFocus: true,
        });
      },
      commit: (next) => {
        if (get().carry !== null || sameItems(next, get().draft)) return false;
        push(next);
        return true;
      },
      undo: () => {
        const { past, future, draft, carry } = get();
        const previous = past[past.length - 1];
        if (previous === undefined || carry !== null) return;
        set({ draft: previous, past: past.slice(0, -1), future: [...future, draft], removed: null });
        say("Undone");
      },
      redo: () => {
        const { past, future, draft, carry } = get();
        const next = future[future.length - 1];
        if (next === undefined || carry !== null) return;
        set({ draft: next, future: future.slice(0, -1), past: [...past, draft].slice(-HISTORY_LIMIT) });
        say("Redone");
      },
      remove: (id) => {
        const { carry, draft } = get();
        // A card removed while picked up: the pick-up is abandoned first, so the history holds the layout as it was.
        const base = carry === null ? draft : carry.before;
        const item = base.find((i) => i.id === id);
        if (item === undefined) return;
        const next = settle(
          base.filter((i) => i.id !== id),
          widgetMin,
        );
        if (carry !== null) set({ carry: null, draft: base });
        const count = (get().removed?.n ?? 0) + 1;
        push(next);
        const title = titleOf(item.widget);
        set({ removed: { id, title, n: count } });
        say(`${title} removed. Undo brings it back.`);
      },
      add: (widget, size) => {
        const { draft, carry } = get();
        if (carry !== null || draft.length >= MAX_ITEMS) return null;
        const used = new Set(draft.map((i) => i.id));
        let id = `${widget.slice(0, 40)}-${randomTail()}`;
        while (used.has(id)) id = `${widget.slice(0, 40)}-${randomTail()}`;
        const w = Math.min(size.w, COLUMNS);
        const spot = firstFreeSpot(draft, { w, h: size.h });
        const next = settle([...draft, { id, widget, ...spot, w, h: size.h }], widgetMin);
        push(next);
        const placed = next.find((i) => i.id === id);
        if (placed === undefined) return null;
        say(`${titleOf(widget)} added at column ${String(placed.x + 1)}, row ${String(placed.y + 1)}`);
        return placed;
      },
      reveal: (id) => {
        set((s) => ({ added: { id, n: (s.added?.n ?? 0) + 1 } }));
      },
      clearAdded: () => {
        set({ added: null });
      },
      replace: (next) => {
        if (get().carry !== null || sameItems(next, get().draft)) return;
        push(next);
      },
      setItemSettings: (id, settings) => {
        const { draft, carry } = get();
        if (carry !== null || !draft.some((item) => item.id === id)) return false;
        const next = draft.map((item) => (item.id === id ? { ...item, settings } : item));
        if (sameItems(next, draft)) return false;
        push(next);
        return true;
      },
      setSaving: (saving) => {
        set({ saving });
      },
      announce: say,
      clearRemoved: () => {
        set({ removed: null });
      },
      takeReturnFocus: () => {
        const wanted = get().returnFocus;
        if (wanted) set({ returnFocus: false });
        return wanted;
      },

      pickUp: (id) => {
        const { draft, carry } = get();
        if (carry !== null) return;
        const next = carryOf(draft, id);
        const item = draft.find((i) => i.id === id);
        if (next === null || item === undefined) return;
        set({ carry: next });
        say(
          `${titleOf(item.widget)} picked up. ${placeText(item)}. Arrow keys move it, Shift plus arrow keys resize it, Enter drops it, Escape puts it back.`,
        );
      },
      carryStep: (direction, resize, minOf = widgetMin) => {
        const { carry, draft } = get();
        if (carry === null) return;
        const item = draft.find((i) => i.id === carry.id);
        if (item === undefined) return;
        const result = (resize ? resizeStep : moveStep)(carry, draft, direction, minOf);
        if (!result.moved) {
          say(`${result.reason}.`);
          return;
        }
        set({ carry: result.carry, draft: result.items });
        say(movedText(titleOf(item.widget), resize ? "resized" : "moved", draft, result.items, carry.id));
      },
      drop: () => {
        const { carry, draft, past } = get();
        if (carry === null) return;
        const item = draft.find((i) => i.id === carry.id);
        const title = item === undefined ? "Card" : titleOf(item.widget);
        if (sameItems(draft, carry.before)) {
          set({ carry: null });
        } else {
          set({ carry: null, past: [...past, carry.before].slice(-HISTORY_LIMIT), future: [] });
        }
        say(item === undefined ? "Dropped" : `${title} dropped. ${placeText(item)}`);
      },
      cancelCarry: () => {
        const { carry } = get();
        if (carry === null) return;
        const item = carry.before.find((i) => i.id === carry.id);
        const title = item === undefined ? "Card" : titleOf(item.widget);
        set({ carry: null, draft: carry.before });
        say(item === undefined ? "Cancelled" : `Cancelled. ${title} is back. ${placeText(item)}`);
      },
    };
  });
}

export const useEditStore = createEditStore();

/** Whether the draft differs from what editing began with. */
export function selectDirty(state: EditState): boolean {
  return state.editing && !sameItems(state.draft, state.baseline);
}
