import { z } from "zod";
import {
  checkCommandsSchema,
  END_REASONS,
  LAUNCH_STATUSES,
  LAUNCHES_KEY,
  launchesPath,
  launchesSchema,
  PROJECT_HASH_RX,
  preparedSchema,
  RESTART_STATES,
  RESTART_WORDS,
  restartFactsSchema,
  type RestartFacts,
  type RestartWord,
  RUN_ID_RX,
  signedRequest,
  type Launches,
  type Prepared,
} from "@/api/agents";
import type { PrivacyLevel } from "@/widgets/privacy";

/*
 * C1b: the saved jobs' API (stage 5.1 C1a; core/agents/api.py c1a_job_options, c1a_job_view, b8c_request_items). The
 * shared schemas in src/api/agents.ts predate jobs and drop these fields (a zod object strips unknown keys), so the jobs
 * read them with their own schemas here: the options' `jobs`, a launch's `job` facts and a request's `job` and `params`.
 * Every value is a number, a boolean, an enum, a fixed label or a commit id; nothing here is free text.
 */

const JOB_ID_RX = /^[a-z0-9][a-z0-9-]{0,39}$/;
const PARAM_NAME_RX = /^[a-z][a-z_]{0,31}$/;
/** schema.JOB_LABEL_RX: a choice's label and a summary's fixed label */
const LABEL_RX = /^[a-z0-9][a-z0-9_.-]{0,39}$/;
/** schema.JOB_FIELD_RX: a summary field's name */
const FIELD_RX = /^[a-z][a-z0-9_]{0,39}$/;
const COMMIT_RX = /^[0-9a-f]{40}$/;
const HEX64_RX = /^[0-9a-f]{64}$/;
const BOUND = 1_000_000;

const intValue = z.number().int().min(0).max(BOUND);
const paramName = z.string().regex(PARAM_NAME_RX);

/** One param as the job form shows it. A filled-in kind (`app_port`) has no value here: prepare fills it. */
export const jobParamSchema = z.discriminatedUnion("type", [
  z
    .object({ name: paramName, type: z.literal("int"), min: intValue, max: intValue, default: intValue })
    .refine((p) => p.min <= p.default && p.default <= p.max),
  z
    .object({
      name: paramName,
      type: z.literal("choice"),
      choices: z.array(z.string().regex(LABEL_RX)).min(1).max(16),
      default: z.string().regex(LABEL_RX),
    })
    .refine((p) => p.choices.includes(p.default)),
  z.object({ name: paramName, type: z.literal("bool"), default: z.boolean() }),
  /** the commits the launcher offers (HEAD's last ones, then the branch tips), newest first */
  z.object({
    name: paramName,
    type: z.literal("commit"),
    choices: z.array(z.string().regex(COMMIT_RX)).max(60),
  }),
  z.object({ name: paramName, type: z.literal("app_port") }),
]);
export type JobParam = z.infer<typeof jobParamSchema>;

export const JOB_ENVS = ["sandbox", "real"] as const;
export type JobEnv = (typeof JOB_ENVS)[number];

/** A job whose own commands run (C1a): no `special` key at all (a job naming a special kind is never read as one). */
const plainJobSchema = z.object({
  id: z.string().regex(JOB_ID_RX),
  title: z.string().min(1).max(60),
  version: z.string().regex(HEX64_RX),
  env: z.enum(JOB_ENVS),
  /** where its code comes from: the committed code exported at the template ref, or a fresh worktree at a picked commit */
  where: z.enum(["export", "worktree"]),
  params: z.array(jobParamSchema).max(8),
  special: z.undefined().optional(),
});

/** C2's special kinds: the launcher's own job, with nothing of its own to run. */
export const SPECIAL_RESTART = "collector-restart";

/** C2u: the collector restart exactly as C2 serves it (core/agents/api.py c1a_job_options): a real-env job with no
 * params, `where: "special"` only together with `special: "collector-restart"`. Any other mix is dropped. */
