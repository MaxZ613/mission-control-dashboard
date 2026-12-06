import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";

/**
 * HC-app: how the Agents entry opens, remembered (UI state, like the active layout's `mc.layout-active.v1`; never sent to
 * the backend). `mode` is the last choice made with the two switch buttons, the Agents page's "Grid layout" and the
 * grid's "Agents page": the sidebar entry opens that one. `onPage` says the Agents page is the view on screen, so a
 * reload comes back to it (the grid needs nothing of its own: it is a layout, and the active layout is remembered).
 */
export const AGENTS_VIEW_KEY = "mc.agents-view.v1";

export type AgentsMode = "page" | "grid";

export interface AgentsViewState {
  mode: AgentsMode;
  onPage: boolean;
  setMode: (mode: AgentsMode) => void;
  setOnPage: (onPage: boolean) => void;
}

type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

function defaultStorage(): StorageLike | undefined {
  try {
    return globalThis.localStorage;
  } catch {
    return undefined;
  }
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null;

/** The store on `storage` (the app's is on `localStorage`). Blocked, full or corrupt storage: the defaults, never a throw. */
export function createAgentsViewStore(storage: StorageLike | undefined = defaultStorage()) {
  return create<AgentsViewState>()(
    persist(
      (set) => ({
        mode: "page",
        onPage: false,
        setMode: (mode) => {
          set({ mode });
        },
        setOnPage: (onPage) => {
          set({ onPage });
        },
      }),
      {
        name: AGENTS_VIEW_KEY,
        version: 1,
        storage: createJSONStorage(() => ({
          getItem: (name) => {
            try {
              return storage?.getItem(name) ?? null;
            } catch {
              return null;
            }
          },
          setItem: (name, value) => {
            try {
              storage?.setItem(name, value);
            } catch {
              /* full or blocked storage: the choice just is not remembered */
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
        partialize: ({ mode, onPage }) => ({ mode, onPage }),
        // each field is checked on its own: a bad value falls back alone (a corrupt save is the defaults)
        merge: (persisted, current) => {
          if (!isRecord(persisted)) return current;
          const { mode, onPage } = persisted;
          return {
            ...current,
            mode: mode === "grid" || mode === "page" ? mode : current.mode,
            onPage: typeof onPage === "boolean" ? onPage : current.onPage,
          };
        },
      },
    ),
  );
}

export const useAgentsView = createAgentsViewStore();
