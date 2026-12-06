import type { LaunchItem } from "@/api/agents";
import { TEST_SUITES, type TestHealth, type TestSuiteName } from "@/api/schemas";
import type { Job, LaunchesWithJobs } from "@/agents/jobs/api";
import { jobTitle, RESTART_TITLE } from "@/agents/jobs/model";
import type { StatusTone } from "@/ui";
import { suiteStatus } from "../tests/Tests";
import { ranSince, resultOf, type NightLoops, type Result } from "./night";

/*
 * wi-h2: the overnight report as groups of rows (pure). Problems first: Failed, then Waiting on you, Running and Done. A
 * row is one launch, one saved-job run or one test suite's latest run: its time, a fixed name and a status word. Names
 * are fixed labels only (a launch's template id, a saved job's id, the restart's fixed name, a suite's kind), never a
 * title, goal, project, repo or path, so the rows read the same at every privacy level, as the sentences do.
 */

export type GroupId = "failed" | "waiting" | "running" | "done";

/** The order the groups are shown in (problems first); an empty group is not shown. */
export const GROUP_ORDER: readonly GroupId[] = ["failed", "waiting", "running", "done"];

export const GROUP_TITLES: Record<GroupId, string> = {
  failed: "Failed",
  waiting: "Waiting on you",
  running: "Running",
  done: "Done",
};

export const GROUP_TONES: Record<GroupId, StatusTone> = {
  failed: "bad",
  waiting: "warn",
  running: "muted",
  done: "ok",
};

/** Where a row goes when clicked: the Agents page (or its grid layout), or the layout with the test card. */
export type RowTarget = "agents" | "tests";

export interface NightRow {
  key: string;
  /** when it started (ms), or null for a "right now" row */
  at: number | null;
  name: string;
  status: string;
  tone: StatusTone;
  group: GroupId;
  target: RowTarget;
  /** a run (counted in the headline), not a "right now" count such as the loops or Needs you */
  run: boolean;
  /** how many things the row stands for (1 for a run; the count for a "right now" row) */
  count: number;
}

const RESULT_WORD: Record<Result, string> = {
  running: "running",
  passed: "passed",
  finished: "finished",
  failed: "failed",
  stopped: "stopped",
  other: "ended",
};

export const RESULT_TONE: Record<Result, StatusTone> = {
  running: "muted",
  passed: "ok",
  finished: "ok",
  failed: "bad",
  stopped: "warn",
  other: "muted",
};

/**
 * Which group a launch goes to. A stopped launch is Done with an amber pill, not Failed: a stop is the user's choice (or
 * the limit they set), not a failure. "ended another way" (other) is Done with a muted pill.
 */
export const RESULT_GROUP: Record<Result, GroupId> = {
  running: "running",
  passed: "done",
  finished: "done",
  failed: "failed",
  stopped: "done",
  other: "done",
};

export const SUITE_NAMES: Record<TestSuiteName, string> = {
  pytest: "pytest",
  vitest: "Vitest",
  playwright: "Playwright",
};

const parse = (ts: string | null): number | null => {
  if (ts === null) return null;
  const ms = Date.parse(ts);
  return Number.isNaN(ms) ? null : ms;
};

/** The saved jobs' titles by id (the committed templates' fixed labels, as the pad and the jobs dialog show them at
 * every level). If saved jobs ever become user-written, these titles must be wrapped in `<Private level="names">`. */
export function jobTitles(jobs: readonly Job[]): ReadonlyMap<string, string> {
  return new Map(jobs.map((job) => [job.id, jobTitle(job)]));
}

/** A launch's fixed name: the restart's own name, a saved job's title (its id until the titles are read), else the
 * launch's template id. */
export function launchName(
  launch: LaunchItem,
  jobId: string | undefined,
  titles: ReadonlyMap<string, string> = new Map(),
): string {
  if (launch.restart !== null && launch.restart !== undefined) return RESTART_TITLE;
  if (jobId !== undefined) return titles.get(jobId) ?? jobId;
  return launch.template_id ?? "launch";
}

/** One row per launch that ran since `since` (saved jobs and restarts included). */
export function launchRows(
  data: LaunchesWithJobs,
  since: number,
  titles: ReadonlyMap<string, string> = new Map(),
): NightRow[] {
  const jobOf = new Map(data.jobFacts.launches.map((l) => [l.launch_id, l.job?.id]));
  return data.launches
    .filter((launch) => ranSince(launch, since))
    .map((launch) => {
      const result = resultOf(launch);
      return {
        key: `launch-${launch.launch_id}`,
        at: parse(launch.started_at) ?? parse(launch.ended_at),
        name: launchName(launch, jobOf.get(launch.launch_id), titles),
        status: RESULT_WORD[result],
        tone: RESULT_TONE[result],
        group: RESULT_GROUP[result],
        target: "agents" as const,
        run: true,
        count: 1,
      };
    });
}

/** One row per test suite whose latest run started since `since` (as tallyTests counts them); suites of the same kind
 * and status in different projects merge into one row with their count. */