const restartJobSchema = z.object({
  id: z.string().regex(JOB_ID_RX),
  title: z.string().min(1).max(60),
  version: z.string().regex(HEX64_RX),
  env: z.literal("real"),
  where: z.literal("special"),
  special: z.literal(SPECIAL_RESTART),
  params: z.array(jobParamSchema).max(0),
});

export const jobSchema = z.union([plainJobSchema, restartJobSchema]);
export type Job = z.infer<typeof jobSchema>;
export type RestartJob = z.infer<typeof restartJobSchema>;

/** Whether a job is the collector restart (no fields: Review goes straight to the Hello summary). */
export const isRestartJob = (job: Pick<Job, "special">): job is RestartJob => job.special === SPECIAL_RESTART;

/** What the launch options answer holds for the jobs (one malformed job is dropped, not the list). */
export const jobOptionsSchema = z.object({
  ok: z.literal(true),
  template_commit: z.string().regex(COMMIT_RX).nullable().catch(null),
  jobs: z
    .array(jobSchema.nullable().catch(null))
    .max(32)
    .default([])
    .catch([])
    .transform((items) => items.filter((j): j is Job => j !== null)),
});
export type JobOptions = z.infer<typeof jobOptionsSchema>;

export const JOB_OPTIONS_KEY = "agents-job-options";
const LAUNCH_TIMEOUT_MS = 35_000; // as the launch dialog's calls: prepare runs git in the collector

