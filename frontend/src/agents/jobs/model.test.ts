import { describe, expect, it } from "vitest";
import { SANDBOX_JOB_SUMMARY } from "@/agents/summaryFixtures";
import type { CheckCommand } from "@/api/agents";
import {
  isRestartJob,
  jobFactsSchema,
  jobLaunchesSchema,
  jobOptionsSchema,
  restartFactsSchema,
  type Job,
  type JobLaunch,
} from "./api";
import {
  RESTART_END_TEXT,
  jobTitle,
  appPortFrom,
  chosenParams,
  commitLabel,
  initialValues,
  jobBlurb,
  jobSentence,
  jobTone,
  minutesText,
  hasMismatch,
  mismatchText,
  paramLabel,
  rawRows,
  requestMismatch,
  requestValues,
  requestValuesText,
  valuesReady,
} from "./model";

/* C1b: the saved jobs' pure parts: the values a form starts with and sends, the words, and the run detail's sentence. */

const C1 = "c1".repeat(20);
const C2 = "c2".repeat(20);

const ALL_KINDS: Job = {
  id: "every-kind",
  title: "Every kind",
  version: "e".repeat(64),
  env: "sandbox",
  where: "worktree",
  params: [
    { name: "rounds", type: "int", min: 2, max: 9, default: 3 },
    { name: "level", type: "choice", choices: ["low", "high"], default: "high" },
    { name: "keep_going", type: "bool", default: false },
    { name: "commit", type: "commit", choices: [C1, C2] },
    { name: "api", type: "app_port" },
  ],
};

const SOAK_SUMMARY = {
  passed: true,
  minutes: 60,
  answers_ok: 1124,
  answers_total: 1124,
  ram_mb_max: 52.4,
  ram_mb_budget: 80,
};

function command(overrides: Partial<CheckCommand> = {}): CheckCommand {
  return {
    index: 0,
    name: "pytest",
    check: true,
    argv: ["python", "-m", "pytest", "-q"],
    check_kind: "pytest",
    exit_code: 0,
    timed_out: false,
    skipped: false,
    duration_ms: 840_000,
    counts: { pytest_passed: 2931, pytest_failed: 0 },
    ...overrides,
  };
}

function launch(
  overrides: Partial<JobLaunch> = {},
  job: Partial<NonNullable<JobLaunch["job"]>> = {},
): JobLaunch {
  return {
    launch_id: "c1b00001-0000-4000-8000-000000000001",
    restart: null,
    status: "ended",
    outcome: "success",
    end_reason: "completed",
    elapsed_s: 3640,
    commands: [command({ name: "soak", check_kind: null, counts: {}, duration_ms: 3_640_000 })],
    job: {
      id: "soak",
      env: "real",
      where: "export",
      params: { minutes: 60, api: 8123 },
      summary: SOAK_SUMMARY,
      summary_state: "ok",
      ...job,
    },
    ...overrides,
  };
}

const fullTests = (overrides: Partial<JobLaunch> = {}) =>
  launch(
    { commands: [command()], elapsed_s: 845, ...overrides },
    {
      id: "full-tests",
      env: "sandbox",
      where: "worktree",
      params: { commit: C1 },
      summary: null,
      summary_state: null,
    },
  );

