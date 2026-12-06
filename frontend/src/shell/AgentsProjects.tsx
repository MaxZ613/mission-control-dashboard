import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState } from "react";
import { create } from "zustand";
import { changeAgentsSettings, type AgentsProjects, type SettingsChange } from "@/api/agents";
import { ApiError } from "@/api/client";
import { invalidateAgentsQueries } from "@/api/useSource";
import { compact } from "@/lib/format";
import { Button } from "@/ui";
import { useNow } from "@/widgets/clock";
import { kindName } from "@/widgets/agents-status/common";
import { RenameBox, renameProblem, SETTINGS_UNREADABLE } from "@/widgets/agents-status/naming";
import styles from "./shell.module.css";

/* ---------------------------------------------------------------------------------------------------------------------
 * A3c, Settings → Agents data → Projects (privacy off only; the caller shows a note otherwise): each project's name (or
 * its code), the collector's folder-name suggestion with Use and dismiss, a quiet line (last active, runs, agent kinds),
 * and Rename / Clear / Hide. Projects last active more than OLD_AFTER_DAYS ago fold behind "Show N older"; hidden ones
 * behind "Show N hidden", each with Unhide. Hiding changes only this list (the collector keeps the hidden hashes in the
 * agents settings file); a dismissed suggestion is forgotten when the app closes (this module's memory, nothing stored).
 * ------------------------------------------------------------------------------------------------------------------- */

type Project = AgentsProjects["projects"][number];

/** Last active more than this many days ago: behind "Show N older". */
export const OLD_AFTER_DAYS = 14;
const DAY_MS = 86_400_000;

/** Whether a project was last active more than OLD_AFTER_DAYS before `now` (no activity at all counts as old). */
export function isOld(lastSeen: string | null, now: number): boolean {
  const at = lastSeen === null ? Number.NaN : Date.parse(lastSeen);
  return !Number.isFinite(at) || now - at > OLD_AFTER_DAYS * DAY_MS;
}

function plural(n: number, word: string): string {
  return `${String(n)} ${word}${n === 1 ? "" : "s"}`;
}

