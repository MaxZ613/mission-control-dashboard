import { create } from "zustand";

/*
 * A4: the run(s) a clicked toast was about. The Agents page's widgets read this: the attention list and the live board
 * mark those rows, and the attention list says "no longer waiting" when none of them is there any more. It clears itself
 * after HIGHLIGHT_MS, so a later visit to the page is plain again.
 */

export const HIGHLIGHT_MS = 12_000;

interface HighlightState {
  /** The highlighted run ids (empty: none); `at` changes with every click, so the same runs can be highlighted again. */
  runIds: readonly string[];
  at: number;
  show: (runIds: readonly string[], now?: number) => void;
  clear: () => void;
}

let timer: ReturnType<typeof setTimeout> | undefined;

export const useAlertHighlight = create<HighlightState>()((set) => ({
  runIds: [],
  at: 0,
  show: (runIds, now = Date.now()) => {
    clearTimeout(timer);
    set({ runIds: [...runIds], at: now });
    timer = setTimeout(() => {
      set({ runIds: [] });
    }, HIGHLIGHT_MS);
  },
  clear: () => {
    clearTimeout(timer);
    set({ runIds: [] });
  },
}));

/** True when the run is one a clicked toast was about. */
export function useHighlighted(runId: string): boolean {
  return useAlertHighlight((s) => s.runIds.includes(runId));
}
