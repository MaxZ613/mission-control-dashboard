import type { FeedLine } from "./api";

/*
 * 5.2 LX2 (user friction 2026-11-30): the activity feed folded by try. One try took four or five lines ("Proposed
 * version 6", its practice and check scores, the verdict); now each try is one line that opens to them. Grouping uses
 * only the fields each line's details already carry (numbers and fixed keys), never the sentence:
 * - `iteration` names the try outright (the runner's "Try N of M" line, "Tried k versions at once", a proposal crash);
 * - a line after a try's opening line belongs to that try, unless it names a version that try did not propose (a
 *   later decision on an older version, e.g. "You approved version 3" while try 4 waits): that one stays on its own;
 * - run-level lines (started, stopped, a cap reached) are always their own lines and end the current try;
 * - a run's tries are its own (planner review, LX2 fix round): the feed can hold more than one run, whose try numbers
 *   repeat, so every run-level line starts a fresh set of tries. A "Started" line also starts the next run number
 *   (`run`, counted from the oldest Started line kept; 0 before any); a stop only ends the run's tries, so a line after
 *   a stop never joins a try from before it;
 * - a line with no try to join stays on its own (LX3: unless it is part of a run's setup, below), so a feed without try
 *   markers loses nothing.
 *
 * 5.2 LX3 (user friction 2026-12-01): a run's setup folds too. The lines between a run's "Started" line and its first
 * try line (the practice score, the noise measurement, the unseen score, the free checks, a setup crash and its re-run,
 * a slot wait: whatever the runner serves there) join one setup block per run, the Started line its head. Found from
 * where they sit (after the start, before any try marker), never from the sentence. A stop ends the setup like it ends
 * a try; lines from before any kept Started line (a feed cut at 200 lines) have no head and stay on their own.
 */

/** One entry of the folded feed: a try (its lines newest first) or a line on its own. */
export type FeedBlock =
  | { kind: "try"; iteration: number; run: number; lines: FeedLine[] }
  | { kind: "setup"; run: number; lines: FeedLine[] }
  | { kind: "line"; run: number; line: FeedLine };

type TryBlock = Extract<FeedBlock, { kind: "try" }>;
type SetupBlock = Extract<FeedBlock, { kind: "setup" }>;

/** A feed line's kind (the runner's fixed wording and its details): a crash and a turn-down read differently. */
export function feedKind(line: FeedLine): "crash" | "turn-down" | "plain" {
  if (
    / crashed: /.test(line.text) ||
    line.text.startsWith("A proposal crashed") ||
    line.text.startsWith("Setting up crashed")
  )
    return "crash";
  if (typeof line.details["gate"] === "string" && line.details["gate"] !== "repeat") return "turn-down";
  return "plain";
}

function intOf(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) ? value : null;
}

/**
 * A run-level line: the runner's "Started" line (it carries the run id) or a stop (a reason without a rule, a version or
 * a try: a turn-down's reason always comes with its rule).
 */
export function isRunLine(line: FeedLine): boolean {
  const d = line.details;
  if (typeof d["run_id"] === "string") return true;
  return (
    typeof d["reason"] === "string" &&
    d["gate"] === undefined &&
    d["version"] === undefined &&
    d["iteration"] === undefined
  );
}

/** A "Proposed version N" line: the only one that carries both the version and the version it was built on. */
export function isProposal(line: FeedLine): boolean {
  return intOf(line.details["version"]) !== null && intOf(line.details["parent"]) !== null;
}

/** The versions a try proposed, newest first (from its own lines). */
export function proposedVersions(lines: readonly FeedLine[]): number[] {
  const out: number[] = [];
  for (const line of lines) {
    const v = intOf(line.details["version"]);
    if (v !== null && isProposal(line) && !out.includes(v)) out.push(v);
  }
  return out;
}

/**
 * The feed (served newest first) folded by try, newest first; a try sits where its first line happened. Each block
 * carries its run number, so the newest block's run is the latest run (the one the view model's tries describe).
 */
export function foldFeed(feed: readonly FeedLine[]): FeedBlock[] {
  const blocks: FeedBlock[] = []; // oldest first while building
  let tries = new Map<number, { block: TryBlock; versions: Set<number> }>();
  let current: number | null = null;
  let setup: SetupBlock | null = null; // LX3: the run's setup while no try has started
  let run = 0;
  for (let i = feed.length - 1; i >= 0; i--) {
    const line = feed[i];
    if (line === undefined) continue;
    if (isRunLine(line)) {
      tries = new Map(); // a run's tries are its own: the next run's "Try 1" is a new try
      current = null;
      setup = null;
      if (typeof line.details["run_id"] === "string") {
        run += 1;
        setup = { kind: "setup", run, lines: [line] };
        blocks.push(setup);
      } else blocks.push({ kind: "line", run, line });
      continue;
    }
    const iteration = intOf(line.details["iteration"]);
    const version = intOf(line.details["version"]);
    if (iteration === null && setup !== null) {
      setup.lines.unshift(line); // newest first, like the feed
      continue;
    }
    setup = null; // the first try line ends the setup
    let target: number | null = null;
    if (iteration !== null) {
      target = iteration;
      current = iteration;
    } else if (current !== null) {
      const known = tries.get(current)?.versions;
      if (version === null || isProposal(line) || known?.has(version) === true) target = current;
    }
    if (target === null) {
      blocks.push({ kind: "line", run, line });
      continue;
    }
    let entry = tries.get(target);
    if (entry === undefined) {
      entry = { block: { kind: "try", iteration: target, run, lines: [] }, versions: new Set() };
      tries.set(target, entry);
      blocks.push(entry.block);
    }
    entry.block.lines.unshift(line); // newest first, like the feed
    if (version !== null) entry.versions.add(version);
  }
  return blocks.reverse();
}