/** "just now", "12 minutes ago", "5 hours ago", "yesterday", "3 days ago" (rounded down); "no activity yet" for none. */
export function lastActive(lastSeen: string | null, now: number): string {
  const at = lastSeen === null ? Number.NaN : Date.parse(lastSeen);
  if (!Number.isFinite(at)) return "no activity yet";
  const seconds = Math.max(0, Math.floor((now - at) / 1000));
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${plural(Math.floor(seconds / 60), "minute")} ago`;
  if (seconds < 86_400) return `${plural(Math.floor(seconds / 3600), "hour")} ago`;
  const days = Math.floor(seconds / 86_400);
  return days === 1 ? "yesterday" : `${String(days)} days ago`;
}

/** The quiet line under a project's name: last active, runs, agent kinds. */
export function projectMeta(project: Project, now: number): string {
  const parts = [
    lastActive(project.last_seen, now),
    `${compact(project.runs)} ${project.runs === 1 ? "run" : "runs"}`,
  ];
  if (project.kinds.length > 0) parts.push(project.kinds.map(kindName).join(", "));
  return parts.join(" · ");
}

/** The suggestions dismissed in this app session (project hash → the dismissed text): memory only, never stored. */
interface Dismissed {
  dismissed: Record<string, string>;
  dismiss: (projectHash: string, text: string) => void;
}
export const useDismissed = create<Dismissed>()((set) => ({
  dismissed: {},
  dismiss: (projectHash, text) => {
    set((state) => ({ dismissed: { ...state.dismissed, [projectHash]: text } }));
  },
}));
export function resetDismissed(): void {
  useDismissed.setState({ dismissed: {} });
}

/** A failed hide or unhide as one fixed sentence. */
export function hideProblem(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.error === "too many hidden") return "At most 500 projects can be hidden. Unhide one first.";
    if (error.error === "collector down") return "The collector is not running, so nothing was changed.";
    if (error.error === "settings unreadable") return SETTINGS_UNREADABLE;
    if (error.error === "collector unverified" || error.error === "unverified answer")
      return "The answer could not be verified, so the change may not have happened.";
    if (error.error === "timeout") return "The collector did not answer in time.";
  }
  return "The change was not saved.";
}

/** Where focus goes after an action: the first of these keys whose element is on the page once the list re-renders. */
type FocusPlan = string[];

/** A plan waits (at most PLAN_WAIT_MS) until the answer shows the change: the refetch can resolve a render early. */
interface PendingFocus {
  keys: FocusPlan;
  until: ((projects: AgentsProjects) => boolean) | null;
  /** Set when the effect first sees the plan (the clock is not read during render). */
  expires: number | null;
}
const PLAN_WAIT_MS = 5000;

/** Whether an answer already shows a settings change to one project. */
function applied(projects: AgentsProjects, change: SettingsChange): boolean {
  if (!("project_hash" in change)) return true;
  const row = projects.projects.find((p) => p.project_hash === change.project_hash);
  if ("hidden" in change) return row !== undefined && row.hidden === change.hidden;
  return row === undefined || row.label === change.label;
}

function neighbours(list: Project[], hash: string, action: string): string[] {
  const at = list.findIndex((p) => p.project_hash === hash);
  const next = list[at + 1];
  const previous = at > 0 ? list[at - 1] : undefined;
  return [next, previous].filter((p) => p !== undefined).map((p) => `${action}:${p.project_hash}`);
}

interface ListProps {
  projects: AgentsProjects;
  /** A fixed sentence about a failed action (null clears it). */
  onProblem: (text: string | null) => void;
}

/** The list itself, at privacy off with an unmasked, non-empty answer. */
export function ProjectsList({ projects, onProblem }: ListProps) {
  const client = useQueryClient();
  const now = useNow();
  const dismissed = useDismissed((s) => s.dismissed);
  const dismiss = useDismissed((s) => s.dismiss);
  const [renaming, setRenaming] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [showOlder, setShowOlder] = useState(false);
  const [showHidden, setShowHidden] = useState(false);
  const [focusTick, setFocusTick] = useState(0);
  const focusPlan = useRef<PendingFocus | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const olderId = useId();
  const hiddenId = useId();

  // after a rename box closes, or an action's answers are in, focus the first planned element that exists (each focus
  // target carries data-focus="<action>:<project hash>"; hashes are h: + hex, safe inside a quoted selector)
  useEffect(() => {
    const plan = focusPlan.current;
    if (plan === null || root.current === null) return;
    plan.expires ??= Date.now() + PLAN_WAIT_MS;
    if (Date.now() > plan.expires) {
      focusPlan.current = null; // the answer never showed the change: leave focus where it is
      return;
    }
    if (plan.until !== null && !plan.until(projects)) return;
    for (const key of plan.keys) {
      const node = root.current.querySelector<HTMLElement>(`[data-focus="${key}"]`);
      if (node !== null) {
        node.focus();
        focusPlan.current = null;
        return;
      }
    }
  }, [focusTick, projects, renaming]);
  const focusLater = (plan: FocusPlan, until: PendingFocus["until"] = null) => {
    focusPlan.current = { keys: [...plan, "heading"], until, expires: null };
    setFocusTick((n) => n + 1);
  };

  const refetch = () => invalidateAgentsQueries(client);
  const act = async (
    hash: string,
    change: SettingsChange,
    problem: (error: unknown) => string,
    plan: FocusPlan,
    pressed: string,
  ) => {
    setBusy(hash);
    onProblem(null);
    try {
      await changeAgentsSettings(change);
      await refetch();
      focusLater(plan, (answer) => applied(answer, change));
    } catch (error: unknown) {
      onProblem(problem(error));
      // nothing changed: focus goes back to the pressed button (disabled while busy, it lost focus)
      focusLater([pressed]);
    } finally {
      setBusy(null);
    }
  };

  const shown = projects.projects.filter((p) => !p.hidden);
  const hidden = projects.projects.filter((p) => p.hidden);
  const recent = shown.filter((p) => !isOld(p.last_seen, now));
  const older = shown.filter((p) => isOld(p.last_seen, now));

  const row = (project: Project, list: Project[]) => {
    const hash = project.project_hash;
    const name = project.name ?? "No name";
    // one change at a time: while any is in flight every row's actions wait (a second one would replace the first's focus
    // plan and re-enable its row too early; review R5)
    const rowBusy = busy !== null;
    const suggestion =
      project.label === null && project.suggestion !== null && dismissed[hash] !== project.suggestion
        ? project.suggestion
        : null;
    if (renaming === hash)
      return (
        <li key={hash}>
          <RenameBox
            projectHash={hash}
            current={project.label ?? project.name}
            labelled={project.label !== null}
            onClose={() => {
              setRenaming(null);
              focusLater([`rename:${hash}`]);
            }}
          />
        </li>
      );
    return (
      <li key={hash}>
        <div className={styles["project-main"]}>
          <span className={styles["project-name"]}>
            {name}
            {suggestion !== null && (
              <span className={styles["project-suggestion"]}>
                <span>{`${suggestion}?`}</span>
                <Button
                  data-focus={`use:${hash}`}
                  aria-label={`Use the name ${suggestion}`}
                  disabled={rowBusy}
                  onClick={() =>
                    void act(
                      hash,
                      { project_hash: hash, label: suggestion },
                      renameProblem,
                      [`rename:${hash}`],
                      `use:${hash}`,
                    )
                  }
                >
                  Use
                </Button>
                <Button
                  aria-label={`Dismiss the suggestion ${suggestion}`}
                  disabled={rowBusy}
                  onClick={() => {
                    dismiss(hash, suggestion);
                    focusLater([`rename:${hash}`]);
                  }}
                >
                  ×
                </Button>
              </span>
            )}
          </span>
          <span className={styles["row-note"]}>{projectMeta(project, now)}</span>
        </div>
        <span className={styles["project-actions"]}>
          {project.hidden ? (
            <Button
              data-focus={`unhide:${hash}`}
              aria-label={`Unhide ${name}`}
              disabled={rowBusy}
              onClick={() =>
                void act(
                  hash,
                  { project_hash: hash, hidden: false },
                  hideProblem,
                  [...neighbours(list, hash, "unhide"), "toggle:hidden", `rename:${hash}`],
                  `unhide:${hash}`,
                )
              }
            >
              Unhide
            </Button>
          ) : (
            <>
              <Button
                data-focus={`rename:${hash}`}
                aria-label={`Rename ${name}`}
                disabled={rowBusy}
                onClick={() => {
                  onProblem(null);
                  setRenaming(hash);
                }}
              >
                Rename
              </Button>
              {project.label !== null && (
                <Button
                  data-focus={`clear:${hash}`}
                  aria-label={`Clear the name ${project.label}`}
                  disabled={rowBusy}
                  onClick={() =>
                    void act(
                      hash,
                      { project_hash: hash, label: null },
                      renameProblem,
                      [`rename:${hash}`],
                      `clear:${hash}`,
                    )
                  }
                >
                  Clear
                </Button>
              )}
              <Button
                data-focus={`hide:${hash}`}
                aria-label={`Hide ${name}`}
                disabled={rowBusy}
                onClick={() =>
                  void act(
                    hash,
                    { project_hash: hash, hidden: true },
                    hideProblem,
                    [...neighbours(list, hash, "hide"), "toggle:hidden"],
                    `hide:${hash}`,
                  )
                }
              >
                Hide
              </Button>
            </>
          )}
        </span>
      </li>
    );
  };

  return (
    <div ref={root} className={styles["projects-body"]}>
      <span data-focus="heading" tabIndex={-1} className={styles["projects-heading"]}>
        Projects
      </span>
      {recent.length > 0 ? (
        <ul className={styles["project-list"]} aria-label="Projects">
          {recent.map((p) => row(p, recent))}
        </ul>
      ) : (
        <p className={styles["row-note"]}>
          {shown.length === 0
            ? "Every project is hidden."
            : `No project was active in the last ${String(OLD_AFTER_DAYS)} days.`}
        </p>
      )}
      {older.length > 0 && (
        <div className={styles["project-fold"]}>
          <button
            data-focus="toggle:older"
            type="button"
            className={styles["fold-toggle"]}
            aria-expanded={showOlder}
            aria-controls={showOlder ? olderId : undefined}
            onClick={() => {
              setShowOlder(!showOlder);
            }}
          >
            {showOlder ? "▾" : "▸"}{" "}
            {showOlder ? `${String(older.length)} older` : `Show ${String(older.length)} older`}
          </button>
          {showOlder && (
            <ul id={olderId} className={styles["project-list"]} aria-label="Older projects">
              {older.map((p) => row(p, older))}
            </ul>
          )}
        </div>
      )}
      {hidden.length > 0 && (
        <div className={styles["project-fold"]}>
          <button
            data-focus="toggle:hidden"
            type="button"
            className={styles["fold-toggle"]}
            aria-expanded={showHidden}
            aria-controls={showHidden ? hiddenId : undefined}
            onClick={() => {
              setShowHidden(!showHidden);
            }}
          >
            {showHidden ? "▾" : "▸"}{" "}
            {showHidden ? `${String(hidden.length)} hidden` : `Show ${String(hidden.length)} hidden`}
          </button>
          {showHidden && (
            <ul id={hiddenId} className={styles["project-list"]} aria-label="Hidden projects">
              {hidden.map((p) => row(p, hidden))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
