import { clockTime } from "@/lib/format";
import { formatDate } from "@/shell/Header";
import type { Approved, FeedLine, LoopDetail, LoopOptions, LoopRow } from "./api";
import { loopTitle, moneyText, passed, scoreText, stopText } from "./words";

/*
 * s5-loops-list (docs/briefs/s5-loops-list.md): the Loops list as one card per loop task. A task is the loop.json spec,
 * (name, goal); its runs come newest first, as the list route sends them. Numbers and fixed words only: the goal is the
 * one free text shown, and no repo name ever is (the options route's `name` is used to match, never shown).
 */

export interface LoopTask {
  /** the remembered id of the task's History fold: a hash of (name, goal), so no display text is stored */
  key: string;
  name: string;
  /** null when the collector leaves the goal out (C9: planned at privacy semi and full); the card then uses the name */
  goal: string | null;
  /** every run of the task, newest first */
  runs: LoopRow[];
  /** what is on now: the runs not stopped, and a stopped run whose card still waits for the OK (newest first) */
  now: LoopRow[];
  /** the ended runs (the History fold), newest first */
  ended: LoopRow[];
  /** the newest run's place in the list (the cards' order after "running first") */
  place: number;
}

/** A run that belongs on the card's "Now" line: running or setting up, or stopped with a card waiting for the OK. */
export function isNow(row: LoopRow): boolean {
  return row.status !== "stopped" || row.pending_version !== null;
}

/** FNV-1a (32 bits) as 8 hex digits: a short, stable id from text (never shown, never sent). */
function fnv1a(text: string): string {
  let h = 0x811c9dc5;
  for (let i = 0; i < text.length; i += 1) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return h.toString(16).padStart(8, "0");
}

export function taskKey(name: string, goal: string | null): string {
  return `task:${fnv1a(goal === null ? name : `${name}\u0000${goal}`)}`;
}

/** The runs grouped by (name, goal); a card with something on now first, then by its newest run's place in the list. */
export function groupTasks(rows: readonly LoopRow[]): LoopTask[] {
  const byKey = new Map<string, LoopTask>();
  rows.forEach((row, place) => {
    const key = JSON.stringify([row.name, row.goal]);
    let task = byKey.get(key);
    if (task === undefined) {
      task = {
        key: taskKey(row.name, row.goal),
        name: row.name,
        goal: row.goal,
        runs: [],
        now: [],
        ended: [],
        place,
      };
      byKey.set(key, task);
    }
    task.runs.push(row);
    (isNow(row) ? task.now : task.ended).push(row);
  });
  return [...byKey.values()].sort(
    (a, b) => Number(b.now.length > 0) - Number(a.now.length > 0) || a.place - b.place,
  );
}

export type OptionsRepo = LoopOptions["repos"][number];

/** The options repo of a task: the one whose loop.json has the same name and goal; none when none or several do. */
export function matchRepo(
  task: Pick<LoopTask, "name" | "goal">,
  options: LoopOptions | undefined,
): OptionsRepo | null {
  // a row without its goal (C9: privacy semi and full) matches on the name alone; several matches still match none
  const found =
    options?.repos.filter((r) => r.name === task.name && (task.goal === null || r.goal === task.goal)) ?? [];
  return found.length === 1 ? (found[0] ?? null) : null;
}

/** "Version 3" (D9 P-16: never "v3"), or "A version (number not known)" when it is not. */
function versionName(approved: NonNullable<Approved>): string {
  return approved.version === null ? "A version (number not known)" : `Version ${String(approved.version)}`;
}

/**
 * The card's "Approved version" line (C9 U-4: one meaning, the version the user approved), from the options repo's
 * approved version: "v2, 0.680 on unseen days". The loop page says its approved version in the same words.
 */
export function bestText(approved: Approved, unseenLabel: string): string {
  if (approved === null) return "None yet";
  if (approved.unseen === null) return `${versionName(approved)} (no unseen score recorded)`;
  return `${versionName(approved)}, ${scoreText(approved.unseen)} on ${unseenLabel}`;
}

/** True when `a` is a better unseen score than `b` for the loop's direction. */
function beats(a: number, b: number, direction: "max" | "min"): boolean {
  return direction === "min" ? a < b : a > b;
}

