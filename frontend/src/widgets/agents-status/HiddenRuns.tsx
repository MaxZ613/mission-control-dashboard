import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState } from "react";
import { AGENTS_KEYS, changeAgentsSettings, RUN_ID_RX, type AgentRun } from "@/api/agents";
import { ApiError } from "@/api/client";
import styles from "./Agents.module.css";
import { AgentIcon } from "./common";
import { RunNames } from "./naming";

/** HR: the line under "Hide this run" in the run's details. */
export const HIDE_EXPLAINER =
  "Hides it from the board. Nothing is deleted; it comes back if it does anything new.";

/** HR: why a hide or a "Show again" did not happen, in plain words. */
export function hideProblem(error: unknown, hide: boolean): string {
  if (error instanceof ApiError && error.error === "collector down")
    return `The collector is not running, so it was not ${hide ? "hidden" : "shown again"}.`;
  if (error instanceof ApiError && error.error === "unknown run")
    return hide
      ? "This run is not on the board, so there is nothing to hide."
      : "This run is no longer hidden.";
  return hide ? "It could not be hidden." : "It could not be shown again.";
}

/** HR: hide a run from the board, or show it again (a signed settings change; the collector holds the mark), then read
 * the agents answers again so the board, the count and the lists follow at once. */
export function useHideRun() {
  const client = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const run = async (runId: string, hide: boolean): Promise<boolean> => {
    if (!RUN_ID_RX.test(runId)) return false;
    setBusy(true);
    setProblem(null);
    try {
      await changeAgentsSettings({ run_id: runId, hidden: hide });
      await client.invalidateQueries({
        predicate: (query) => (AGENTS_KEYS as readonly unknown[]).includes(query.queryKey[0]),
      });
      return true;
    } catch (error: unknown) {
      setProblem(hideProblem(error, hide));
      return false;
    } finally {
      setBusy(false);
    }
  };
  return { run, busy, problem };
}

/** 5.3 E2b item 7: the line beside "Mark finished" in the run's details. */
export const FINISH_EXPLAINER =
  "Moves it to Finished now, without hiding it. It comes back to Running now when it starts a new turn.";

/** 5.3 E2b item 7: why Mark finished (or its undo) did not happen, in plain words. */
export function finishProblem(error: unknown, finish: boolean): string {
  if (error instanceof ApiError && error.error === "collector down")
    return `The collector is not running, so it was not ${finish ? "marked finished" : "moved back"}.`;
  if (error instanceof ApiError && error.error === "run busy")
    return "It is working or waiting now, so it stays in Running now.";
  if (error instanceof ApiError && error.error === "unknown run")
    return "This run is not on the board, so there is nothing to finish.";
  if (error instanceof ApiError && error.error === "not marked") return "It is no longer marked finished.";
  return finish ? "It could not be marked finished." : "It could not be moved back.";
}

/** 5.3 E2b item 7: mark an idle run finished (the Finished fold, as a "done" label puts it), or undo that: one signed
 * settings change (the collector holds the mark, next to the hide marks), then the agents answers read again. */
export function useFinishRun() {
  const client = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const run = async (runId: string, finish: boolean): Promise<boolean> => {
    if (!RUN_ID_RX.test(runId)) return false;
    setBusy(true);
    setProblem(null);
    try {
      await changeAgentsSettings({ run_id: runId, finished: finish });
      await client.invalidateQueries({
        predicate: (query) => (AGENTS_KEYS as readonly unknown[]).includes(query.queryKey[0]),
      });
      return true;
    } catch (error: unknown) {
      setProblem(finishProblem(error, finish));
      return false;
    } finally {
      setBusy(false);
    }
  };
  return { run, busy, problem };
}

/** how long a shown-again run's row may still take the focus once drawn (the live answer comes within seconds) */
export const REFOCUS_MS = 10_000;

/** 5.3 FX1: "Hide this run" on a Running now row, with its undo. The same hide call as the details' More fold
 * (useHideRun: one signed settings change, then the agents answers read again), so the row leaves the board and the run
 * joins "Hidden (N)". The row is gone then, so the undo lives here, under the board: "Hidden from the board. Undo",
 * and keyboard focus moves to Undo; Undo shows the run again and focuses its row once it is back. `hiddenNow`: the
 * agents answer's hidden runs (the whole list, or null when it is capped): a run no longer among them (shown again from
 * "Hidden (N)", or back by itself) takes the stale Undo line away (the 5.3 FX1 review). */
