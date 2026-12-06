import { z } from "zod";
import type { LaunchItem } from "@/api/agents";
import type { TestHealth } from "@/api/schemas";
import type { LaunchesWithJobs } from "@/agents/jobs/api";
import type { LoopRow } from "@/loops/api";
import { suiteStatus } from "../tests/Tests";
import type { SelectOption } from "../types";

/*
 * C8: the overnight report's counts and sentences (pure). Counts and fixed words only: no title, name, path or id is
 * ever put in a sentence, so the report says the same at every privacy level.
 */

export const DEFAULT_HOUR = "18";
const HOUR_RX = /^([0-9]|1[0-9]|2[0-3])$/;

/** The card's setting: the hour of yesterday the report starts from (a select's value is a string). */
export const overnightSettingsSchema = z
  .object({ since_hour: z.string().regex(HOUR_RX).default(DEFAULT_HOUR) })
  .default({ since_hour: DEFAULT_HOUR });
export type OvernightSettings = z.infer<typeof overnightSettingsSchema>;

const pad = (n: number): string => String(n).padStart(2, "0");

/** "18:00 yesterday". */
export const hourLabel = (hour: number): string => `${pad(hour)}:00 yesterday`;

export const HOUR_OPTIONS: readonly SelectOption[] = Array.from({ length: 24 }, (_, hour) => ({
  value: String(hour),
  label: hourLabel(hour),
}));

/** The hour a card's settings name (the default, 18, when they name none or an unreadable one). */
export function hourOf(settings: Record<string, unknown> | null): number {
  const value = settings?.["since_hour"];
  return typeof value === "string" && HOUR_RX.test(value) ? Number(value) : Number(DEFAULT_HOUR);
}

/** A report covers at least this much: the start is never less than 6 hours ago. */
export const MIN_SPAN_MS = 6 * 60 * 60 * 1000;

/** The latest `hour`:00 (local time) that is at least 6 hours ago: at 20:00 and at 00:30, 18:00 the day before. */
export function sinceMs(nowMs: number, hour: number): number {
  const start = new Date(nowMs);
  start.setHours(hour, 0, 0, 0);
  while (start.getTime() > nowMs - MIN_SPAN_MS) start.setDate(start.getDate() - 1);
  return start.getTime();
}

/** "18:00 yesterday", "02:00 today", "23:00 two days ago": the start as a person says it. */
export function sinceLabel(nowMs: number, since: number): string {
  const day = (ms: number): number => {
    const d = new Date(ms);
    d.setHours(0, 0, 0, 0);
    return d.getTime();
  };
  const days = Math.round((day(nowMs) - day(since)) / (24 * 60 * 60 * 1000));
  const when = days === 0 ? "today" : days === 1 ? "yesterday" : "two days ago";
  return `${pad(new Date(since).getHours())}:00 ${when}`;
}

const at = (ts: string | null): number => (ts === null ? Number.NaN : Date.parse(ts));

/** A launch ran in the window: it started or ended since then, or it is still going. */
export function ranSince(
  launch: Pick<LaunchItem, "started_at" | "ended_at" | "status">,
  since: number,
): boolean {
  return launch.status !== "ended" || at(launch.started_at) >= since || at(launch.ended_at) >= since;
}

export type Result = "running" | "passed" | "finished" | "failed" | "stopped" | "other";

/**
 * How one launch went: running, passed (a checks run whose checks passed), finished (an agent run that ended well),
 * failed, stopped (by the user or a limit), other. The same word on every line for the same result.
 */
export function resultOf(launch: LaunchItem): Result {
  if (launch.status !== "ended") return "running";
  if (launch.kind === "script" && launch.checks_passed !== null)
    return launch.checks_passed ? "passed" : "failed";
  if (launch.outcome === "fail" || launch.end_reason === "error" || launch.end_reason === "lost")
    return "failed";
  if (launch.end_reason === "stopped" || launch.end_reason === "limit") return "stopped";
  if (launch.outcome === "success") return launch.kind === "script" ? "passed" : "finished";
  return "other";
}

export type Tally = Record<Result, number> & { total: number };

const emptyTally = (): Tally => ({
  running: 0,
  passed: 0,
  finished: 0,
  failed: 0,
  stopped: 0,
  other: 0,
  total: 0,
});

export interface NightLaunches {
  launches: Tally;
  jobs: Tally;
}

/** The launches since `since`, split into saved jobs (a job or a collector restart) and every other launch. */
export function tallyLaunches(data: LaunchesWithJobs, since: number): NightLaunches {
  const jobIds = new Set(data.jobFacts.launches.map((l) => l.launch_id));
  const out: NightLaunches = { launches: emptyTally(), jobs: emptyTally() };
  for (const launch of data.launches) {
    if (!ranSince(launch, since)) continue;
    const tally = jobIds.has(launch.launch_id) ? out.jobs : out.launches;
    tally[resultOf(launch)] += 1;
    tally.total += 1;
  }
  return out;
}