/**
 * The quiet "Latest start" line: the newest run's starting version, when it scored better on the unseen items than the
 * approved version's recorded score and is another version number. Null in every other case (no approved score, no
 * start score yet, the same number: a newer grader's score for the same version is not a new start).
 */
export function latestStartText(
  detail: LoopDetail | undefined,
  approved: Approved,
  unseenLabel: string,
): string | null {
  if (detail === undefined || approved === null || approved.unseen === null || approved.version === null)
    return null;
  const start = detail.chart.points.find((p) => p.status === "start");
  if (start === undefined || start.unseen_mean === null || start.version === approved.version) return null;
  if (!beats(start.unseen_mean, approved.unseen, detail.loop.direction)) return null;
  return `Latest start: v${String(start.version)}, ${scoreText(start.unseen_mean)} on ${unseenLabel} (not approved)`;
}

/**
 * A run's best unseen score and its version: the best non-null average among the points that passed (null: none
 * scored). C9 U-1: a version rejected by the rules, crashed or turned down by you never counts as a run's top score.
 */
export function bestUnseen(detail: LoopDetail): { version: number; score: number } | null {
  let best: { version: number; score: number } | null = null;
  for (const p of detail.chart.points)
    if (
      passed(p) &&
      p.unseen_mean !== null &&
      (best === null || beats(p.unseen_mean, best.score, detail.loop.direction))
    )
      best = { version: p.version, score: p.unseen_mean };
  return best;
}

/**
 * C9 U-4: a History line's top score, never called "best" (that is the approved version): "top score 0.685 on unseen
 * days (not approved)", "(approved)" when it is the approved version's number, and no tag when that is not known.
 */
export function topScoreText(
  best: { version: number; score: number },
  approved: Approved | undefined,
  unseenLabel: string,
): string {
  const known = approved !== undefined && (approved === null || approved.version !== null);
  const tag = !known ? "" : approved?.version === best.version ? " (approved)" : " (not approved)";
  return `top score ${scoreText(best.score)} on ${unseenLabel}${tag}`;
}

/**
 * When a run started, in the header's date style plus the time ("Sat, Nov 22, 09:26"). C9 E-5: the run's `started_at`
 * when the collector serves it; else (an older collector) the earliest of the newest 200 feed lines, which for a run
 * with more lines is later than the real start. Null when neither is known.
 */
export function runDateText(run: {
  started_at?: number | null | undefined;
  feed?: readonly Pick<FeedLine, "at">[] | undefined;
}): string | null {
  const feed = run.feed ?? [];
  const at =
    run.started_at !== null && run.started_at !== undefined
      ? run.started_at
      : feed.length === 0
        ? null
        : Math.min(...feed.map((line) => line.at));
  return at === null ? null : `${formatDate(new Date(at * 1000))}, ${clockTime(at)}`;
}

/**
 * C9 U-2: the line above a Needs you card: which loop it is from (its goal, else its name) and when the run started,
 * "Schedules your day to match your calendar · started Tue, Nov 22, 22:49". D9 P-7: led by the loop's own name when the
 * goal is shown ("calendar: Schedules your day… · started …"), so two loops with like goals are told apart.
 */
export function cardLoopText(detail: LoopDetail): string {
  const date = runDateText(detail);
  const title = loopTitle(detail.loop);
  const named = title === detail.loop.name ? title : `${detail.loop.name}: ${title}`;
  return date === null ? named : `${named} · started ${date}`;
}

/** Why an ended run stopped, in the list's words (the same mapping as its state line). */
export function endText(row: LoopRow): string {
  return row.stop_reason === null
    ? "Stopped"
    : stopText(row.stop_reason, {
        iterations: row.iterations,
        plateau: row.turndowns,
        crashLimit: row.crashes,
      });
}

/** "9 runs · $14.30 spent all time" */
export function totalsText(task: Pick<LoopTask, "runs">): string {
  const spent = task.runs.reduce((sum, r) => sum + r.spent_usd, 0);
  const n = task.runs.length;
  return `${String(n)} ${n === 1 ? "run" : "runs"} · ${moneyText(spent)} spent all time`;
}