export function fetchJobOptions(repo: string, privacy: PrivacyLevel): Promise<JobOptions> {
  return signedRequest("POST", "/api/agents/launch/options", jobOptionsSchema, {
    body: { repo, privacy },
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

/** A chosen value: a whole number, a label or a commit, or true/false. */
export type JobValue = number | string | boolean;

export interface JobPrepare {
  job_id: string;
  repo: string;
  /** the chosen params only (a filled-in kind is never sent: prepare fills it) */
  params: Record<string, JobValue>;
  /** pins the job's version and the template commit the form was built from (the launcher refuses another) */
  template_version?: string;
  template_commit?: string;
  privacy: PrivacyLevel;
}

export function prepareJob(body: JobPrepare): Promise<Prepared> {
  return signedRequest("POST", "/api/agents/launch/prepare", preparedSchema, {
    body,
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

/* --- a launch's job facts and a request's job params (from /api/agents/launches) ----------------------------------- */

const jobParamsSchema = z.record(
  paramName,
  z.union([z.boolean(), intValue, z.string().regex(LABEL_RX), z.string().regex(COMMIT_RX)]),
);

export const JOB_SUMMARY_STATES = ["ok", "missing", "invalid", "oversized"] as const;
export type JobSummaryState = (typeof JOB_SUMMARY_STATES)[number];

export const jobFactsSchema = z.object({
  id: z.string().regex(JOB_ID_RX),
  env: z.enum(JOB_ENVS),
  where: z.enum(["export", "worktree"]),
  params: jobParamsSchema,
  /** the allowlisted numbers, booleans and fixed labels the job's summary file held (read, then deleted) */
  summary: z
    .record(z.string().regex(FIELD_RX), z.union([z.boolean(), z.number(), z.string().regex(LABEL_RX)]))
    .nullable()
    .catch(null),
  summary_state: z.enum(JOB_SUMMARY_STATES).nullable().catch(null),
});
export type JobFacts = z.infer<typeof jobFactsSchema>;

/* C2u: a restart's facts: the shared schema (src/api/agents.ts) reads them on a launch item and on the run detail too. */
export { RESTART_STATES, RESTART_WORDS, restartFactsSchema, type RestartFacts, type RestartWord };

/** A launch as the jobs read it: its state and commands (as the shared schema has them), its job facts, and a restart's
 * facts (C2u: a restart launch has no job facts, only these). */
const jobLaunchSchema = z.object({
  launch_id: z.string().regex(RUN_ID_RX),
  status: z.enum(LAUNCH_STATUSES),
  outcome: z.string().max(20).nullable(),
  end_reason: z.enum(END_REASONS).nullable(),
  elapsed_s: z.number().nonnegative(),
  commands: z
    .lazy(() => checkCommandsSchema)
    .default(null)
    .catch(null),
  job: jobFactsSchema.nullable().default(null).catch(null),
  restart: restartFactsSchema.nullable().default(null).catch(null),
});
export type JobLaunch = z.infer<typeof jobLaunchSchema>;

const jobRequestSchema = z.object({
  request_id: z.string().regex(RUN_ID_RX),
  template_id: z.string().regex(JOB_ID_RX),
  repo: z.string().regex(PROJECT_HASH_RX),
  job: z.boolean().default(false).catch(false),
  params: jobParamsSchema.nullable().default(null).catch(null),
});
export type JobRequest = z.infer<typeof jobRequestSchema>;

export const jobLaunchesSchema = z.object({
  launches: z
    .array(jobLaunchSchema.nullable().catch(null))
    .max(50)
    .catch([])
    .transform((items) =>
      items.filter((l): l is JobLaunch => l !== null && (l.job !== null || l.restart !== null)),
    ),
  requests: z
    .array(jobRequestSchema.nullable().catch(null))
    .max(3)
    .default([])
    .catch([])
    .transform((items) => items.filter((r): r is JobRequest => r !== null && r.job && r.params !== null)),
});
export type JobLaunches = z.infer<typeof jobLaunchesSchema>;

/** The request ids the answer marks as jobs, read loosely: a job request whose params can't be read is still a job
 * request (it never falls back to the plain launch review). */
const jobRequestIdsSchema = z
  .array(
    z
      .object({ request_id: z.string().regex(RUN_ID_RX), job: z.literal(true) })
      .nullable()
      .catch(null),
  )
  .max(3)
  .catch([])
  .transform((items) => items.flatMap((r) => (r === null ? [] : [r.request_id])));

/** The jobs' part of one launches answer. `ok` false: it couldn't be read (nothing shown, no job request reviewed). */
export interface JobFactsRead extends JobLaunches {
  ok: boolean;
  /** every request the answer marks as a job, readable or not */
  jobRequestIds: string[];
}

const UNREAD: JobFactsRead = { ok: false, launches: [], requests: [], jobRequestIds: [] };

/** One launches answer, parsed once by the shared schema and once for the job facts the shared schema strips: one
 * query, one poll (the Launched card's, the request poll's and the jobs' observers all share it). */
export const launchesWithJobsSchema = z.unknown().transform((raw, ctx) => {
  const base = launchesSchema.safeParse(raw);
  if (!base.success) {
    ctx.addIssue({ code: "custom", message: "not a launches answer" });
    return z.NEVER;
  }
  const jobs = jobLaunchesSchema.safeParse(raw);
  const ids = jobRequestIdsSchema.safeParse((raw as { requests?: unknown }).requests ?? []);
  const jobFacts: JobFactsRead = jobs.success
    ? { ok: true, ...jobs.data, jobRequestIds: ids.success ? ids.data : [] }
    : { ...UNREAD, jobRequestIds: ids.success ? ids.data : [] };
  return { ...base.data, jobFacts };
});
export type LaunchesWithJobs = Launches & { jobFacts: JobFactsRead };

/** The shared launches query ([LAUNCHES_KEY, privacy]): every observer of that key must use this function, so the
 * cached answer always carries the job facts. */
export const launchesQuery = (privacy: PrivacyLevel) => ({
  queryKey: [LAUNCHES_KEY, privacy] as const,
  queryFn: ({ signal }: { signal: AbortSignal }): Promise<LaunchesWithJobs> =>
    signedRequest("GET", launchesPath(privacy), launchesWithJobsSchema, { signal }),
});

/** The job facts of a cached launches answer (an answer cached without them reads as not yet read). */
export const jobFactsOf = (data: Launches | LaunchesWithJobs): JobFactsRead =>
  "jobFacts" in data ? data.jobFacts : UNREAD;
