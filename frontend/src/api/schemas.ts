import { z } from "zod";

/**
 * One zod schema per backend body (backend plan §5 and §9.3). Objects are `z.looseObject`: a field the backend adds
 * later passes through untouched, while a missing or wrongly typed field fails the parse. Nullable fields follow §5
 * exactly. Enumerations whose values drive UI branches (deadline state, status) are strict, so a new value is noticed
 * instead of silently falling into a default branch.
 */

const cacheFields = {
  fetched_at: z.string(),
  stale: z.boolean(),
  error: z.string().nullable(),
};

export const errorBodySchema = z.looseObject({
  detail: z.looseObject({ message: z.string(), error: z.string().nullable() }),
});

/** One place's reading: the stage 1 payload (also the top level of the weather body). */
export const weatherReadingSchema = z.looseObject({
  temperature: z.number(),
  windspeed: z.number(),
  condition_text: z.string(),
  weathercode: z.number().nullable(),
  source: z.string(),
  /** The place the reading is for (the weather widget's location setting). Absent in a payload cached before it existed. */
  location_name: z.string().optional(),
  ...cacheFields,
});

/**
 * The weather body. The top level is the stage 1 reading (the default place's), so an old reader still works; stage 2 G5
 * adds the per-place map. Every addition is optional: a payload from before it (a captured fixture, an older backend) is
 * still valid and a card then shows the top-level reading.
 */
export const weatherSchema = z.looseObject({
  ...weatherReadingSchema.shape,
  /** Each fetched place's reading, by `locationKey` (the coordinates in hundredths: "4237_-7111"). */
  locations: z.record(z.string(), weatherReadingSchema).optional(),
  /** The key of the place the top level describes. */
  default: z.string().nullable().optional(),
  /** Places that are fetched but have no reading yet, with the reason. */
  errors: z.record(z.string(), z.string()).optional(),
  /** Keys of places the backend does not fetch (over its cap of 4). */
  capped: z.array(z.string()).optional(),
});

export const tickerSchema = z.looseObject({
  symbol: z.string(),
  name: z.string(),
  price: z.number(),
  prev_close: z.number(),
  change: z.number(),
  change_pct: z.number(),
  history: z.array(z.number()),
  /** Epoch seconds of each close (same length). Absent in a payload cached before it existed. */
  history_times: z.array(z.number()).optional(),
  history_period: z.enum(["1d", "2d"]),
  session_high: z.number().nullable(),
  session_low: z.number().nullable(),
  ...cacheFields,
});

export const financeSchema = z.looseObject({
  tickers: z.record(z.string(), tickerSchema),
  unavailable: z.record(z.string(), z.string()),
  /** Symbols the backend does not fetch (over its cap of 16 across all cards). Absent in a payload from before it existed. */
  capped: z.array(z.string()).optional(),
  ...cacheFields,
});

export const hnStorySchema = z.looseObject({
  id: z.number(),
  rank: z.number(),
  title: z.string(),
  score: z.number(),
  domain: z.string(),
  comments: z.number(),
  posted_at: z.string().nullable(),
  by: z.string(),
  description: z.string(),
  url: z.string(),
  hn_url: z.string(),
});

export const hnSchema = z.looseObject({ stories: z.array(hnStorySchema), ...cacheFields });

export const newsSchema = z.looseObject({
  headlines: z.array(
    z.looseObject({ title: z.string(), link: z.string().nullable(), published_at: z.string().nullable() }),
  ),
  source: z.string(),
  ...cacheFields,
});

export const systemSchema = z.looseObject({
  cpu_pct: z.number(),
  ram_pct: z.number(),
  disk_pct: z.number(),
  disk_path: z.string(),
  net: z.looseObject({ recv_bps: z.number(), sent_bps: z.number() }),
  disk_io: z.looseObject({ read_bps: z.number(), write_bps: z.number() }),
  ...cacheFields,
});

export const pipelineLogSchema = z.looseObject({
  entries: z.array(
    z.looseObject({
      raw: z.string(),
      time: z.string().nullable(),
      tags: z.array(z.string()),
      message: z.string(),
    }),
  ),
  total: z.number(),
  max_buffer: z.number(),
  file_found: z.boolean(),
  truncated: z.boolean(),
  read_at: z.string(),
  error: z.string().nullable(),
});