describe("the form's values", () => {
  it("start at each default and the newest commit, and send only the chosen params", () => {
    expect(initialValues(ALL_KINDS)).toEqual({ rounds: 3, level: "high", keep_going: false, commit: C1 });
    expect(chosenParams(ALL_KINDS, { ...initialValues(ALL_KINDS), api: 9 })).toEqual({
      rounds: 3,
      level: "high",
      keep_going: false,
      commit: C1,
    });
    const noCommits: Job = { ...ALL_KINDS, params: [{ name: "commit", type: "commit", choices: [] }] };
    expect(initialValues(noCommits)).toEqual({});
    expect(valuesReady(noCommits, {})).toBe(false);
  });

  it("are ready only when every value is one the job allows", () => {
    const ok = initialValues(ALL_KINDS);
    expect(valuesReady(ALL_KINDS, ok)).toBe(true);
    expect(valuesReady(ALL_KINDS, { ...ok, rounds: 10 })).toBe(false);
    expect(valuesReady(ALL_KINDS, { ...ok, rounds: 1 })).toBe(false);
    expect(valuesReady(ALL_KINDS, { ...ok, rounds: 2.5 })).toBe(false);
    expect(valuesReady(ALL_KINDS, { ...ok, level: "medium" })).toBe(false);
    expect(valuesReady(ALL_KINDS, { ...ok, keep_going: "yes" })).toBe(false);
    expect(valuesReady(ALL_KINDS, { ...ok, commit: "f".repeat(40) })).toBe(false);
  });

  it("take a request's values only where the job allows them", () => {
    expect(
      requestValues(ALL_KINDS, { rounds: 7, level: "low", keep_going: true, commit: C2, api: 1, extra: 4 }),
    ).toEqual({ rounds: 7, level: "low", keep_going: true, commit: C2 });
    expect(requestValues(ALL_KINDS, { rounds: 99, level: "nope", keep_going: 1, commit: "x" })).toEqual(
      initialValues(ALL_KINDS),
    );
  });

  it("name the request values the form can't show as asked", () => {
    expect(
      requestMismatch(ALL_KINDS, { rounds: 7, level: "low", keep_going: true, commit: C2, api: 1 }),
    ).toEqual({ notOffered: {}, missing: [] });
    const off = requestMismatch(ALL_KINDS, { rounds: 99, level: "low", commit: "x", extra: 4 });
    expect(off).toEqual({ notOffered: { rounds: 99, commit: "x", extra: 4 }, missing: ["keep_going"] });
    expect(hasMismatch(off)).toBe(true);
    expect(
      hasMismatch(requestMismatch(ALL_KINDS, { rounds: 7, level: "low", keep_going: true, commit: C2 })),
    ).toBe(false); // the app port is never asked for: the collector fills it
    expect(mismatchText(ALL_KINDS, { notOffered: { rounds: 99 }, missing: [] })).toBe(
      "The agent asked for Rounds: 99, which this job doesn't offer now. The review shows exactly what it asked for, and may refuse it.",
    );
  });

  it("name every chosen param the request gives no value for", () => {
    const m = requestMismatch(ALL_KINDS, { rounds: 7 });
    expect(m).toEqual({ notOffered: {}, missing: ["level", "keep_going", "commit"] });
    expect(mismatchText(ALL_KINDS, m)).toBe(
      "The agent's request has no value for Level, Keep going, Commit. The review shows exactly what it asked for, and may refuse it.",
    );
    expect(mismatchText(ALL_KINDS, { notOffered: { rounds: 99 }, missing: ["commit"] })).toBe(
      "The agent asked for Rounds: 99, which this job doesn't offer now. The agent's request has no value for Commit. The review shows exactly what it asked for, and may refuse it.",
    );
  });
});

describe("the words", () => {
  it("names params plainly and says what each job does", () => {
    expect(paramLabel({ name: "api", type: "app_port" })).toBe("App port");
    expect(paramLabel({ name: "minutes", type: "int" })).toBe("Minutes");
    expect(paramLabel({ name: "keep_going", type: "bool" })).toBe("Keep going");
    expect(jobBlurb({ id: "soak", env: "real" })).toMatch(/^Watches the running app/);
    expect(jobBlurb({ id: "full-tests", env: "sandbox" })).toMatch(
      /^Runs the full pytest suite in a new worktree at the commit you pick/,
    );
    // C9 U-17: the picker's line is the job's own About line, word for word, as the Hello summary shows it
    const about = SANDBOX_JOB_SUMMARY.split("\n")
      .find((l) => l.startsWith("About: "))
      ?.slice("About: ".length);
    expect(jobBlurb({ id: "full-tests", env: "sandbox" })).toBe(about);
    expect(jobBlurb({ id: "new-job", env: "real" })).toBe("A saved job that runs with your real profile.");
    expect(jobBlurb({ id: "new-job", env: "sandbox" })).toBe("A saved job that runs in a sandbox.");
  });

  it("says a request's values in a line", () => {
    expect(requestValuesText({ minutes: 30, keep_going: true, quiet: false, commit: C1, level: "low" })).toBe(
      "Minutes: 30, Keep going: yes, Quiet: no, Commit: c1c1c1c1c1c1, Level: low",
    );
    expect(requestValuesText({})).toBe("");
    // by the job's own labels when it's known, and a choice's label in words
    expect(requestValuesText({ api: 8123, level: "fast_only" }, ALL_KINDS)).toBe(
      "App port: 8123, Level: fast only",
    );
  });

  it("shows a commit by its short id, the first as the newest", () => {
    expect(commitLabel(C1, 0)).toBe("c1c1c1c1c1c1 (newest)");
    expect(commitLabel(C2, 1)).toBe("c2c2c2c2c2c2");
  });

  it("reads the filled app port from the summary's params line only", () => {
    const summary = [
      "Job: Real-agent soak (soak), version 0123456789ab; a saved job, no model",
      "Params: minutes 30; api 8123 (the app's port: found from its own signed request, checked with a signed health answer)",
    ].join("\n");
    expect(appPortFrom(summary, "api")).toBe(8123);
    expect(appPortFrom("Params: api 8124 (the app's port", "api")).toBe(8124);
    expect(appPortFrom(summary, "port")).toBeNull();
    expect(appPortFrom("Job: api 8123 (the app's port", "api")).toBeNull();
    expect(appPortFrom("Params: api 70000 (the app's port", "api")).toBeNull();
    expect(appPortFrom(summary, "a.i")).toBeNull(); // never a pattern from a name
  });

  it("says a time in minutes", () => {
    expect(minutesText(30)).toBe("under 1 min");
    expect(minutesText(840)).toBe("14 min");
    expect(minutesText(3600)).toBe("1 h");
    expect(minutesText(7500)).toBe("2 h 5 min");
  });
});

