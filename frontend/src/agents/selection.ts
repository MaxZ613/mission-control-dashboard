import { createContext, useContext, useMemo } from "react";
import { useAlertHighlight } from "@/alerts/highlight";

/**
 * B6a: the Agents page's run selection, read by the status widget's rows. Absent (null) in the grid: the widget there is
 * unchanged. On the page, every run row gets a "Details" button (`data-run-details`, the arrow keys move between them)
 * and the older runs are shown in their own section instead of inside the board.
 */
export interface RunSelection {
  /** The run whose detail is open, or null. */
  selected: string | null;
  /** Opens (or switches) the detail; `trigger` gets the focus back when it closes. */
  open: (runId: string, trigger: HTMLElement | null) => void;
  /** The page shows the older runs in a section of its own. */
  olderApart: boolean;
  /** s4-ui: "Show in list": opens the card (and Launched group) holding the run, then focuses its Launched row (for a
   * launched run) or its tree item. Absent where there is no list to show it in. */
  reveal?: (runId: string, launchId: string | null) => void;
  /** s4-ui: the run "Show in list" last revealed: the cards, groups, folds and tree families holding it are open. */
  revealed?: string | null;
  /** s4-ui (second review M1): counts the "Show in list" presses, so each one is a new reason to open (even for the
   * same run, or one in a card the viewer closed meanwhile). */
  revealCount?: number;
}

export const RunSelectionContext = createContext<RunSelection | null>(null);

export const useRunSelection = (): RunSelection | null => useContext(RunSelectionContext);

const NONE: readonly string[] = Object.freeze([]);

/** s4-ui (M5): the runs whose card, group, fold or tree family is held open: the ones a clicked notification was about
 * (A4, while its mark lasts) and the one "Show in list" revealed. */
export function useForcedRuns(): readonly string[] {
  const highlighted = useAlertHighlight((s) => s.runIds);
  const revealed = useContext(RunSelectionContext)?.revealed ?? null;
  return useMemo(
    () => (revealed === null ? (highlighted.length === 0 ? NONE : highlighted) : [...highlighted, revealed]),
    [highlighted, revealed],
  );
}

/** s4-ui (second review M1): changes with every new reason to force a fold open (a "Show in list" press, a new A4
 * highlight), so a fold the viewer closed while it was forced opens again for the next one. */
export function useForceKey(): string {
  const highlighted = useAlertHighlight((s) => s.runIds);
  const count = useContext(RunSelectionContext)?.revealCount ?? 0;
  return `${String(count)}|${highlighted.join(",")}`;
}

/** The attribute every Details button carries (its value is the run id): the page's keyboard handler finds them by it. */
export const DETAILS_ATTR = "data-run-details";

/** The id of the detail panel (the Details buttons point at it with aria-controls). */
export const DETAIL_PANEL_ID = "agents-run-detail";

/** b9b F7: the detail panel's heading takes the focus when the control that moved it is gone (a Stop button after the
 * stop, a child or pipeline step after opening it). */
export const DETAIL_HEADING_ATTR = "data-detail-heading";
/** The detail panel's heading, if it is on the page. */
export const detailHeading = (): HTMLElement | null =>
  document.querySelector<HTMLElement>(`#${DETAIL_PANEL_ID} [${DETAIL_HEADING_ATTR}]`);

/** (display fix round) a run's (or a launch's) id as the detail shows it: its first 8 hex digits. The `#` + 6 hex
 * beside the icon is the PROJECT's name when it has no label (every launch of one repo shares it), never the run. */
export const shortRunId = (runId: string): string => runId.replaceAll("-", "").slice(0, 8);
