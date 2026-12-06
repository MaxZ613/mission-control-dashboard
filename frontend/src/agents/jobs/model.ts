import type { CheckCommand } from "@/api/agents";
import {
  isRestartJob,
  type Job,
  type JobFacts,
  type JobLaunch,
  type JobParam,
  type JobValue,
  type RestartFacts,
  type RestartWord,
} from "./api";

/*
 * C1b: the saved jobs' words and numbers, pure. Every sentence is built from fixed words and the numbers, booleans and
 * fixed labels the API serves (never from a job's output: none is kept). Plan §8: plain words, no raw ids in the text.
 */

/** One plain line of what each saved job does (a job the dashboard doesn't know yet gets a line from its env). */
export const JOB_BLURBS: Record<string, string> = {
  soak: "Watches the running app for a set time and checks its memory and every answer.",
  // C9 U-17: the job's own About line (pipeline-templates/jobs/full-tests.json), so the picker and the Hello summary match
  "full-tests":
    "Runs the full pytest suite in a new worktree at the commit you pick; the worktree and its branch stay after the run.",
};

/** C2u: the collector restart's name and line (fixed by its special kind, whatever its id or title). */
export const RESTART_TITLE = "Restart the collector";
export const RESTART_BLURB =
  "Stops the collector and starts it again through the logon task; running agents keep going.";

/** A job's name in the list and the Hello dialog: the restart's fixed name, else the job's own title. */
export const jobTitle = (job: Pick<Job, "title" | "special">): string =>
  isRestartJob(job) ? RESTART_TITLE : job.title;

export function jobBlurb(job: Pick<Job, "id" | "env" | "special">): string {
  if (isRestartJob(job)) return RESTART_BLURB;
  return (
    JOB_BLURBS[job.id] ??
    (job.env === "real"
      ? "A saved job that runs with your real profile."
      : "A saved job that runs in a sandbox.")
  );
}

/** What the form and the Hello dialog say for a job that runs with the user's real profile (plan 3.2). */
export const REAL_PROFILE_TEXT = "Runs with your real profile: it can read the app secret.";
/** The app port before prepare has looked for it. */
export const APP_PORT_PENDING_TEXT = "App port: found automatically when you review the job.";
/** The app port once prepare found it. */
export const appPortText = (port: number): string => `App port: ${String(port)} (found automatically)`;

const PARAM_LABELS: Record<string, string> = { minutes: "Minutes", commit: "Commit" };