describe("the run detail's sentence", () => {
  it("says a soak's result from its summary numbers", () => {
    expect(jobSentence(launch())).toBe(
      "Soak, 60 min: passed. Memory 52 MB of 80; 1,124 of 1,124 answers ok.",
    );
    expect(jobTone(launch())).toBe("ok");
    const failed = launch(
      { outcome: "fail" },
      { summary: { ...SOAK_SUMMARY, passed: false, ram_mb_max: 91, answers_ok: 551, answers_total: 562 } },
    );
    expect(jobSentence(failed)).toBe("Soak, 60 min: failed. Memory 91 MB of 80; 551 of 562 answers ok.");
    expect(jobTone(failed)).toBe("bad");
    expect(jobSentence(launch({}, { summary: { passed: true } }))).toBe("Soak, 60 min: passed.");
    expect(jobSentence(launch({}, { summary: { passed: true, ram_mb_max: 40 } }))).toBe(
      "Soak, 60 min: passed. Memory 40 MB.",
    );
    // a crash after the summary said passed: the exit wins, and the sentence says they disagree
    const crashed = launch({ outcome: "fail" });
    expect(jobSentence(crashed)).toBe(
      "Soak, 60 min: failed (its summary said passed, but it exited with an error).",
    );
    expect(jobTone(crashed)).toBe("bad");
  });

  it("says when a soak wrote no readable summary, or was cut short", () => {
    expect(jobSentence(launch({ outcome: "fail" }, { summary: null, summary_state: "missing" }))).toBe(
      "Soak, 60 min: failed (it wrote no summary).",
    );
    expect(jobSentence(launch({ outcome: "fail" }, { summary: null, summary_state: "invalid" }))).toBe(
      "Soak, 60 min: failed (its summary could not be read).",
    );
    expect(jobSentence(launch({ outcome: "fail" }, { summary: null, summary_state: "oversized" }))).toBe(
      "Soak, 60 min: failed (its summary was too large to read).",
    );
    expect(jobSentence(launch({ outcome: "success" }, { summary: null, summary_state: null }))).toBe(
      "Soak, 60 min: passed.",
    );
    const timedOut = launch({
      outcome: "fail",
      commands: [command({ name: "soak", timed_out: true, duration_ms: 3_900_000 })],
    });
    expect(jobSentence(timedOut)).toBe("Soak, 60 min: timed out after 1 h 5 min.");
    expect(jobTone(timedOut)).toBe("bad");
    expect(jobSentence(launch({ end_reason: "limit", outcome: "fail" }))).toBe(
      "Soak, 60 min: stopped at the time limit.",
    );
    expect(jobSentence(launch({ end_reason: "stopped" }))).toBe("Soak, 60 min: stopped by you.");
    expect(jobSentence(launch({ end_reason: "error" }, { summary: null }))).toBe(
      "Soak, 60 min: could not start.",
    );
    expect(jobSentence(launch({ end_reason: "lost" }))).toBe(
      "Soak, 60 min: lost (the run stopped being tracked).",
    );
    expect(jobSentence(launch({ status: "running" }))).toBe("Soak, 60 min: running.");
    expect(jobSentence(launch({ status: "stopping" }))).toBe("Soak, 60 min: stopping.");
    expect(jobTone(launch({ status: "running" }))).toBe("muted");
    expect(jobSentence(launch({}, { params: {}, summary: { passed: true } }))).toBe("Soak: passed.");
  });

  it("says a full test run's counts and time", () => {
    expect(jobSentence(fullTests())).toBe("Full tests: 2,931 passed, 0 failed, 14 min.");
    expect(jobTone(fullTests())).toBe("ok");
    const failed = fullTests({
      outcome: "fail",
      commands: [
        command({ exit_code: 1, counts: { pytest_passed: 2925, pytest_failed: 6, pytest_errors: 2 } }),
      ],
    });
    expect(jobSentence(failed)).toBe(
      "Full tests: failed (it exited with an error). 2,925 passed, 6 failed, 2 errors, 14 min.",
    );
    expect(jobTone(failed)).toBe("bad");
    // a failed exit leads even when the counts show nothing failed
    const zeroFailed = fullTests({
      outcome: "fail",
      commands: [command({ exit_code: 3, counts: { pytest_passed: 2931, pytest_failed: 0 } })],
    });
    expect(jobSentence(zeroFailed)).toBe(
      "Full tests: failed (it exited with an error). 2,931 passed, 0 failed, 14 min.",
    );
    expect(jobTone(zeroFailed)).toBe("bad");
    expect(
      jobSentence(fullTests({ outcome: "fail", commands: [command({ exit_code: 4, counts: {} })] })),
    ).toBe("Full tests: failed, no test counts found, 14 min.");
    expect(jobSentence(fullTests({ commands: [command({ counts: {}, duration_ms: null })] }))).toBe(
      "Full tests: finished, no test counts found, 14 min.",
    );
    expect(
      jobSentence(
        fullTests({ outcome: "fail", commands: [command({ timed_out: true, duration_ms: 5_400_000 })] }),
      ),
    ).toBe("Full tests: timed out after 1 h 30 min.");
    expect(
      jobSentence(
        fullTests({ outcome: "fail", commands: [command({ timed_out: true, duration_ms: null })] }),
      ),
    ).toBe("Full tests: timed out.");
  });

  it("says any other job's end, and nothing for a launch with no job", () => {
    const other = launch({ elapsed_s: 125 }, { id: "nightly", summary: null, summary_state: null });
    expect(jobSentence(other)).toBe("Saved job: passed, 2 min.");
    expect(jobSentence({ ...other, outcome: "fail" })).toBe("Saved job: failed, 2 min.");
    expect(jobSentence({ ...other, end_reason: "limit" })).toBe("Saved job: stopped at the time limit.");
    expect(jobSentence({ ...other, job: null })).toBeNull();
    expect(jobTone({ ...other, outcome: "fail" })).toBe("bad");
  });

  it("lists the raw numbers for the fold (short commits, yes/no, each command's exit and counts)", () => {
    expect(rawRows(fullTests())).toEqual([
      { label: "param commit", value: "c1c1c1c1c1c1" },
      { label: "pytest exit code", value: "0" },
      { label: "pytest took (s)", value: "840" },
      { label: "pytest pytest_passed", value: "2931" },
      { label: "pytest pytest_failed", value: "0" },
    ]);
    const rows = rawRows(
      launch({ commands: [command({ name: "soak", exit_code: null, duration_ms: null, counts: {} })] }),
    );
    expect(rows).toContainEqual({ label: "passed", value: "yes" });
    expect(rows).toContainEqual({ label: "ram_mb_max", value: "52.4" });
    expect(rows).toContainEqual({ label: "summary file", value: "ok" });
    expect(rows).toContainEqual({ label: "soak exit code", value: "—" });
    expect(rawRows({ ...launch(), job: null })).toEqual([]);
    expect(rawRows(launch({}, { params: { level: "low" }, summary: null, summary_state: null }))[0]).toEqual({
      label: "param level",
      value: "low",
    });
  });
});