export function useRowHide(hiddenNow: readonly string[] | null = null) {
  const { run, busy, problem } = useHideRun();
  const [hidden, setHidden] = useState<string | null>(null);
  const [back, setBack] = useState(false);
  const undo = useRef<HTMLButtonElement>(null);
  /** the run shown again whose row takes the focus once the board draws it (the Undo button is gone by then) */
  const refocus = useRef<string | null>(null);
  useEffect(() => {
    if (hidden !== null) undo.current?.focus();
  }, [hidden]);
  // listed once and then no longer (the answer that lists it may come a render after the hide itself)
  // (React's "adjust state while rendering" pattern: no effect, no extra paint of the stale line)
  const [listed, setListed] = useState<string | null>(null);
  const inList = hidden !== null && hiddenNow !== null && hiddenNow.includes(hidden);
  if (inList && listed !== hidden) setListed(hidden);
  if (hidden !== null && hiddenNow !== null && !inList && listed === hidden) setHidden(null);
  useEffect(() => {
    if (refocus.current === null) return;
    const row = document.querySelector<HTMLElement>(`[role="treeitem"][data-run-item="${refocus.current}"]`);
    if (row === null) return; // not drawn yet: the next render (the live answer drawing it) tries again
    row.focus();
    refocus.current = null;
  });
  const hide = (runId: string) => {
    if (busy) return;
    setBack(false);
    void run(runId, true).then((ok) => {
      if (ok) setHidden(runId);
    });
  };
  const showAgain = () => {
    if (hidden === null || busy) return;
    const runId = hidden;
    void run(runId, false).then((ok) => {
      if (!ok) return;
      refocus.current = runId; // (set before the state changes below render)
      window.setTimeout(() => {
        if (refocus.current === runId) refocus.current = null; // never drawn (it ended meanwhile): no late focus jump
      }, REFOCUS_MS);
      setHidden(null);
      setBack(true);
    });
  };
  return { hide, showAgain, hidden, back, busy, problem, undo };
}

/** 5.3 FX1: the row hide's line under the board (see useRowHide); nothing when no row was hidden here. */
export function RowHideNote({ state }: { state: ReturnType<typeof useRowHide> }) {
  const { hidden, back, busy, problem, undo, showAgain } = state;
  if (hidden === null && !back && problem === null) return null;
  return (
    <div className={styles["sub"]} data-row-hide-note="">
      {hidden !== null && ( // (kept beside a failed Undo's alert, so it can be tried again where the user is)
        <p role="status">
          Hidden from the board.{" "}
          <button
            type="button"
            ref={undo}
            className={styles["showAgain"]}
            disabled={busy}
            onClick={showAgain}
          >
            Undo
          </button>
        </p>
      )}
      {back && problem === null && <p role="status">Back on the board.</p>}
      {problem !== null && <p role="alert">{problem}</p>}
    </div>
  );
}

/** HR fix round L6: after the last "Show again" the "Hidden (N)" line goes away; keyboard focus moves to the "older
 * idle" toggle beside it, or else to the card's heading (made focusable), never to the page body. */
export function focusAfterLastShown(root: HTMLElement | null): void {
  if (root === null) return;
  const older = Array.from(root.querySelectorAll<HTMLButtonElement>("button[aria-expanded]")).find((button) =>
    /older idle/.test(button.textContent),
  );
  if (older !== undefined) {
    older.focus();
    return;
  }
  const heading = root.closest("[data-page-card], section")?.querySelector<HTMLElement>("h2");
  if (heading === null || heading === undefined) return;
  if (!heading.hasAttribute("tabindex")) heading.tabIndex = -1;
  heading.focus();
}

/**
 * HR: "Hidden (N)" beside "older idle": the runs the user hid, each named as its board row would be, with "Show again"
 * (it removes the mark). Collapsed at first; nothing at all when no run is hidden. `onLastShown`: where focus goes once
 * the last hidden run is shown again (this line is gone then).
 */
export function HiddenRuns({
  runs,
  total,
  onLastShown,
}: {
  runs: readonly AgentRun[];
  total: number;
  onLastShown?: () => void;
}) {
  const [open, setOpen] = useState(false);
  const listId = useId();
  const { run, busy, problem } = useHideRun();
  const toggle = useRef<HTMLButtonElement>(null);
  if (total === 0) return null;
  const more = total - runs.length; // the server lists every mark in force (at most 200); the total is exact
  return (
    <div className={styles["older"]}>
      <button
        type="button"
        ref={toggle}
        className={styles["olderToggle"]}
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        onClick={() => {
          setOpen(!open);
        }}
      >
        <span aria-hidden="true">{open ? "▾" : "▸"}</span> Hidden ({String(total)})
      </button>
      {open && (
        <div id={listId} className={styles["hiddenBody"]}>
          <ul className={styles["list"]} aria-label="Hidden runs">
            {runs.map((item) => (
              <li key={item.run_id} className={styles["hiddenRun"]}>
                <AgentIcon kind={item.kind} />
                <div id={`${listId}-${item.run_id}`} className={styles["who"]}>
                  <RunNames run={item} />
                </div>
                <button
                  type="button"
                  className={styles["showAgain"]}
                  aria-describedby={`${listId}-${item.run_id}`}
                  disabled={busy}
                  onClick={() => {
                    // (its row goes away: keep keyboard focus on the toggle, not the page body; review R5)
                    const last = total <= 1;
                    void run(item.run_id, false).then((shown) => {
                      if (!shown) return;
                      if (last && onLastShown !== undefined) onLastShown();
                      else toggle.current?.focus();
                    });
                  }}
                >
                  Show again
                </button>
              </li>
            ))}
          </ul>
          {more > 0 && <p className={styles["sub"]}>and {String(more)} more</p>}
          {problem !== null && (
            <p role="alert" className={styles["sub"]}>
              {problem}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