/**
 * 5.2 LX3: each feed line's run number, counted like foldFeed's (1 for the oldest kept Started line; 0 before any), so a
 * line's own run can be told apart from another run's lines whose version numbers repeat.
 */
export function runNumbers(feed: readonly FeedLine[]): number[] {
  const out = new Array<number>(feed.length).fill(0);
  let run = 0;
  for (let i = feed.length - 1; i >= 0; i--) {
    if (typeof feed[i]?.details["run_id"] === "string") run += 1;
    out[i] = run;
  }
  return out;
}

/**
 * The version a run started from, from its setup lines' details (the lines after its Started line at `startIndex` that
 * name a version, before any try marker or stop), or null when none says it.
 */
export function setupVersion(feed: readonly FeedLine[], startIndex: number): number | null {
  for (let j = startIndex - 1; j >= 0; j--) {
    const line = feed[j];
    if (line === undefined || isRunLine(line) || intOf(line.details["iteration"]) !== null) return null;
    const v = intOf(line.details["version"]);
    if (v !== null) return v;
  }
  return null;
}

/** What the latest run's view model says of its versions (its chart points); absent (null) for an earlier run. */
export type RunPoints = readonly { version: number; parent: number | null; status: string }[];

/**
 * 5.2 LX3: the version the check-score rule compared the turn-down at `index` with: the version its try built on, from
 * the same run's "Proposed version N" line (its `parent`), else the latest run's chart point. Null when neither says it.
 */
export function builtOn(feed: readonly FeedLine[], index: number, points: RunPoints | null): number | null {
  const version = intOf(feed[index]?.details["version"]);
  if (version === null) return null;
  const runs = runNumbers(feed);
  for (let j = index + 1; j < feed.length && runs[j] === runs[index]; j++) {
    const line = feed[j];
    if (line !== undefined && isProposal(line) && intOf(line.details["version"]) === version)
      return intOf(line.details["parent"]);
  }
  return points?.find((p) => p.version === version)?.parent ?? null;
}

/**
 * 5.2 LX3: the version that was active when the line at `index` happened. The unseen rules (the noise floor, the paired
 * and item checks) compare a candidate with it, and it is not the try's parent while a card waits. From served details
 * only, walking back through the same run:
 * - a card line (`card`) is that card's decision when an older line of the same card (the offer) is in the run, or when
 *   it is the card's only line (the offer cut off with the oldest lines); with the latest run's chart marking its
 *   version approved, that decision made it active (a turn-down leaves it as it was);
 * - an earlier run has no chart (`points` null) and can't tell an approval from a turn-down: a decision there makes it
 *   unknown; a card only offered by then leaves the active version as it was;
 * - the run's Started line ends the walk: the run's start version (setupVersion, else the latest run's "start" point);
 * - a feed cut before the run's start: known only when the latest run approved nothing (its start point).
 * Null when it can't be told.
 */
export function activeAt(feed: readonly FeedLine[], index: number, points: RunPoints | null): number | null {
  const runs = runNumbers(feed);
  const run = runs[index];
  const startPoint = () => points?.find((p) => p.status === "start")?.version ?? null;
  const seen = new Set<string>(); // cards met on the walk (their newest line older than `index` comes first)
  for (let j = index + 1; j < feed.length && runs[j] === run; j++) {
    const line = feed[j];
    if (line === undefined) continue;
    if (typeof line.details["run_id"] === "string") return setupVersion(feed, j) ?? startPoint();
    const card = line.details["card"];
    const version = intOf(line.details["version"]);
    if (typeof card !== "string" || version === null || seen.has(card)) continue;
    seen.add(card);
    let older = false;
    let newer = false;
    for (let k = 0; k < feed.length; k++) {
      if (runs[k] !== run || k === j || feed[k]?.details["card"] !== card) continue;
      if (k > j) older = true;
      else newer = true;
    }
    if (points === null) {
      if (older) return null; // decided before this line, but which way only the latest run's chart says
      continue;
    }
    const decision = older || !newer;
    if (decision && points.find((p) => p.version === version)?.status === "approved") return version;
  }
  if (points !== null && !points.some((p) => p.status === "approved")) return startPoint();
  return null;
}
