import { useId, useState, type ReactNode } from "react";
import { useRemembered } from "@/lib/remembered";
import { useForceKey } from "./selection";
import styles from "./agents.module.css";

/** s4-ui: where the folds' open state is remembered (per viewer; ids are stable words, never display text). */
export const FOLDS_KEY = "mc.agents.folds.v1";
export const LAUNCHED_KEY = "mc.agents.launched.v1";

export interface FoldProps {
  /** The remembered id under `storeKey` (a stable word: `tools`, `pipeline:<id>`, ...). */
  id: string;
  storeKey: string;
  title: ReactNode;
  /** One line shown beside the title while the fold is closed ("14 calls, 1 failed"). */
  summary?: ReactNode;
  /** Open when the viewer has made no choice yet. */
  defaultOpen: boolean;
  /** Open whatever the remembered choice (A4: it holds the highlighted run; a live pipeline). The viewer can still
   * close it for now; the next reason (a new "Show in list" or highlight, or a force after one ended) opens it again. */
  force?: boolean;
  level?: 3 | 4;
  /** A landmark of its own (`section`, named by the title), or a plain group (`div`). */
  as?: "section" | "div";
  /** Ids describing the toggle (s5-loops-list: each task card's "History (n)" is described by its goal). */
  describedBy?: string;
  children: ReactNode;
}

/**
 * A fold's open state: the viewer's remembered choice (else `defaultOpen`), or open while `force` holds (until the
 * viewer closes it; a later force opens it again). The toggle remembers the choice.
 */
export function useFoldState(
  storeKey: string,
  id: string,
  defaultOpen: boolean,
  force: boolean,
): [boolean, () => void] {
  const [remembered, remember] = useRemembered(storeKey, id, defaultOpen);
  const [dismissed, setDismissed] = useState(false);
  const key = useForceKey();
  const [seen, setSeen] = useState({ force, key });
  if (force !== seen.force || key !== seen.key) {
    // (React's "adjust state when a prop changes") the force ended, or a new reason came (second review M1: another
    // "Show in list", a new highlight): the next force opens it again
    setSeen({ force, key });
    setDismissed(false);
  }
  const open = (force && !dismissed) || remembered;
  const toggle = () => {
    if (open) {
      if (force) setDismissed(true);
      remember(false);
    } else remember(true);
  };
  return [open, toggle];
}

/**
 * s4-ui (Draft 2 M6): a collapsible part, the WAI-ARIA accordion pattern: a real heading holding one button with
 * `aria-expanded`, and `aria-controls` only while the content is there. A closed fold unmounts its content (as B6b's
 * folds do), so nothing hidden can take the focus. The open state is remembered per viewer under `storeKey`/`id`.
 */
export function Fold({
  id,
  storeKey,
  title,
  summary,
  defaultOpen,
  force = false,
  level = 3,
  as: Tag = "section",
  describedBy,
  children,
}: FoldProps) {
  const [open, toggle] = useFoldState(storeKey, id, defaultOpen, force);
  const titleId = useId();
  const bodyId = useId();
  const Heading = level === 3 ? "h3" : "h4";
  return (
    <Tag
      className={styles["fold"]}
      aria-labelledby={Tag === "section" ? titleId : undefined}
      data-fold={id}
      data-open={open || undefined}
    >
      <Heading className={styles["foldHeading"]}>
        <button
          type="button"
          className={styles["foldToggle"]}
          aria-expanded={open}
          aria-controls={open ? bodyId : undefined}
          aria-describedby={describedBy}
          onClick={toggle}
        >
          <span aria-hidden="true" className={styles["foldMark"]}>
            {open ? "▾" : "▸"}
          </span>
          <span id={titleId} className={styles["foldTitle"]}>
            {title}
          </span>
          {!open && summary !== undefined && (
            <>
              {" "}
              <span className={styles["foldSummary"]}>{summary}</span>
            </>
          )}
        </button>
      </Heading>
      {open && (
        <div id={bodyId} className={styles["foldBody"]}>
          {children}
        </div>
      )}
    </Tag>
  );
}