export const deadlineTaskSchema = z.looseObject({
  id: z.string(),
  name: z.string(),
  alias: z.string(),
  start: z.string(),
  deadline: z.string(),
  completed: z.boolean(),
  state: z.enum(["pending", "active", "grace", "completed", "invalid_range"]),
  remaining_seconds: z.number(),
  grace_remaining_seconds: z.number(),
  progress: z.number(),
  status: z.enum(["green", "yellow", "red", "completed"]),
});

export const deadlinesSchema = z.looseObject({
  tasks: z.array(deadlineTaskSchema),
  skipped_lines: z.number(),
  file_found: z.boolean(),
  generated_at: z.string(),
  /** Only in the answer to an add or an edit (wi-b): the task's id, new after an edit. */
  id: z.string().optional(),
});

const archiveEntrySchema = z.union([
  z.looseObject({
    archived_at: z.string(),
    label: z.string(),
    name: z.string(),
    alias: z.string(),
    start: z.string(),
    deadline: z.string(),
    raw: z.string(),
  }),
  z.looseObject({ raw: z.string() }),
]);

export const deadlinesArchiveSchema = z.looseObject({
  entries: z.array(archiveEntrySchema),
  file_found: z.boolean(),
});

// --- wi-c: the git and projects widget (backend plan §5 "Git and projects") -------------------------------------------
/** A project's git error: a fixed set (`core/git_status.py` ERRORS). Never git's text or a path. */
export const GIT_ERRORS = [
  "not a repo",
  "git missing",
  "timeout",
  "failed",
  "unsafe config",
  "unsafe repo",
] as const;
/** Why a project has no PR list (`PRS_REASONS`): never an error for the card. */
export const GIT_PRS_REASONS = ["gh missing", "no github remote", "gh failed", "not checked"] as const;
/** Why a project has no agents counts (`AGENTS_REASONS`). */
export const GIT_AGENTS_REASONS = ["agents off", "none seen yet", "unavailable"] as const;

const count = z.number().int().nonnegative();

export const gitStateSchema = z.strictObject({
  branch: z.string().nullable(),
  detached: z.boolean(),
  ahead: count.nullable(),
  behind: count.nullable(),
  staged: count,
  changed: count,
  untracked: count,
  conflicted: count,
  worktrees: count,
});

export const gitPullRequestSchema = z.strictObject({
  number: z.number().int().positive(),
  title: z.string(),
  draft: z.boolean(),
});

/**
 * One project. **Privacy:** `name`, `git.branch` and a PR's `title` are `names` data (masked from semi up); counts and
 * PR numbers are not. The entry is strict (like `/api/projects`), so a body that ever carried a path fails here instead
 * of reaching the UI.
 */
export const gitProjectSchema = z.strictObject({
  id: z.string().min(1),
  name: z.string().min(1),
  git: gitStateSchema.nullable(),
  error: z.enum(GIT_ERRORS).nullable(),
  prs: z.array(gitPullRequestSchema).nullable(),
  prs_reason: z.enum(GIT_PRS_REASONS).nullable(),
  agents: z.strictObject({ running: count, waiting: count, idle: count }).nullable(),
  agents_reason: z.enum(GIT_AGENTS_REASONS).nullable(),
});

export const gitSchema = z.looseObject({
  projects: z.array(gitProjectSchema),
  available: z.boolean(),
  /** Why there is no project: the projects list's fixed reason (`/api/projects`), else null. */
  reason: z.string().nullable(),
  ...cacheFields,
});

export type GitBody = z.infer<typeof gitSchema>;
export type GitProject = z.infer<typeof gitProjectSchema>;
export type GitState = z.infer<typeof gitStateSchema>;
// --- end wi-c ---

export const healthCacheSchema = z.looseObject({
  has_data: z.boolean(),
  fetched_at: z.string().nullable(),
  stale: z.boolean(),
  error: z.string().nullable(),
});

export const healthSchema = z.looseObject({
  status: z.literal("ok"),
  uptime_s: z.number(),
  caches: z.looseObject({
    weather: healthCacheSchema,
    finance: healthCacheSchema,
    hn: healthCacheSchema,
    news: healthCacheSchema,
    system: healthCacheSchema,
    git: healthCacheSchema.optional(), // wi-c
  }),
  deadlines: z.looseObject({
    file_found: z.boolean(),
    prune_enabled: z.boolean(),
    error: z.string().nullable(),
  }),
  stream: z.looseObject({ subscribers: z.number() }),
});