export function testRows(data: TestHealth, since: number): NightRow[] {
  const rows: NightRow[] = [];
  data.projects.forEach((project) => {
    for (const name of TEST_SUITES) {
      const suite = project.suites[name];
      if (suite === null) continue;
      const started = parse(
        suite.running !== null ? suite.running.started_at : (suite.last?.started_at ?? null),
      );
      if (started === null || started < since) continue;
      const status = suiteStatus(suite);
      const group: GroupId =
        status.label === "running"
          ? "running"
          : status.label === "failed" || status.label === "cut short"
            ? "failed"
            : "done";
      // rows that would read the same (the project name can't be shown) merge: "Vitest tests ×2", the newest time
      const key = `tests-${name}-${status.label}`;
      const same = rows.find((r) => r.key === key);
      if (same !== undefined) {
        same.count += 1;
        same.at = Math.max(same.at ?? started, started);
        same.name = `${SUITE_NAMES[name]} tests ×${String(same.count)}`;
        continue;
      }
      rows.push({
        key,
        at: started,
        name: `${SUITE_NAMES[name]} tests`,
        status: status.label,
        tone:
          status.tone === "red"
            ? "bad"
            : status.tone === "green"
              ? "ok"
              : status.tone === "amber"
                ? "warn"
                : "muted",
        group,
        target: "tests",
        run: true,
        count: 1,
      });
    }
  });
  return rows;
}

const nf = (n: number): string => n.toLocaleString("en-US");

/** The "right now" rows: what waits in Needs you and the loops waiting for an OK. (The loops still running are told by
 * the loops sentence: a Running row for them would make the group's count disagree with the headline's runs.) */
export function nowRows(needsYou: number, loops: NightLoops | null): NightRow[] {
  const rows: NightRow[] = [];
  const now = (
    key: string,
    name: string,
    count: number,
    status: string,
    group: GroupId,
    tone: StatusTone,
  ): NightRow => ({
    key,
    count,
    at: null,
    name,
    status,
    tone,
    group,
    target: "agents",
    run: false,
  });
  if (needsYou > 0)
    rows.push(now("needs-you", "Needs you", needsYou, `${nf(needsYou)} waiting`, "waiting", "warn"));
  if (loops !== null && loops.waiting > 0)
    rows.push(
      now(
        "loops-waiting",
        "Loops",
        loops.waiting,
        `${nf(loops.waiting)} waiting for your OK`,
        "waiting",
        "warn",
      ),
    );
  return rows;
}

export interface NightGroup {
  id: GroupId;
  title: string;
  tone: StatusTone;
  rows: NightRow[];
}

/** The non-empty groups in GROUP_ORDER, each newest first (the "right now" rows at the top). */
export function groupRows(rows: readonly NightRow[]): NightGroup[] {
  return GROUP_ORDER.map((id) => ({
    id,
    title: GROUP_TITLES[id],
    tone: GROUP_TONES[id],
    rows: rows
      .filter((r) => r.group === id)
      .sort((a, b) => (b.at ?? Number.POSITIVE_INFINITY) - (a.at ?? Number.POSITIVE_INFINITY)),
  })).filter((g) => g.rows.length > 0);
}

export interface Headline {
  runs: number;
  done: number;
  failed: number;
  running: number;
  /** what waits on you right now (Needs you plus the loops waiting for an OK) */
  waiting: number;
  /** the launches' cost since then, when at least one launch has a cost; null otherwise */
  costUsd: number | null;
}

export function headlineOf(
  rows: readonly NightRow[],
  launches: readonly LaunchItem[],
  since: number,
): Headline {
  const runs = rows.filter((r) => r.run);
  const sum = (list: readonly NightRow[]): number => list.reduce((n, r) => n + r.count, 0);
  const costs = launches
    .filter((l) => ranSince(l, since))
    .map((l) => l.cost_usd)
    .filter((c): c is number => c !== null);
  const waiting = rows.filter((r) => r.group === "waiting").reduce((sum, r) => sum + r.count, 0);
  return {
    runs: sum(runs),
    done: sum(runs.filter((r) => r.group === "done")),
    failed: sum(runs.filter((r) => r.group === "failed")),
    running: sum(runs.filter((r) => r.group === "running")),
    waiting,
    costUsd: costs.length === 0 ? null : costs.reduce((a, b) => a + b, 0),
  };
}

/** "4 runs · 3 done · 1 failed": the runs only (the cost is added by the component, masked as an amount; what waits on
 * you is not a run, so it is told apart by `waitingText`). */
export function headlineText(h: Headline): string {
  const parts = [h.runs === 0 ? "No runs" : `${nf(h.runs)} ${h.runs === 1 ? "run" : "runs"}`];
  if (h.done > 0) parts.push(`${nf(h.done)} done`);
  if (h.failed > 0) parts.push(`${nf(h.failed)} failed`);
  if (h.running > 0) parts.push(`${nf(h.running)} running`);
  return parts.join(" · ");
}

/** "7 waiting on you", or "" when nothing waits. */
export function waitingText(h: Headline): string {
  return h.waiting > 0 ? `${nf(h.waiting)} waiting on you` : "";
}

/** "$0.42", "<$0.01", "$0.00": the launches' cost as the Agents page writes it. */
export function costText(usd: number): string {
  return usd > 0 && usd < 0.01 ? "<$0.01" : `$${usd.toFixed(2)}`;
}

const pad = (n: number): string => String(n).padStart(2, "0");

/** "22:14" (local time), or "now" for a "right now" row. */
export function clockText(at: number | null): string {
  if (at === null) return "now";
  const d = new Date(at);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