describe("the job schemas", () => {
  it("drop a malformed job or launch and keep the rest", () => {
    const options = jobOptionsSchema.parse({
      ok: true,
      template_commit: C1,
      jobs: [
        ALL_KINDS,
        { ...ALL_KINDS, id: "Bad Id" },
        { ...ALL_KINDS, id: "bad-default", params: [{ name: "n", type: "int", min: 1, max: 5, default: 9 }] },
        {
          ...ALL_KINDS,
          id: "bad-choice",
          params: [{ name: "c", type: "choice", choices: ["a"], default: "b" }],
        },
      ],
    });
    expect(options.jobs.map((j) => j.id)).toEqual(["every-kind"]);
    expect(jobOptionsSchema.parse({ ok: true, template_commit: "nope" })).toEqual({
      ok: true,
      template_commit: null,
      jobs: [],
    });
    expect(jobFactsSchema.safeParse({ ...launch().job, params: { minutes: "Sixty minutes" } }).success).toBe(
      false,
    );
    const launches = jobLaunchesSchema.parse({
      launches: [launch(), { ...launch(), job: null }, { ...launch(), launch_id: "x" }],
      requests: [
        {
          request_id: "5e6f7a8b-0000-4000-8000-00000000000c",
          template_id: "soak",
          repo: "h:7a6b5c4d3e2f1a0b",
          job: true,
          params: { minutes: 30 },
        },
        {
          request_id: "5e6f7a8b-0000-4000-8000-00000000000d",
          template_id: "implementer",
          repo: "h:7a6b5c4d3e2f1a0b",
          job: false,
          params: null,
        },
      ],
    });
    expect(launches.launches).toHaveLength(1);
    expect(launches.requests.map((r) => r.template_id)).toEqual(["soak"]);
  });
});