/** The five cache-backed keys the stream carries, with the schema of each GET body (GCP usage was removed in W0). */
export const streamSchemas = {
  weather: weatherSchema,
  finance: financeSchema,
  hn: hnSchema,
  news: newsSchema,
  system: systemSchema,
  git: gitSchema, // wi-c
} as const;

export const STREAM_KEYS = ["weather", "finance", "hn", "news", "system", "git"] as const;
export type StreamKey = (typeof STREAM_KEYS)[number];

/** The envelope of one stream event; `body` is validated separately, per key. */
export const streamEnvelopeSchema = z.looseObject({
  version: z.number(),
  available: z.boolean(),
  body: z.unknown(),
  error: z.string().nullable(),
});

export type ErrorBody = z.infer<typeof errorBodySchema>;
export type Weather = z.infer<typeof weatherSchema>;
export type WeatherReading = z.infer<typeof weatherReadingSchema>;
export type Ticker = z.infer<typeof tickerSchema>;
export type Finance = z.infer<typeof financeSchema>;
export type HnStory = z.infer<typeof hnStorySchema>;
export type Hn = z.infer<typeof hnSchema>;
export type News = z.infer<typeof newsSchema>;
export type System = z.infer<typeof systemSchema>;
export type PipelineLog = z.infer<typeof pipelineLogSchema>;
export type DeadlineTask = z.infer<typeof deadlineTaskSchema>;
export type Deadlines = z.infer<typeof deadlinesSchema>;
export type DeadlinesArchive = z.infer<typeof deadlinesArchiveSchema>;
export type Health = z.infer<typeof healthSchema>;

/** Body type per stream key. */
export interface StreamBodies {
  weather: Weather;
  finance: Finance;
  hn: Hn;
  news: News;
  system: System;
  git: GitBody; // wi-c
}

/**
 * Widget settings (backend `core/widget_settings.py`): the bodies of `GET /api/widget-settings` and the per-widget
 * values. The value schemas mirror the Python ones and are what a settings form validates its draft with. The server
 * stays the authority (it upper-cases symbols, picks the weather station, and refuses what is not valid).
 */
export const widgetSettingsBodySchema = z.looseObject({
  settings: z.record(z.string(), z.unknown()),
  defaults: z.record(z.string(), z.unknown()),
});

export const SYMBOL_PATTERN = /^[A-Z0-9.^=-]{1,12}$/;
export const MAX_SYMBOLS = 8;

export const marketsSettingsSchema = z.object({
  symbols: z
    .array(z.string().regex(SYMBOL_PATTERN))
    .min(1)
    .max(MAX_SYMBOLS)
    .refine((symbols) => new Set(symbols).size === symbols.length, "duplicate symbol"),
});

export const locationSchema = z.object({
  name: z.string().trim().min(1).max(80),
  latitude: z.number().min(-90).max(90),
  longitude: z.number().min(-180).max(180),
  /** The nearest METAR station the server found (ICAO code); null: Open-Meteo only. The server sets it. */
  station: z
    .string()
    .regex(/^[A-Z0-9]{4}$/)
    .nullable()
    .optional(),
});

export const weatherSettingsSchema = z.object({ location: locationSchema });

/** One result of `GET /api/geocode`. */
export const geocodePlaceSchema = z.looseObject({
  name: z.string(),
  admin1: z.string().nullable(),
  country: z.string().nullable(),
  latitude: z.number(),
  longitude: z.number(),
});
export const geocodeSchema = z.array(geocodePlaceSchema);

export type MarketsSettings = z.infer<typeof marketsSettingsSchema>;
export type Location = z.infer<typeof locationSchema>;
export type WeatherSettings = z.infer<typeof weatherSettingsSchema>;
export type GeocodePlace = z.infer<typeof geocodePlaceSchema>;

/*
 * Widget improvements W4 (brief wi-e): `GET /api/stage-progress` (backend `core/stage_progress.py`), polled every 60 s.
 * Each project's stage, sub-stage and step from its own `docs/progress.md`, else its newest brief. An entry is strict,
 * so a body that ever carried a path fails here instead of reaching the UI. `name` and `step` are `names` data.
 */