export const count = (n: number, one: string, many = `${one}s`): string =>
  `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;

/** "(2 finished, 1 failed, 1 still running)": only the parts that are not zero, in a fixed order. */
function parts(tally: Tally): string {
  const words: [number, string][] = [
    [tally.passed, "passed"],
    [tally.finished, "finished"],
    [tally.failed, "failed"],
    [tally.stopped, "stopped"],
    [tally.running, "still running"],
    [tally.other, "ended another way"],
  ];
  const shown = words.filter(([n]) => n > 0).map(([n, word]) => `${n.toLocaleString("en-US")} ${word}`);
  return shown.length === 0 ? "" : ` (${shown.join(", ")})`;
}

/** "Launches: 4 ran (2 finished, 1 failed, 1 still running)." or "Launches: none ran." */
export function launchSentence(tally: Tally): string {
  if (tally.total === 0) return "Launches: none ran.";
  return `Launches: ${tally.total.toLocaleString("en-US")} ran${parts(tally)}.`;
}

/** "Saved jobs: 3 ran (2 passed, 1 failed)." or "Saved jobs: none ran." */
export function jobSentence(tally: Tally): string {
  if (tally.total === 0) return "Saved jobs: none ran.";
  return `Saved jobs: ${tally.total.toLocaleString("en-US")} ran${parts(tally)}.`;
}

export interface NightLoops {
  running: number;
  /** tries finished by the loops still running (a try in progress is not counted) */
  tries: number;
  /** loops with a version waiting for the user's OK */
  waiting: number;
}

/** The loops as they are now (the loop list has no times, so this part is "right now", not "since"). */
export function tallyLoops(rows: readonly LoopRow[]): NightLoops {
  const live = rows.filter((r) => r.status !== "stopped");
  return {
    running: live.length,
    // `iteration` is the try under way while one runs ("try 3 of 10"), and the tries done between them
    tries: live.reduce((sum, r) => sum + Math.max(0, r.iteration - (r.trying_version === null ? 0 : 1)), 0),
    waiting: rows.filter((r) => r.pending_version !== null).length,
  };
}

/** "Loops right now: 2 running, 9 tries done; 1 waits for your OK." */
export function loopSentence(loops: NightLoops): string {
  const waiting =
    loops.waiting === 0
      ? ""
      : `; ${count(loops.waiting, "loop")} ${loops.waiting === 1 ? "waits" : "wait"} for your OK`;
  if (loops.running === 0) return `Loops right now: none running${waiting}.`;
  return `Loops right now: ${loops.running.toLocaleString("en-US")} running, ${count(loops.tries, "try", "tries")} done${waiting}.`;
}

export interface NightTests {
  total: number;
  passed: number;
  failed: number;
  cutShort: number;
  running: number;
}

/**
 * The test suites whose latest run started since `since` (the record keeps each suite's latest run only, so a suite run
 * three times counts once), told the way the Build and test health card tells them.
 */
export function tallyTests(data: TestHealth, since: number): NightTests {
  const out: NightTests = { total: 0, passed: 0, failed: 0, cutShort: 0, running: 0 };
  for (const project of data.projects)
    for (const suite of Object.values(project.suites)) {
      if (suite === null) continue;
      const started = suite.running !== null ? suite.running.started_at : (suite.last?.started_at ?? null);
      if (started === null || !(Date.parse(started) >= since)) continue;
      const status = suiteStatus(suite).label;
      out.total += 1;
      if (status === "running") out.running += 1;
      else if (status === "passed") out.passed += 1;
      else if (status === "failed") out.failed += 1;
      else if (status === "cut short") out.cutShort += 1;
    }
  return out;
}

/** "Test runs: 3 suites (2 passed, 1 failed)." or "Test runs: none since then." */
export function testSentence(tests: NightTests): string {
  if (tests.total === 0) return "Test runs: none since then.";
  const words: [number, string][] = [
    [tests.passed, "passed"],
    [tests.failed, "failed"],
    [tests.cutShort, "cut short"],
    [tests.running, "still running"],
  ];
  const shown = words.filter(([n]) => n > 0).map(([n, word]) => `${n.toLocaleString("en-US")} ${word}`);
  return `Test runs: ${count(tests.total, "suite")}${shown.length === 0 ? "" : ` (${shown.join(", ")})`}.`;
}

/** "Waiting on you: 2 in Needs you." or "Nothing waits on you." */
export function waitingSentence(needsYou: number): string {
  if (needsYou === 0) return "Nothing waits on you.";
  return `Waiting on you: ${needsYou.toLocaleString("en-US")} in Needs you.`;
}
