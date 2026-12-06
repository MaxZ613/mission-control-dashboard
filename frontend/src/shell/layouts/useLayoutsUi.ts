import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import {
  layoutActionsFor,
  LAYOUTS_KEY,
  useEditStore,
  useLayoutNotice,
  type Layout,
  type OpResult,
  type Removed,
} from "@/layout";

/** How long the "Deleted … · Undo" bar stays. */
export const UNDO_MS = 6000;

export interface UndoNotice {
  name: string;
  removed: Removed;
}

/** Where keyboard focus goes after a row changes: a layout's button, or the "+ New layout" button. */
export type FocusTarget = { scope: Scope; id: string | null };
export type Scope = "nav" | "dialog";

/**
 * Everything the layout management UI shares (the sidebar list, the top-bar menu, the dialogs): the actions, whether the
 * backend's layouts have loaded (nothing can be saved before that: it would overwrite them), the two dialogs, the Undo
 * notice and where focus goes next. Lives in `Sidebar`, above both nav modes, so a resize never loses the Undo bar.
 */
export function useLayoutsUi(onSelectLayout: (id: string) => void) {
  const client = useQueryClient();
  const actions = useMemo(() => layoutActionsFor(client), [client]);
  // Read from the cache, not through a second observer (one with no query function could become the query's options).
  const loaded = useSyncExternalStore(
    (notify) => client.getQueryCache().subscribe(notify),
    () => client.getQueryData(LAYOUTS_KEY) !== undefined,
  );
  // While a layout is edited nothing is created, duplicated, deleted, renamed, reordered or reset: switching layouts
  // still works (the shell asks first when there are unsaved changes).
  const editing = useEditStore((s) => s.editing);
  const canManage = loaded && !editing;
  const error = useLayoutNotice((s) => s.error);
  const dismissError = useCallback(() => {
    useLayoutNotice.getState().setError(null);
  }, []);
  const [newOpen, setNewOpen] = useState(false);
  const [manageOpen, setManageOpen] = useState(false);
  const [undo, setUndo] = useState<UndoNotice | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const focus = useRef<FocusTarget | null>(null);
  const [focusTick, setFocusTick] = useState(0);
  useEffect(
    () => () => {
      window.clearTimeout(timer.current);
    },
    [],
  );

  const askFocus = useCallback((target: FocusTarget) => {
    focus.current = target;
    setFocusTick((tick) => tick + 1);
  }, []);

  /** The pending focus move for this list (and forgets it), or null. */
  const takeFocus = useCallback((scope: Scope): FocusTarget | null => {
    const target = focus.current;
    if (target === null || target.scope !== scope) return null;
    focus.current = null;
    return target;
  }, []);
  const focusPending = useCallback((): boolean => focus.current !== null, []);

  // Dialogs: where focus goes when one closes (Radix has no trigger to give it back to, as they open from a menu or a button).
  const opener = useRef<Element | null>(null);
  const created = useRef<string | null>(null);
  const openNew = useCallback(() => {
    opener.current = document.activeElement;
    created.current = null;
    setNewOpen(true);
  }, []);
  const openManage = useCallback(() => {
    opener.current = document.activeElement;
    setManageOpen(true);
  }, []);
  /** `onCloseAutoFocus` for both dialogs: the layout just created, else whatever opened the dialog, else the New layout button. */
  const returnFocus = useCallback((event: Event) => {
    event.preventDefault();
    const row =
      created.current === null
        ? null
        : document.querySelector<HTMLElement>(`[data-layout-focus="${created.current}"]`);
    created.current = null;
    const back = opener.current instanceof HTMLElement && opener.current.isConnected ? opener.current : null;
    (row ?? back ?? document.querySelector<HTMLElement>("[data-layouts-anchor]"))?.focus();
  }, []);

  const clearUndo = useCallback(() => {
    window.clearTimeout(timer.current);
    setUndo(null);
  }, []);

  /** Switches layout and shows the dashboard (the sidebar may have been on Settings). */
  const select = useCallback(
    (id: string) => {
      onSelectLayout(id);
    },
    [onSelectLayout],
  );

  const create = useCallback(
    (name: string, from?: string): OpResult<{ id: string }> => {
      const result = actions.create(name, from);
      if (result.ok) {
        created.current = result.id;
        select(result.id);
      }
      return result;
    },
    [actions, select],
  );

  const duplicate = useCallback(
    (id: string) => {
      const result = actions.duplicate(id);
      if (result.ok) select(result.id);
      else useLayoutNotice.getState().setError(result.error);
    },
    [actions, select],
  );

  const remove = useCallback(
    (layout: Layout, scope: Scope, neighbour: string | null) => {
      const result = actions.remove(layout.id);
      if (!result.ok) {
        useLayoutNotice.getState().setError(result.error);
        return;
      }
      askFocus({ scope, id: neighbour });
      window.clearTimeout(timer.current);
      setUndo({ name: layout.name, removed: result.removed });
      timer.current = window.setTimeout(() => {
        setUndo(null);
      }, UNDO_MS);
    },
    [actions, askFocus],
  );

  const undoRemove = useCallback(() => {
    if (undo === null) return;
    const result = actions.restore(undo.removed);
    clearUndo();
    if (result.ok) {
      if (undo.removed.wasActive) select(result.id);
      askFocus({ scope: "nav", id: result.id });
    } else useLayoutNotice.getState().setError(result.error);
  }, [actions, askFocus, clearUndo, select, undo]);

  return {
    actions,
    loaded,
    editing,
    canManage,
    error,
    dismissError,
    newOpen,
    setNewOpen,
    openNew,
    manageOpen,
    setManageOpen,
    openManage,
    returnFocus,
    // A failed save rolls everything back, so an Undo offered before it would restore something already there.
    undo: error === null ? undo : null,
    undoRemove,
    clearUndo,
    takeFocus,
    focusPending,
    focusTick,
    create,
    duplicate,
    remove,
    select,
  };
}

export type LayoutsUi = ReturnType<typeof useLayoutsUi>;