export const STAGE_STATES = ["planned", "building", "reviewing", "done", "blocked"] as const;
export const BRIEF_STATES = ["planned", "built", "reviewed"] as const;
/** The fixed `error` values (backend `stage_progress.ERRORS`; wi-j1 split "not set up" from the broken cases). */
export const STAGE_ERRORS = [
  "unreadable",
  "no docs",
  "no project",
  "docs refused",
  "no block",
  "progress refused",
] as const;
/** `docs/progress.md`'s state (backend `stage_progress.PROGRESS_FILES`, wi-j1); null when docs was not looked into. */
export const PROGRESS_FILES = ["ok", "missing", "no block", "refused"] as const;

export const stageStripSchema = z.strictObject({
  brief: z.boolean(),
  report: z.boolean(),
  review: z.boolean(),
});

export const stageProjectSchema = z.strictObject({
  id: z.string().min(1),
  name: z.string().min(1),
  source: z.enum(["progress", "briefs", "none"]),
  stage: z.string().nullable(),
  sub_stage: z.string().nullable(),
  step: z.string().nullable(),
  /** One of STAGE_STATES or BRIEF_STATES, or another value as the file gives it (at most 40 characters). */
  state: z.string().nullable(),
  updated: z.string().nullable(),
  strip: stageStripSchema.nullable(),
  /** The briefs folder held more than 2000 entries, so only the first ones were read: the result may be partial. */
  truncated: z.boolean(),
  error: z.enum(STAGE_ERRORS).nullable(),
  progress_file: z.enum(PROGRESS_FILES).nullable(),
});

export const stageProgressSchema = z.looseObject({
  projects: z.array(stageProjectSchema),
  /** Why there are no projects (the projects list's fixed reasons), else null. */
  reason: z.string().nullable(),
  generated_at: z.string(),
});

/* --- wi-d: `GET /api/test-health` (widget improvements W3, backend plan section 5 "Build and test health") ------------ */

/** The last run of a suite that is over. A start killed outright has no finish, duration, counts or exit. */
export const testRunSchema = z.looseObject({
  started_at: z.string(),
  finished_at: z.string().nullable(),
  duration_s: z.number().nullable(),
  passed: z.number().nullable(),
  failed: z.number().nullable(),
  errors: z.number().nullable(),
  skipped: z.number().nullable(),
  exit: z.number().nullable(),
  cut_short: z.boolean(),
});

export const testSuiteSchema = z.looseObject({
  last: testRunSchema.nullable(),
  runs_7d: z.number(),
  cut_short_7d: z.number(),
  flaky: z.array(z.string()),
  running: z.looseObject({ started_at: z.string() }).nullable(),
});

export const TEST_SUITES = ["pytest", "vitest", "playwright"] as const;
/** A project's fixed `error` values (backend `test_health.ERRORS`; "no project" from wi-j1). */
export const TEST_ERRORS = ["unreadable", "no project"] as const;
export type TestSuiteName = (typeof TEST_SUITES)[number];

/**
 * Each project's test-run record. A project entry is strict (no path can ride along); its `name` is `names` data. Test
 * ids (`flaky`) are code names, shown at every privacy level. `reason` is the projects list's (`/api/projects`), or
 * "unreadable" when the read itself failed.
 */
export const testHealthSchema = z.looseObject({
  projects: z.array(
    z.strictObject({
      id: z.string().min(1),
      name: z.string().min(1),
      suites: z.strictObject({
        pytest: testSuiteSchema.nullable(),
        vitest: testSuiteSchema.nullable(),
        playwright: testSuiteSchema.nullable(),
      }),
      recorded: z.boolean(),
      /** wi-j1: `.mc/test-runs.jsonl` exists, even empty (the recorder is set up). */
      present: z.boolean(),
      bad_lines: z.number(),
      error: z.enum(TEST_ERRORS).nullable(),
    }),
  ),
  available: z.boolean(),
  reason: z.string().nullable(),
  generated_at: z.string(),
});

export type StageStrip = z.infer<typeof stageStripSchema>;
export type StageProject = z.infer<typeof stageProjectSchema>;
export type StageProgress = z.infer<typeof stageProgressSchema>;
export type TestRun = z.infer<typeof testRunSchema>;
export type TestSuite = z.infer<typeof testSuiteSchema>;
export type TestHealth = z.infer<typeof testHealthSchema>;
export type TestHealthProject = TestHealth["projects"][number];