/* --- C2u: the collector restart ------------------------------------------------------------------------------------ */

/** The restart option exactly as C2 serves it (core/agents/api.py c1a_job_options). */
const RESTART: Job = {
  id: "restart-collector",
  title: "Restart the collector",
  version: "7".repeat(64),
  env: "real",
  where: "special",
  special: "collector-restart",
  params: [],
};

function restartLaunch(
  restart: NonNullable<JobLaunch["restart"]>,
  overrides: Partial<JobLaunch> = {},
): JobLaunch {
  return launch({ job: null, commands: null, elapsed_s: 20, restart, ...overrides });
}

describe("the collector restart", () => {
  it("is accepted exactly as C2 serves it, and every other mix is dropped", () => {
    const variants: unknown[] = [
      { ...RESTART, id: "variant-sandbox", env: "sandbox" },
      { ...RESTART, id: "variant-export", where: "export" }, // a special kind on a job with code: dropped
      { ...RESTART, id: "variant-worktree", where: "worktree" },
      { ...RESTART, id: "variant-unknown", special: "something-else" },
      { ...RESTART, id: "variant-null", special: null },
      {
        ...RESTART,
        id: "variant-params",
        params: [{ name: "minutes", type: "int", min: 1, max: 5, default: 2 }],
      },
      { ...RESTART, id: "variant-no-params", params: undefined },
      { ...RESTART, id: "variant-no-special", special: undefined }, // where "special" without its kind
      { ...ALL_KINDS, id: "variant-plain-special", special: "collector-restart" }, // a plain job naming the kind
      { ...RESTART, id: "Bad Id" },
      { ...RESTART, id: "variant-version", version: "nope" },
    ];
    const options = jobOptionsSchema.parse({
      ok: true,
      template_commit: C1,
      jobs: [ALL_KINDS, RESTART, ...variants],
    });
    expect(options.jobs.map((j) => j.id)).toEqual(["every-kind", "restart-collector"]);
    const restart = options.jobs[1];
    expect(restart).toEqual(RESTART);
    expect(restart !== undefined && isRestartJob(restart)).toBe(true);
    expect(isRestartJob(ALL_KINDS)).toBe(false);
  });

  it("is listed by its own name and line, whatever its title", () => {
    expect(jobTitle({ ...RESTART, title: "Something else" })).toBe("Restart the collector");
    expect(jobBlurb(RESTART)).toBe(
      "Stops the collector and starts it again through the logon task; running agents keep going.",
    );
    expect(jobTitle(ALL_KINDS)).toBe("Every kind");
    expect(initialValues(RESTART)).toEqual({});
    expect(valuesReady(RESTART, {})).toBe(true);
    expect(chosenParams(RESTART, {})).toEqual({});
  });

  it("keeps a restart launch (it has no job facts) and reads its facts strictly", () => {
    const parsed = jobLaunchesSchema.parse({
      launches: [
        { ...restartLaunch({ state: "done", word: "ok", seconds: 14 }) },
        {
          ...restartLaunch({ state: "done", word: "ok", seconds: 14 }),
          launch_id: "c2b00002-0000-4000-8000-000000000002",
          restart: { state: "gone", word: "maybe", seconds: 99999 },
        },
        {
          ...restartLaunch({ state: "done", word: "ok", seconds: 14 }),
          launch_id: "c2b00003-0000-4000-8000-000000000003",
          restart: null,
        },
      ],
    });
    expect(parsed.launches.map((l) => l.restart)).toEqual([
      { state: "done", word: "ok", seconds: 14 },
      { state: null, word: null, seconds: null }, // each field off on its own
    ]);
    expect(restartFactsSchema.parse({ state: "handed", word: "lost", seconds: 1.5 })).toEqual({
      state: "handed",
      word: null, // lost is an end reason, never a helper word
      seconds: null,
    });
  });

  it.each([
    ["ok", 14, "Restarted: ok, 14 s. The collector stopped and started again through its logon task.", "ok"],
    [
      "still running",
      152,
      "Restart: still running, 152 s. The collector didn't stop in time, or another copy kept running, so the restart brought up no new collector.",
      "bad",
    ],
    [
      "task failed",
      151,
      "Restart: task failed, 151 s. The logon task could not be started; the collector running now was started another way. Check 'Start the collector at logon'.",
      "bad",
    ],
    [
      "no health",
      75,
      "Restart: no health, 75 s. No new collector answered in time after the logon task started. If this repeats, check 'Start the collector at logon'.",
      "bad",
    ],
    [
      "unreadable",
      null,
      "Restart: unreadable. The helper's result could not be read, so it is unknown whether the restart worked.",
      "bad",
    ],
  ] as const)("says the helper's word %s in a plain sentence", (word, seconds, sentence, tone) => {
    const l = restartLaunch({ state: "done", word, seconds });
    expect(jobSentence(l)).toBe(sentence);
    expect(jobTone(l)).toBe(tone);
    expect(RESTART_END_TEXT[word]).toBe(sentence.slice(sentence.indexOf(". ") + 2));
  });

  it("says lost and error from the end reason when no word came back", () => {
    const lost = restartLaunch(
      { state: "ended", word: null, seconds: null },
      { end_reason: "lost", outcome: null },
    );
    expect(jobSentence(lost)).toBe(
      "Restart: lost. No result came back from the helper in time, so it is unknown whether the restart worked.",
    );
    expect(jobTone(lost)).toBe("bad");
    const error = restartLaunch({ state: "ended", word: null, seconds: null }, { end_reason: "error" });
    expect(jobSentence(error)).toBe(
      "Restart: error. The restart didn't go ahead and the collector kept running: try again.",
    );
    const limit = restartLaunch({ state: "ended", word: null, seconds: null }, { end_reason: "limit" });
    expect(jobSentence(limit)).toMatch(/^Restart: lost\. /);
    // completed with a word the API couldn't read (served as none): unreadable, never a time
    const unread = restartLaunch({ state: "done", word: null, seconds: 30 });
    expect(jobSentence(unread)).toMatch(/^Restart: unreadable\. /);
    // no advice to start a collector: every result is shown by a running one
    expect(Object.values(RESTART_END_TEXT).some((t) => /Terminal tab|isn't running/.test(t))).toBe(false);
  });

  it("says Restarting… while it is prepared or handed, and keeps the raw facts for the fold", () => {
    for (const state of ["starting", "handed"] as const) {
      const going = restartLaunch(
        { state, word: null, seconds: null },
        { status: "running", end_reason: null, outcome: null },
      );
      expect(jobSentence(going)).toBe("Restarting…");
      expect(jobTone(going)).toBe("muted");
    }
    expect(rawRows(restartLaunch({ state: "done", word: "no health", seconds: 75 }))).toEqual([
      { label: "restart state", value: "done" },
      { label: "helper's word", value: "no health" },
      { label: "took (s)", value: "75" },
      { label: "end reason", value: "completed" },
    ]);
    expect(rawRows(restartLaunch({ state: null, word: null, seconds: null }, { end_reason: null }))).toEqual([
      { label: "restart state", value: "—" },
      { label: "helper's word", value: "—" },
      { label: "took (s)", value: "—" },
      { label: "end reason", value: "—" },
    ]);
  });
});