/** A param's label: "App port" for a filled-in port, a known word, else its name in words ("max_items" → "Max items"). */
export function paramLabel(p: Pick<JobParam, "name" | "type">): string {
  if (p.type === "app_port") return "App port";
  const known = PARAM_LABELS[p.name];
  if (known !== undefined) return known;
  const words = p.name.replaceAll("_", " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The values a picked job starts with: each default, the newest commit offered; a filled-in kind has none. */
export function initialValues(job: Job): Record<string, JobValue> {
  const out: Record<string, JobValue> = {};
  for (const p of job.params) {
    if (p.type === "commit") {
      const first = p.choices[0];
      if (first !== undefined) out[p.name] = first;
    } else if (p.type !== "app_port") out[p.name] = p.default;
  }
  return out;
}

/** A request's values over the job's (only names and types the job offers, and only allowed values; else the default). */
export function requestValues(job: Job, given: Record<string, JobValue>): Record<string, JobValue> {
  const out = initialValues(job);
  for (const p of job.params) {
    const value = given[p.name];
    if (value === undefined) continue;
    if (p.type === "int" && typeof value === "number" && value >= p.min && value <= p.max)
      out[p.name] = value;
    else if (p.type === "choice" && typeof value === "string" && p.choices.includes(value))
      out[p.name] = value;
    else if (p.type === "bool" && typeof value === "boolean") out[p.name] = value;
    else if (p.type === "commit" && typeof value === "string" && p.choices.includes(value))
      out[p.name] = value;
  }
  return out;
}

/** What a request's values don't match in the job: values the form can't show as asked (a name the job lacks, a type
 * or value it doesn't offer now), and the job's chosen params the request gives no value for (the form would show the
 * default as if asked). Empty both ways: the form shows exactly what was asked. */
export interface RequestMismatch {
  notOffered: Record<string, JobValue>;
  missing: string[];
}

export function requestMismatch(job: Job, given: Record<string, JobValue>): RequestMismatch {
  const shown = requestValues(job, given);
  const notOffered: Record<string, JobValue> = {};
  for (const [name, value] of Object.entries(given)) {
    const param = job.params.find((p) => p.name === name);
    if (param?.type === "app_port") continue; // the collector fills it in itself
    if (param === undefined || shown[name] !== value) notOffered[name] = value;
  }
  const missing = job.params.filter((p) => p.type !== "app_port" && !(p.name in given)).map((p) => p.name);
  return { notOffered, missing };
}

export const hasMismatch = (m: RequestMismatch) =>
  m.missing.length > 0 || Object.keys(m.notOffered).length > 0;

/** The lines saying what a request asked for that the job doesn't offer now, and what it gave no value for. */
export function mismatchText(job: Job, m: RequestMismatch): string {
  const parts: string[] = [];
  if (Object.keys(m.notOffered).length > 0)
    parts.push(
      `The agent asked for ${requestValuesText(m.notOffered, job)}, which this job doesn't offer now.`,
    );
  if (m.missing.length > 0)
    parts.push(
      `The agent's request has no value for ${m.missing.map((name) => labelOf(job, name)).join(", ")}.`,
    );
  parts.push("The review shows exactly what it asked for, and may refuse it.");
  return parts.join(" ");
}

/** A param's label by name: the job's own param when it has one, else the name in words. */
function labelOf(job: Job | undefined, name: string): string {
  const param = job?.params.find((p) => p.name === name);
  return paramLabel(param ?? { name, type: "int" });
}

/** A choice's label in words ("fast_only" → "fast only"). */
export const choiceLabel = (choice: string): string => choice.replaceAll("_", " ");

/** What a job request whose values can't be read says (never the plain launch review). */
export const JOB_REQUEST_UNREADABLE_TEXT =
  "This job request's values could not be read. Wait a moment and try again, or dismiss it.";

/** Whether every chosen value is one the job allows (an empty commit list can't be picked from). */
export function valuesReady(job: Job, values: Record<string, JobValue>): boolean {
  return job.params.every((p) => {
    const value = values[p.name];
    if (p.type === "app_port") return true;
    if (p.type === "int")
      return typeof value === "number" && Number.isInteger(value) && value >= p.min && value <= p.max;
    if (p.type === "bool") return typeof value === "boolean";
    return typeof value === "string" && p.choices.includes(value);
  });
}

/** The params prepare is sent: the chosen ones only (prepare fills the app port itself). */
export function chosenParams(job: Job, values: Record<string, JobValue>): Record<string, JobValue> {
  const out: Record<string, JobValue> = {};
  for (const p of job.params) {
    const value = values[p.name];
    if (p.type !== "app_port" && value !== undefined) out[p.name] = value;
  }
  return out;
}

/** A value in words: yes/no, a commit by its short id, a choice's label in words, a number as is. */
export function valueText(value: JobValue): string {
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (typeof value === "string")
    return /^[0-9a-f]{40}$/.test(value) ? value.slice(0, 12) : choiceLabel(value);
  return String(value);
}

/** A request's values in a line: "Minutes: 30, Keep going: yes" (each by its label; a commit by its short id), in the
 * order given. */
export function requestValuesText(params: Record<string, JobValue>, job?: Job): string {
  return Object.entries(params)
    .map(([name, value]) => `${labelOf(job, name)}: ${valueText(value)}`)
    .join(", ");
}

/** A commit in the picker: its short id, the first one marked as the newest. */
export function commitLabel(commit: string, index: number): string {
  return index === 0 ? `${commit.slice(0, 12)} (newest)` : commit.slice(0, 12);
}

/** The app port prepare filled, read from the summary's Params line ("api 8123 (the app's port: ..."), or null. */
export function appPortFrom(summary: string, name: string): number | null {
  if (!/^[a-z][a-z_]{0,31}$/.test(name)) return null;
  const params = summary.split("\n").find((line) => line.startsWith("Params: "));
  if (params === undefined) return null;
  const match = new RegExp(`(?:^Params: |; )${name} (\\d{1,5}) \\(the app's port`).exec(params);
  const port = match?.[1] === undefined ? Number.NaN : Number(match[1]);
  return Number.isInteger(port) && port > 0 && port < 65536 ? port : null;
}

/* --- run detail: the job's result in one sentence ----------------------------------------------------------------- */

const count = (n: number): string => Math.round(n).toLocaleString("en-US");

/** "under 1 min", "14 min", "2 h 5 min". */
export function minutesText(seconds: number): string {
  if (seconds < 60) return "under 1 min";
  const m = Math.round(seconds / 60);
  if (m < 60) return `${String(m)} min`;
  const h = Math.floor(m / 60);
  return m % 60 === 0 ? `${String(h)} h` : `${String(h)} h ${String(m % 60)} min`;
}

const num = (summary: JobFacts["summary"], key: string): number | null => {
  const value = summary?.[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
};

const SUMMARY_STATE_TEXT: Record<"missing" | "invalid" | "oversized", string> = {
  missing: "it wrote no summary",
  invalid: "its summary could not be read",
  oversized: "its summary was too large to read",
};

/** The job's name in the sentence: a fixed word per known job, else "Saved job". */
export const JOB_NAMES: Record<string, string> = { soak: "Soak", "full-tests": "Full tests" };

/** How a job that didn't finish normally ended, in words; null when it ran to its end. */
function endWords(launch: JobLaunch): string | null {
  if (launch.status !== "ended") return launch.status === "stopping" ? "stopping" : "running";
  const timedOut = (launch.commands ?? []).find((c) => c.timed_out);
  if (timedOut !== undefined)
    return timedOut.duration_ms === null
      ? "timed out"
      : `timed out after ${minutesText(timedOut.duration_ms / 1000)}`;
  if (launch.end_reason === "limit") return "stopped at the time limit";
  if (launch.end_reason === "stopped") return "stopped by you";
  if (launch.end_reason === "error") return "could not start";
  if (launch.end_reason === "lost") return "lost (the run stopped being tracked)";
  return null;
}

/** "Soak, 60 min: passed. Memory 52 MB of 80; 1,124 of 1,124 answers ok". */
function soakSentence(launch: JobLaunch, job: JobFacts): string {
  const summary = job.summary;
  const planned =
    num(summary, "minutes") ?? (typeof job.params["minutes"] === "number" ? job.params["minutes"] : null);
  const head = planned === null ? "Soak" : `Soak, ${count(planned)} min`;
  const ended = endWords(launch);
  if (ended !== null) return `${head}: ${ended}.`;
  const { passed, disagree } = soakVerdict(launch);
  if (disagree) return `${head}: failed (its summary said passed, but it exited with an error).`;
  if (summary === null || job.summary_state !== "ok") {
    const why =
      job.summary_state !== null && job.summary_state !== "ok" ? SUMMARY_STATE_TEXT[job.summary_state] : null;
    return `${head}: ${passed ? "passed" : "failed"}${why === null ? "" : ` (${why})`}.`;
  }
  const parts: string[] = [];
  const ram = num(summary, "ram_mb_max");
  const budget = num(summary, "ram_mb_budget");
  if (ram !== null)
    parts.push(budget === null ? `Memory ${count(ram)} MB` : `Memory ${count(ram)} MB of ${count(budget)}`);
  const ok = num(summary, "answers_ok");
  const total = num(summary, "answers_total");
  if (ok !== null && total !== null) parts.push(`${count(ok)} of ${count(total)} answers ok`);
  return `${head}: ${passed ? "passed" : "failed"}.${parts.length === 0 ? "" : ` ${parts.join("; ")}.`}`;
}

/** A soak passed only when its summary and its exit agree (a crash after writing passed:true is a failure). */
function soakVerdict(launch: JobLaunch): { passed: boolean; disagree: boolean } {
  const exitOk = launch.outcome === "success";
  const said = launch.job?.summary?.["passed"];
  if (typeof said !== "boolean") return { passed: exitOk, disagree: false };
  return { passed: said && exitOk, disagree: said && !exitOk };
}

/** "Full tests: 2,931 passed, 0 failed, 14 min". */
function fullTestsSentence(launch: JobLaunch): string {
  const ended = endWords(launch);
  if (ended !== null) return `Full tests: ${ended}.`;
  const command: CheckCommand | undefined =
    (launch.commands ?? []).find((c) => c.check_kind === "pytest") ?? launch.commands?.[0];
  const seconds = command?.duration_ms != null ? command.duration_ms / 1000 : launch.elapsed_s;
  const counts = command?.counts ?? {};
  const passed = counts["pytest_passed"];
  if (passed === undefined) {
    const ok = launch.outcome === "success";
    return `Full tests: ${ok ? "finished" : "failed"}, no test counts found, ${minutesText(seconds)}.`;
  }
  const failed = counts["pytest_failed"] ?? 0;
  const errors = counts["pytest_errors"] ?? 0;
  const numbers = `${count(passed)} passed, ${count(failed)} failed${errors > 0 ? `, ${count(errors)} errors` : ""}, ${minutesText(seconds)}`;
  // a failed exit leads, whatever the counts say (0 failed with a failed exit is still a failure)
  if (launch.outcome !== "success") return `Full tests: failed (it exited with an error). ${numbers}.`;
  return `Full tests: ${numbers}.`;
}

/** Any other job: how it ended and how long it took. */
function otherSentence(launch: JobLaunch): string {
  const ended = endWords(launch);
  if (ended !== null) return `Saved job: ${ended}.`;
  const ok = launch.outcome === "success";
  return `Saved job: ${ok ? "passed" : "failed"}, ${minutesText(launch.elapsed_s)}.`;
}

/* --- C2u: the collector restart's result ------------------------------------------------------------------------- */

/** How a restart ended, in one word: the helper's word, or the launch's end reason when no word came back. */
export type RestartEnd = RestartWord | "lost" | "error";

/** Each end word's plain sentence: what happened, and what to check when it didn't work. Every result is read and shown
 * by a collector that is running (the next one, or the old one that never went), so none says to start it. */
export const RESTART_END_TEXT: Record<RestartEnd, string> = {
  ok: "The collector stopped and started again through its logon task.",
  "still running":
    "The collector didn't stop in time, or another copy kept running, so the restart brought up no new collector.",
  "task failed":
    "The logon task could not be started; the collector running now was started another way. Check 'Start the collector at logon'.",
  "no health":
    "No new collector answered in time after the logon task started. If this repeats, check 'Start the collector at logon'.",
  refused:
    "The restart helper refused its request (missing, too old, or not in the expected shape); it started the logon task again only if the collector had stopped.",
  unreadable: "The helper's result could not be read, so it is unknown whether the restart worked.",
  lost: "No result came back from the helper in time, so it is unknown whether the restart worked.",
  error: "The restart didn't go ahead and the collector kept running: try again.",
};

export const RESTARTING_TEXT = "Restarting…";

/** The restart's end word, or null while it is still going (prepared, or handed to the helper with no word yet). */
export function restartEnd(launch: JobLaunch, restart: RestartFacts): RestartEnd | null {
  if (restart.word !== null) return restart.word;
  if (launch.status !== "ended") return null;
  if (launch.end_reason === "error") return "error";
  // completed with no word it could read (a word outside the fixed set is served as none): unreadable; any other end
  // (lost, or a limit) brought no word back in time
  return launch.end_reason === "completed" ? "unreadable" : "lost";
}

/** "Restarted: ok, 14 s. The collector stopped…" (C2's own words), "Restart: no health, 75 s. …" for anything else, or
 * "Restarting…" while it goes. */
export function restartSentence(launch: JobLaunch, restart: RestartFacts): string {
  const end = restartEnd(launch, restart);
  if (end === null) return RESTARTING_TEXT;
  const took = restart.word !== null && restart.seconds !== null ? `, ${String(restart.seconds)} s` : "";
  return `${end === "ok" ? "Restarted" : "Restart"}: ${end}${took}. ${RESTART_END_TEXT[end]}`;
}

/** The run detail's one line for a job launch. */
export function jobSentence(launch: JobLaunch): string | null {
  if (launch.restart !== null) return restartSentence(launch, launch.restart);
  const job = launch.job;
  if (job === null) return null;
  if (job.id === "soak") return soakSentence(launch, job);
  if (job.id === "full-tests") return fullTestsSentence(launch);
  return otherSentence(launch);
}

/** Whether the line reads as a good result (the tone of its pill): passed, else a failure or still going. */
export function jobTone(launch: JobLaunch): "ok" | "bad" | "muted" {
  if (launch.restart !== null) {
    const end = restartEnd(launch, launch.restart);
    return end === null ? "muted" : end === "ok" ? "ok" : "bad";
  }
  if (launch.status !== "ended") return "muted";
  if (launch.end_reason !== "completed" || (launch.commands ?? []).some((c) => c.timed_out)) return "bad";
  return soakVerdict(launch).passed ? "ok" : "bad";
}

/** The raw numbers for the fold: the summary's fields, the params, then each command's counts and exit. */
export function rawRows(launch: JobLaunch): { label: string; value: string }[] {
  const rows: { label: string; value: string }[] = [];
  const restart = launch.restart;
  if (restart !== null) {
    rows.push({ label: "restart state", value: restart.state ?? "—" });
    rows.push({ label: "helper's word", value: restart.word ?? "—" });
    rows.push({ label: "took (s)", value: restart.seconds === null ? "—" : String(restart.seconds) });
    rows.push({ label: "end reason", value: launch.end_reason ?? "—" });
    return rows;
  }
  const job = launch.job;
  if (job === null) return rows;
  const shown = (value: JobValue): string =>
    typeof value === "number" ? String(value) : typeof value === "boolean" ? (value ? "yes" : "no") : value;
  for (const [key, value] of Object.entries(job.params))
    rows.push({
      label: `param ${key}`,
      value: typeof value === "string" && /^[0-9a-f]{40}$/.test(value) ? value.slice(0, 12) : shown(value),
    });
  for (const [key, value] of Object.entries(job.summary ?? {}))
    rows.push({ label: key, value: shown(value) });
  if (job.summary_state !== null) rows.push({ label: "summary file", value: job.summary_state });
  for (const c of launch.commands ?? []) {
    rows.push({ label: `${c.name} exit code`, value: c.exit_code === null ? "—" : String(c.exit_code) });
    if (c.duration_ms !== null)
      rows.push({ label: `${c.name} took (s)`, value: String(Math.round(c.duration_ms / 1000)) });
    for (const [key, value] of Object.entries(c.counts))
      rows.push({ label: `${c.name} ${key}`, value: String(value) });
  }
  return rows;
}
