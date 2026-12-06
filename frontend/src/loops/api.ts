import { useQuery } from "@tanstack/react-query";
import { z } from "zod";
import { PROJECT_HASH_RX, preparedSchema, signedRequest, type Prepared } from "@/api/agents";
import type { PrivacyLevel } from "@/widgets/privacy";

/*
 * Stage 5.1 C6: the loop routes (docs/briefs/s5-c5b-runner-wiring.md item 10), built against fixtures shaped exactly like
 * C5a's view model (docs/briefs/s5-c5a-report.md "The view model"), which tools/gen_loop_fixtures.py makes with the real
 * runner. Numbers and fixed labels only: the feed's sentences and the loop's goal are the only free text. Split keys are
 * always practice / check / unseen; the words come from `labels`. Every route is signed like the other agents routes.
 */

const num = z.number();
const money = z.number().nonnegative();
const score = num.nullable();
const version = z.number().int().min(0).max(999_999);
const commit = z.string().regex(/^([0-9a-f]{40}|[0-9a-f]{64})$/);
const uuid = z.string().regex(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
/** C5a's RUN_ID_RX (the run id is part of a signed path, so it is checked before it is used). */
export const LOOP_RUN_ID_RX = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$/;
const runId = z.string().regex(LOOP_RUN_ID_RX);
/** C9 E-5: when the run started, epoch seconds (like the feed's `at`); absent or null from an older collector. */
const startedAt = z.number().nonnegative().nullable().optional();
const cardId = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}:card[0-9]{1,7}$/);

export const NOISE_LABELS = ["better", "worse", "within_noise"] as const;
export type NoiseLabel = (typeof NOISE_LABELS)[number];
export const STOP_REASONS = [
  "iterations",
  "plateau",
  "cost_cap",
  "wall",
  "user",
  "crashes",
  "unseen_used_up",
] as const;
export type StopReason = (typeof STOP_REASONS)[number];
export const STEPS = [
  "setting_up",
  "proposing",
  "checking_rules",
  "scoring_practice",
  "scoring_check",
  "scoring_unseen",
  "waiting_for_slot",
  "between_tries",
  "stopped",
] as const;
export type Step = (typeof STEPS)[number];
export const VERSION_STATUSES = [
  "start",
  "candidate",
  "turned_down",
  "crashed",
  "not_picked",
  "carded",
  "superseded",
  "approved",
  "rejected",
  "dropped",
] as const;
export const TRY_OUTCOMES = ["card", "turned_down", "crash", "skipped", "dropped"] as const;
export type TryOutcome = (typeof TRY_OUTCOMES)[number];
export const LOOP_STATUSES = ["setting_up", "running", "stopped"] as const;
export type LoopStatus = (typeof LOOP_STATUSES)[number];
/** The ref mirror (plan §6.6): the dashboard's state is the truth; "differs" means the loop repo's ref disagrees. */
export const MIRROR_STATES = ["ok", "differs", "unknown"] as const;

/** RG: where the starting version's check-item score sits against the loop's headroom band. */
export const HEADROOM_STATES = ["inside", "little_room", "too_hard"] as const;
export type HeadroomState = (typeof HEADROOM_STATES)[number];
const share = num.min(0).max(1);
const direction = z.enum(["max", "min"]);
const runs = z.number().int().min(1).max(3);
const count = z.number().int().nonnegative();

/** RG: R, the runs per candidate on the unseen items, and what those scorings cost so far. */
export const repeatsSchema = z.object({ runs, unseen_cost_usd: money, extra_usd: money });
export type RepeatsView = z.infer<typeof repeatsSchema>;
/** RG: the headroom check, from the starting version's check re-runs (null until they are scored). */
export const headroomSchema = z.object({
  share,
  low: share,
  high: share,
  state: z.enum(HEADROOM_STATES),
  version,
  baseline: z.boolean(),
  direction,
});
export type HeadroomView = z.infer<typeof headroomSchema>;
/** RG: the smallest visible gain: the gate's own bar (judged), its run-to-run part (first_estimate), or unknown. */
export const gainSchema = z.object({
  bar: num.nonnegative().nullable(),
  source: z.enum(["judged", "first_estimate"]).nullable(),
  margin: num.positive(),
  check_items: count,
  unseen_items: count,
  repeats: runs,
  reruns: z.number().int().positive(),
  points: z.boolean(),
  baseline: z.boolean(),
  /* 5.2 D4: "rough, from K re-runs" until the first unseen look gives the full bar (absent before D4) */
  rough: z.boolean().default(false),
  caveat: z.string().max(60).nullable().default(null),
});
export type GainView = z.infer<typeof gainSchema>;

/* --- 5.2 D4: the outer loop (plan §7): free checks, fixed advice, what the user did next, the early band ------------- */
export const ADVICE_SENTENCES = [
  "little_room",
  "plateaued",
  "above_band",
  "below_band",
  "unseen_worn", // 5.2 D6: the unseen items' looks reached the fresh-set number
] as const;
export const MOVES = ["new_input", "more_data", "relabel_data", "harder_task", "stop"] as const;
export type Move = (typeof MOVES)[number];
/** What the user did next: a fixed list only (loop_gates.NEXT_ACTIONS), never free text. */
export const NEXT_ACTIONS = [
  "changed_input",
  "changed_data",
  "changed_task",
  "ran_again",
  "stopped",
  "nothing",
] as const;
export type NextAction = (typeof NEXT_ACTIONS)[number];
const adviceId = z.string().regex(/^[0-9a-f]{16}$/);
const adviceNumbers = z.record(z.string().regex(/^[a-z][a-z_]{0,23}$/), num);
export const adviceSchema = z.object({
  id: adviceId,
  sentence: z.enum(ADVICE_SENTENCES),
  text: z.string().max(300),
  numbers: adviceNumbers,
  moves: z.array(z.enum(MOVES)).min(1).max(5),
});
export type Advice = z.infer<typeof adviceSchema>;
/** One free check (no AI, no cost) on the check items; its name is null at privacy semi and full. */
export const ceilingRowSchema = z.object({
  check: z.number().int().min(1).max(4),
  name: z.string().max(40).nullable(),
  status: z.enum(["ok", "not_free", "failed", "waiting"]),
  score,
  item_mean: score,
});
export type CeilingRow = z.infer<typeof ceilingRowSchema>;
/** The early noise band from version 0: the run-to-run part only, so labelled "rough" (the full bar is usually wider). */
export const roughBandSchema = z.object({
  center: score,
  half_width: num.nonnegative(),
  reruns: z.number().int().positive(),
  label: z.string().max(60),
  version,
});
export type RoughBand = z.infer<typeof roughBandSchema>;
export const outerSchema = z.object({
  recorded: z.boolean(),
  advice: z
    .array(
      z.object({
        advice_id: adviceId,
        run_id: runId,
        sentence: z.enum(ADVICE_SENTENCES),
        action: z.enum(NEXT_ACTIONS).nullable(),
      }),
    )
    .max(200),
});
export type OuterRecord = z.infer<typeof outerSchema>;

/* 5.2 D6 (plan §9): unseen-set hygiene: the look warning and the dataset's segments (counts and fixed labels only) */
export const LOOK_STATES = ["ok", "warn", "fresh_set_needed"] as const;
export type LookState = (typeof LOOK_STATES)[number];
export const DATASET_REASONS = ["re_export", "split_moved", "items_added", "unknown"] as const;
export type DatasetReason = (typeof DATASET_REASONS)[number];
/** A count the grader sent, or "not_reported" (never a guess). */
const reportedCount = z.union([z.number().int().nonnegative(), z.literal("not_reported")]);
export type ReportedCount = z.infer<typeof reportedCount>;
export const segmentSchema = z.object({
  segment: z.number().int().positive(),
  action: z.enum(["seen", "changed"]),
  reason: z.enum(DATASET_REASONS).nullable(),
  version: version.nullable(),
  at: num,
  looks: z.number().int().nonnegative(),
  moved_from_unseen: reportedCount,
  looks_carried: reportedCount,
  new_items: reportedCount,
  to_shadow: reportedCount,
  shadow_waiting: z.boolean(),
});
export type Segment = z.infer<typeof segmentSchema>;
export const hygieneSchema = z.object({
  state: z.enum(LOOK_STATES),
  looks: z.number().int().nonnegative(),
  unseen: z.number().int().positive(),
  warn_at: z.number().int().positive(),
  fresh_at: z.number().int().positive(),
  overridden: z.boolean(),
  /** the one summary line (none at "ok") */
  line: z.string().max(200).nullable(),
  readable: z.boolean(),
  segment: z.number().int().positive().nullable(),
  segments: z.array(segmentSchema).max(200),
});
export type Hygiene = z.infer<typeof hygieneSchema>;

/* 5.2 D5 (plan §8): declared slices (their names at privacy off only), weakness groups, the cost/score trade-off */
export const slicesSchema = z.object({
  names: z.array(z.string().max(40)).max(24).nullable(),
  count: z.number().int().min(1).max(24),
  margin: num,
  min_items: z.number().int().nonnegative(),
});
export type SlicesView = z.infer<typeof slicesSchema>;
export const weaknessSchema = z.object({
  version,
  weak: z.number().int().nonnegative(),
  of: z.number().int().nonnegative(),
  scored: z.number().int().nonnegative(),
  mean: num,
  rows: z.array(z.object({ slice: z.number().int().min(1), score: num, gap: num })).max(24),
});
export type Weakness = z.infer<typeof weaknessSchema>;
export const tradeoffSchema = z.object({
  points: z
    .array(z.object({ version, status: z.string().max(20), cost_per_run: money, check: num.nullable() }))
    .max(200),
  share: num,
  sigmas: num,
});
export type Tradeoff = z.infer<typeof tradeoffSchema>;

const label = z.enum(NOISE_LABELS);
const splitScores = { practice: score, check: score, unseen: score };
const baselineSchema = z.object({ version, ...splitScores, unseen_mean: score });

export const gateLineSchema = z.object({
  gate: z.string().max(40),
  passed: z.boolean(),
  reason: z.string().max(300),
  code: z.string().max(40),
});
export type GateLine = z.infer<typeof gateLineSchema>;

export const loopCardSchema = z.object({
  id: cardId,
  version,
  parent: version.nullable(),
  against: version,
  improvement: num,
  bar: num.nonnegative(),
  unseen_items: z.number().int().nonnegative(),
  unseen_looks: z.number().int().nonnegative(),
  cost_usd: money,
  status: z.enum(["pending", "superseded", "approved", "rejected"]),
  replaces: cardId.nullable(),
  gates: z.array(gateLineSchema).max(40),
  commit,
  /** C6's request to C5b: the candidate's diff stats (files and lines). Absent until it is served. */
  diff: z
    .object({
      files: z.number().int().nonnegative(),
      added: z.number().int().nonnegative(),
      removed: z.number().int().nonnegative(),
    })
    .nullable()
    .default(null),
  /**
   * S5 item 2: the harness/ diff of the candidate against the active version at the time of the request (which is not
   * the parent when the active version moved while the card waited). Served with privacy "off" only; null under
   * privacy, when git could not give it, and on a superseded card. `cut`: longer than 400 lines or 32 KB.
   */
  patch: z
    .object({
      text: z.string().max(32 * 1024),
      cut: z.boolean(),
      against_version: version,
    })
    .nullable()
    .default(null),
});
export type LoopCard = z.infer<typeof loopCardSchema>;
export type LoopPatch = NonNullable<LoopCard["patch"]>;

const detailValue = z.union([z.string().max(200), num, z.boolean(), z.null()]);

export const feedLineSchema = z.object({
  at: num,
  text: z.string().max(400),
  details: z.record(z.string().regex(/^[a-z][a-z_]{0,23}$/), detailValue),
});
export type FeedLine = z.infer<typeof feedLineSchema>;

export const chartPointSchema = z.object({
  version,
  parent: version.nullable(),
  status: z.enum(VERSION_STATUSES),
  ...splitScores,
  unseen_mean: score,
  label: label.nullable(),
  improvement: num.nullable(),
  bar: num.nullable(),
});
export type ChartPoint = z.infer<typeof chartPointSchema>;

export const loopViewSchema = z.object({
  format: z.literal(1),
  run_id: runId,
  started_at: startedAt,
  loop: z.object({
    name: z.string().max(40),
    /** C9: null when the collector leaves the free text out (planned at privacy semi and full by a parallel collector round; always served before it); shown through `loopTitle` */
    goal: z.string().max(200).nullable(),
    noun: z.string().max(16),
    noun_plural: z.string().max(18),
    primary: z.string().max(40),
    direction: z.enum(["max", "min"]),
    rung: z.enum(["5A", "5B"]),
  }),
  labels: z.object({ practice: z.string().max(40), check: z.string().max(40), unseen: z.string().max(40) }),
  status: z.enum(LOOP_STATUSES),
  stop_reason: z.enum(STOP_REASONS).nullable(),
  story: z.object({
    active: z.object({ version, ...splitScores }),
    pending: z.object({ version, unseen: num, improvement: num, bar: num.nonnegative() }).nullable(),
    baseline: baselineSchema,
    best_vs_baseline: label.nullable(),
    now: z.object({
      step: z.enum(STEPS),
      iteration: z.number().int().nonnegative(),
      iterations: z.number().int().positive(),
      trying_version: version.nullable(),
      building_on: version,
      waiting_for_ok: z.boolean(),
      spent_usd: money,
      cost_cap_usd: money,
      best_of: z.number().int().min(1).max(3),
    }),
    needs: z.object({
      kind: z.enum(["nothing", "approve"]),
      version: version.nullable(),
      card_id: cardId.nullable(),
    }),
    /** 5.2 D4: the fixed advice that holds now (absent before D4) */
    advice: z.array(adviceSchema).max(8).default([]),
  }),
  chart: z.object({
    points: z.array(chartPointSchema).max(2000),
    baseline: baselineSchema,
    noise_band: z.object({ center: num, half_width: num.nonnegative() }).nullable(),
    /* 5.2 D4 (absent before D4) */
    ceilings: z.array(ceilingRowSchema).max(4).default([]),
    rough_band: roughBandSchema.nullable().default(null),
    band: z.enum(["rough", "full"]).nullable().default(null),
    cost_per_iteration: z.array(z.object({ iteration: z.number().int().nonnegative(), usd: money })).max(200),
  }),
  tries: z
    .array(
      z.object({
        iteration: z.number().int().positive(),
        outcome: z.enum(TRY_OUTCOMES),
        tried: z.number().int().nonnegative(),
        picked: version.nullable(),
        parent: version,
        cost_usd: money,
      }),
    )
    .max(200),
  feed: z.array(feedLineSchema).max(200),
  card: loopCardSchema.nullable(),
  superseded: z.array(loopCardSchema).max(200),
  looks: z.object({
    practice: z.number().int().nonnegative(),
    check: z.number().int().nonnegative(),
    unseen: z.number().int().nonnegative(),
  }),
  spent_usd: money,
  cost_cap_usd: money,
  streaks: z.object({
    turndowns: z.number().int().nonnegative(),
    crashes: z.number().int().nonnegative(),
    plateau: z.number().int().positive(),
    crash_limit: z.number().int().positive(),
  }),
  /* RG (readable gains): absent from a collector before RG, so they default */
  repeats: repeatsSchema.default({ runs: 1, unseen_cost_usd: 0, extra_usd: 0 }),
  headroom: headroomSchema.nullable().default(null),
  gain: gainSchema.nullable().default(null),
  /* 5.2 D5 (detail level): declared slices, weakness groups and the cost/score trade-off (absent before D5: defaults) */
  slices: slicesSchema.nullable().catch(null).default(null),
  slices_ignored: z.number().int().nonnegative().catch(0).default(0),
  weakness: z.array(weaknessSchema).max(200).catch([]).default([]),
  tradeoff: tradeoffSchema.nullable().catch(null).default(null),
});
export type LoopView = z.infer<typeof loopViewSchema>;

/** `GET /api/agents/loops/{run_id}`: the view model verbatim, plus the loop meta and the ref-mirror status (C5b item 10). */
export const loopDetailSchema = loopViewSchema.extend({
  meta: z
    .object({ repo: z.string().max(60).nullable(), pin_commit: commit.nullable() })
    .default({ repo: null, pin_commit: null }),
  ref_mirror: z.enum(MIRROR_STATES).catch("unknown"),
  /** 5.2 D3: what can go live, be shadowed or be put back (absent from a 5.1 collector, or unreadable: null) */
  promotion: z
    .lazy(() => promotionSchema)
    .nullable()
    .catch(null)
    .default(null),
  /** 5.2 D4: the run's recorded advice and what the user did next (absent before D4, or unreadable: null) */
  outer: outerSchema.nullable().catch(null).default(null),
  /** 5.2 D5: the repo's A/B comparisons (absent before D5, or the history unreadable: null) */
  ab: z
    .lazy(() => abViewSchema)
    .nullable()
    .catch(null)
    .default(null),
  /** 5.2 D6: the look warning (its line: summary level) and the dataset's segments (detail level); absent: null */
  hygiene: hygieneSchema.nullable().catch(null).default(null),
});
export type LoopDetail = z.infer<typeof loopDetailSchema>;

/** One row of `GET /api/agents/loops` (made from the run's view model: tools/gen_loop_fixtures.py `list_item`). */
export const loopRowSchema = z.object({
  run_id: runId,
  name: z.string().max(40),
  goal: z.string().max(200).nullable(), // C9: null when left out (planned at privacy semi and full)
  noun_plural: z.string().max(18),
  status: z.enum(LOOP_STATUSES),
  stop_reason: z.enum(STOP_REASONS).nullable(),
  step: z.enum(STEPS),
  iteration: z.number().int().nonnegative(),
  iterations: z.number().int().positive(),
  trying_version: version.nullable(),
  active_version: version,
  pending_version: version.nullable(),
  spent_usd: money,
  cost_cap_usd: money,
  turndowns: z.number().int().nonnegative(),
  crashes: z.number().int().nonnegative(),
  started_at: startedAt,
});
export type LoopRow = z.infer<typeof loopRowSchema>;

export const loopListSchema = z.object({
  loops: z.array(loopRowSchema).max(200),
  /** 5.3 FX1: the backend's one sentence while the loop state file can't be read (no loop can start); null otherwise */
  state_note: z.string().min(1).max(600).nullable().default(null),
});
export type LoopList = z.infer<typeof loopListSchema>;

/* --- guided setup (C6's request to C5b: the options and pin routes) -------------------------------------------------- */

const range = z.tuple([num, num]);

/** S5 start-from: the approved version (the mc-loop/active tip): its known number and recorded unseen mean, if any */
export const approvedSchema = z
  .object({ commit, version: version.nullable(), unseen: score })
  .nullable()
  .default(null);
export type Approved = z.infer<typeof approvedSchema>;
export const START_CHOICES = ["approved", "pin"] as const;
export type StartChoice = (typeof START_CHOICES)[number];

export const loopOptionsSchema = z.object({
  ok: z.literal(true),
  /** the launch repos, each with what its loop.json says, or the sentence saying what is missing */
  repos: z
    .array(
      z.object({
        id: z.string().regex(PROJECT_HASH_RX),
        name: z.string().max(40).nullable(),
        goal: z.string().max(200).nullable(),
        noun_plural: z.string().max(18).nullable(),
        // 5.3 FX1: up to 600 like the list's state_note: the collector's refusal while the loop state file can't
        // be read (loop_wiring.STATE_UNREADABLE, about 310 characters) failed the whole answer at 200
        problem: z.string().max(600).nullable(),
        approved: approvedSchema,
      }),
    )
    .max(20),
  bounds: z.object({
    iterations: range,
    best_of: range,
    cost_cap_usd: range,
    plateau: range,
    repeats: range.default([1, 1]), // RG: a collector before RG takes one run per candidate only
  }),
  models: z.object({
    proposer: z.array(z.string().max(40)).min(1).max(8),
    eval: z.array(z.string().max(40)).min(1).max(8),
  }),
  /** the Hello-approved loop time limit (seconds), shown, never set here */
  loop_wall_s: z.number().int().positive(),
});
export type LoopOptions = z.infer<typeof loopOptionsSchema>;

export const graderFileSchema = z.object({
  path: z.string().max(200),
  size: z.number().int().nonnegative(),
  author_date: z.string().max(30),
});

const pinHeadroom = z.object({
  low: share,
  high: share,
  share: share.nullable(),
  state: z.enum(HEADROOM_STATES).nullable(),
});

export const loopPinSchema = z.object({
  ok: z.literal(true),
  repo: z.string().regex(PROJECT_HASH_RX),
  /** the commits the pin may name, newest first */
  commits: z
    .array(
      z.object({
        commit,
        age_s: z.number().nonnegative(),
        /** S5: what the commit holds, in words and numbers ("rules = v3 (approved, 0.412 unseen); grader: ...") */
        label: z.string().max(300).nullable().default(null),
        /** S5: whether its harness/ is the approved version's (null: no approved version) */
        same_as_approved: z.boolean().nullable().default(null),
      }),
    )
    .min(1)
    .max(50),
  commit,
  /** S5 start-from: the approved version, and the start the chosen pin defaults to */
  approved: approvedSchema,
  start_default: z.enum(START_CHOICES).default("pin"),
  /** the last approved pin of this loop (null: the first pin) */
  last_pin: commit.nullable(),
  files: z.array(graderFileSchema).max(500),
  /** grader files changed since the last approved pin (null on the first pin) */
  changed: z.array(z.string().max(200)).max(500).nullable(),
  loop: z.object({
    goal: z.string().max(200).nullable(), // C9: as the view's (not shown here)
    noun_plural: z.string().max(18),
    runs_candidate_code: z.boolean(),
    models: z.object({ proposer: z.string().max(40), eval: z.string().max(40) }),
    /** RG: the split sizes (the paired check needs 5 unseen items) and the score's direction */
    splits: z.object({ practice: count, check: count, unseen: count }).nullable().default(null),
    direction: direction.default("max"),
  }),
  defaults: z.object({
    iterations: z.number().int(),
    best_of: z.number().int(),
    cost_cap_usd: num,
    plateau: z.number().int(),
    repeats: runs.default(1),
  }),
  /** RG follow-up (L7): K, the start version's check re-runs at setup (a collector before it sent none: 3) */
  reruns: z.number().int().min(2).max(20).default(3),
  /** RG: the run's first estimates per run (list prices), the setup's cost line is built from them */
  estimates: z
    .object({ propose: money, practice: money, check: money, unseen: money })
    .nullable()
    .default(null),
  /** RG: the headroom band, and the starting version's check-item share once an earlier run measured it (the default
   * start's) */
  headroom: pinHeadroom.nullable().default(null),
  /** S5 fix round M1: the same per start choice (null for "approved" without an approved version; null from an older
   * collector, which sends only `headroom`) */
  headrooms: z
    .object({ pin: pinHeadroom.nullable(), approved: pinHeadroom.nullable() })
    .nullable()
    .default(null),
});
export type LoopPin = z.infer<typeof loopPinSchema>;
export type PinHeadroom = z.infer<typeof pinHeadroom>;

export interface LoopLaunchRequest {
  repo: string;
  pin: string;
  iterations: number;
  best_of: number;
  cost_cap_usd: number;
  plateau: number;
  /** RG: runs per candidate on the unseen items (1 to 3) */
  repeats: number;
  /** S5: the approved version's rules on the pin, or the pin as is (sent only when the pin names an approved version,
   * so an older collector never sees it) */
  start?: StartChoice;
  models: { proposer: string; eval: string };
  privacy: PrivacyLevel;
}

/** What a promotion decision prepares: nothing has changed; `summary` is exactly what Hello is asked to approve. */
export const preparedCardSchema = z.object({
  ok: z.literal(true),
  prepare_id: uuid,
  nonce: z.string().regex(/^[0-9a-f]{32}$/),
  summary: z.string().max(16_000),
  summary_sha256: z.string().regex(/^[0-9a-f]{64}$/),
  expires_in_s: z.number().nullable(),
  presence: z.boolean(),
  /** 5.2 D3: the purpose Hello signs under. 5.2 FX2 (D9 S-L1): required; the 5.1 fallback to the launch purpose is gone,
   * so an answer without it (a steered one naming a real launch) is refused, never signed as a launch */
  purpose: z.literal("mc-card-v1"),
});
export type PreparedCard = z.infer<typeof preparedCardSchema>;

/* --- 5.2 D3: going live, shadow and revert (each its own Windows Hello purpose) ----------------------------------------- */

/** lineage's version id: `<commit>:<sha256 of the harness tree | none>` */
export const VERSION_ID_RX = /^[0-9a-f]{40}:(?:[0-9a-f]{64}|none)$/;
const versionId = z.string().regex(VERSION_ID_RX);
export const PROMOTE_ACTIONS = ["go_live", "revert", "shadow"] as const;
export type PromoteAction = (typeof PROMOTE_ACTIONS)[number];
export const SHADOW_VERDICTS = ["running", "no_worse", "worse", "ended_early", "over_cap", "failed"] as const;

const shadowResultSchema = z.object({
  items: z.number().int().nonnegative(),
  needed: z.number().int().nonnegative(),
  margin: num,
  spent_usd: money,
  verdict: z.enum(SHADOW_VERDICTS),
  mean_diff: num.nullable(),
  lower: num.nullable(),
});
const versionRefSchema = z.object({ id: versionId, number: version.nullable(), commit });

export const promotionSchema = z.object({
  repo: z.string().regex(PROJECT_HASH_RX),
  readable: z.boolean(),
  active: versionRefSchema.nullable(),
  ref: z.enum(MIRROR_STATES).catch("unknown"),
  blocked: z.enum(["run_live", "shadow_running", "history_unreadable"]).nullable().catch(null),
  shadow: z
    .object({
      target: versionId,
      number: version.nullable(),
      batch: z.number().int(),
      items: z.number().int(),
      needed: z.number().int(),
      margin: num,
      cost_cap_usd: money,
      spent_usd: money,
      step: z.enum(["candidate", "active", "done"]),
    })
    .nullable(),
  candidates: z
    .array(
      z.object({
        id: versionId,
        number: version.nullable(),
        commit,
        state: z.enum(["approved", "shadow"]),
        question: z.string().max(400),
        recommend: z.enum(["shadow", "go_live", "keep_active"]),
        shadow_possible: z.boolean(),
        no_shadow: z.string().max(40).nullable(),
        result: shadowResultSchema.nullable(),
      }),
    )
    .max(20),
  reverts: z.array(versionRefSchema).max(20),
  // 5.2 D6: the card's line when the unseen items are worn (it never blocks); null otherwise or from an older collector
  worn: z.string().max(80).nullable().catch(null).default(null),
});
export type Promotion = z.infer<typeof promotionSchema>;

export const preparedPromotionSchema = preparedCardSchema.extend({
  purpose: z.enum(["mc-golive-v1", "mc-revert-v1", "mc-shadow-v1"]),
  action: z.enum(PROMOTE_ACTIONS),
});
export type PreparedPromotion = z.infer<typeof preparedPromotionSchema>;

/* --- 5.2 D5: A/B (two versions, paired on the same items of one split, under its own Hello purpose) ------------------- */
export const AB_SPLITS = ["dev", "holdout"] as const;
export type ABSplit = (typeof AB_SPLITS)[number];
export const AB_VERDICTS = [
  "running",
  "better",
  "worse",
  "within_noise",
  "ended_early",
  "over_cap",
  "failed",
] as const;
export const AB_OUTCOMES = ["live", "approved", "rejected", "crashed", "scored"] as const;
export type ABOutcome = (typeof AB_OUTCOMES)[number];
const abId = z.string().regex(/^[0-9a-f]{16}$/);
export const abViewSchema = z.object({
  options: z
    .array(
      z.object({
        id: versionId,
        number: version.nullable(),
        state: z.string().max(20),
        // 5.2 LX: the run the number comes from (1 = oldest), its start, the best check score, the fixed outcome word;
        // optional so a collector from before LX still draws (its options are then one ungrouped list)
        run: z.number().int().min(1).max(999_999).nullable().optional(),
        run_started: num.nullable().optional(),
        check: score.optional(),
        outcome: z.enum(AB_OUTCOMES).optional(),
      }),
    )
    .max(50),
  splits: z.array(z.enum(AB_SPLITS)).max(2),
  cost_cap_usd: money,
  running: z
    .object({
      ab_id: abId,
      a: versionId,
      b: versionId,
      split: z.enum(AB_SPLITS),
      items: z.number().int().nonnegative(),
      cost_cap_usd: money,
      spent_usd: money,
      looks: z.number().int().nonnegative(),
      step: z.enum(["a", "b", "done"]),
    })
    .nullable(),
  recorded_running: abId.nullable(),
  results: z
    .array(
      z.object({
        ab_id: abId,
        a_number: version.nullable(),
        b_number: version.nullable(),
        split: z.enum(AB_SPLITS),
        items: z.number().int().nonnegative(),
        spent_usd: money,
        looks: z.number().int().nonnegative(),
        verdict: z.enum(AB_VERDICTS),
        words: z.string().max(200),
      }),
    )
    .max(50),
});
export type ABView = z.infer<typeof abViewSchema>;

export const preparedABSchema = preparedCardSchema.extend({ purpose: z.literal("mc-ab-v1") });
export type PreparedAB = z.infer<typeof preparedABSchema>;

/* --- 5.2 U1: the lasting lineage (D1's read route: core/agents/lineage.py entry_view, loop_wiring.lineage) ------------ */
/** lineage.NOT_RECORDED: a field the record never had (migrated or pruned history). The page says "not recorded". */
export const NOT_RECORDED = "not_recorded";
const notRecorded = z.literal(NOT_RECORDED);
/** lineage.STATES (plan §6) */
export const LINEAGE_STATES = ["candidate", "rejected", "approved", "shadow", "retired", "active"] as const;
export type LineageState = (typeof LINEAGE_STATES)[number];
const lineageId = z.string().regex(/^(?:[0-9a-f]{40}|[0-9a-f]{64}):(?:[0-9a-f]{64}|none)$/);
const lineageScores = z.object({ train: score, dev: score, holdout: score });
export const lineageAppearanceSchema = z.object({
  run_id: z.union([runId, notRecorded]),
  number: z.number().int().min(1).max(999_999),
  status: z.union([z.enum([...VERSION_STATUSES]), notRecorded]),
  scores: z.union([lineageScores, notRecorded]),
  proposed_at: z.union([num, notRecorded]).nullable(),
  // 5.2 SF2: the run's number by the A/B pickers' rule (loop_wiring.timed_run_ordinals, over the whole record); null for
  // a run with no recorded time; optional so a collector from before SF2 still draws (not shown yet: U1 may use it)
  run_ordinal: z.number().int().min(1).max(999_999).nullable().optional(),
});
export type LineageAppearance = z.infer<typeof lineageAppearanceSchema>;
export const lineageEntrySchema = z.object({
  id: lineageId,
  number: version.nullable(),
  numbers: z.array(version).max(200),
  parent_id: z.union([lineageId, notRecorded]).nullable(),
  state: z.enum(LINEAGE_STATES),
  decision: z.union([z.enum(["gate", "user", "superseded", "stopped"]), notRecorded]).nullable(),
  was_active: z.union([z.boolean(), notRecorded]),
  edit: z
    .union([
      z.object({
        files: z.number().int().nonnegative(),
        added: z.number().int().nonnegative(),
        removed: z.number().int().nonnegative(),
      }),
      notRecorded,
    ])
    .nullable(),
  appearances: z.array(lineageAppearanceSchema).max(100),
  appearances_total: z.number().int().nonnegative(),
});
export type LineageEntry = z.infer<typeof lineageEntrySchema>;
/** `POST /api/agents/loops/lineage`: one repo's versions, newest first, numbers, hashes and fixed labels only. */
export const lineageSchema = z.object({
  ok: z.literal(true),
  repo: z.string().regex(PROJECT_HASH_RX),
  readable: z.boolean(),
  history_incomplete: z.boolean(),
  entries: z.array(lineageEntrySchema).max(1000),
  active: lineageId.nullable(),
  archived_count: z.number().int().nonnegative(),
  total_entries: z.number().int().nonnegative(),
  truncated: z.number().int().nonnegative(),
});
export type Lineage = z.infer<typeof lineageSchema>;

export type Decision = "approve" | "turn_down";

const actionSchema = z.looseObject({ ok: z.literal(true) });

/* --- the calls --------------------------------------------------------------------------------------------------------- */

const LOOPS = "/api/agents/loops";
const SLOW_MS = 35_000; // a prepare runs git in the collector (as a launch's does)

export const LOOPS_KEY = "agents-loops";
export const LOOP_KEY = "agents-loop";
/** guided setup's options query (the Loops list reads the same answer for its per-task "Best so far" and New loop) */
export const LOOP_OPTIONS_KEY = "agents-loop-options";
export const LOOPS_INTERVAL_MS = 15_000;
export const LOOP_INTERVAL_MS = 5_000;
/** 5.2 U1: one repo's lineage (an answer up to 3 MB: read slowly while a run is live, once when it has ended) */
export const LINEAGE_KEY = "agents-loop-lineage";
export const LINEAGE_INTERVAL_MS = 30_000;

export function loopsPath(privacy: PrivacyLevel): string {
  return `${LOOPS}?privacy=${privacy}`;
}

export function loopPath(id: string, privacy: PrivacyLevel): string {
  if (!LOOP_RUN_ID_RX.test(id)) throw new Error("not a loop run id");
  return `${LOOPS}/${encodeURIComponent(id)}?privacy=${privacy}`;
}

export function fetchLoops(privacy: PrivacyLevel, signal?: AbortSignal): Promise<LoopList> {
  return signedRequest("GET", loopsPath(privacy), loopListSchema, signal === undefined ? {} : { signal });
}

export function fetchLoop(id: string, privacy: PrivacyLevel, signal?: AbortSignal): Promise<LoopDetail> {
  return signedRequest(
    "GET",
    loopPath(id, privacy),
    loopDetailSchema,
    signal === undefined ? {} : { signal },
  );
}

export function fetchLoopOptions(privacy: PrivacyLevel): Promise<LoopOptions> {
  return signedRequest("POST", `${LOOPS}/options`, loopOptionsSchema, {
    body: { privacy },
    timeoutMs: SLOW_MS,
  });
}

export function fetchLoopPin(repo: string, pin: string | null, privacy: PrivacyLevel): Promise<LoopPin> {
  return signedRequest("POST", `${LOOPS}/pin`, loopPinSchema, {
    body: pin === null ? { repo, privacy } : { repo, commit: pin, privacy },
    timeoutMs: SLOW_MS,
  });
}

export function prepareLoop(request: LoopLaunchRequest): Promise<Prepared> {
  return signedRequest("POST", `${LOOPS}/prepare`, preparedSchema, { body: request, timeoutMs: SLOW_MS });
}

export function commitLoop(launchId: string, nonce: string, signature: string): Promise<unknown> {
  return signedRequest("POST", `${LOOPS}/commit`, actionSchema, {
    body: { launch_id: launchId, nonce, signature },
    timeoutMs: SLOW_MS,
  });
}

export function prepareCard(
  run: string,
  card: string,
  decision: Decision,
  privacy: PrivacyLevel,
): Promise<PreparedCard> {
  return signedRequest("POST", `${LOOPS}/card/prepare`, preparedCardSchema, {
    body: { run_id: run, card_id: card, decision, privacy },
    timeoutMs: SLOW_MS,
  });
}

export function commitCard(prepareId: string, nonce: string, signature: string): Promise<unknown> {
  return signedRequest("POST", `${LOOPS}/card/commit`, actionSchema, {
    body: { prepare_id: prepareId, nonce, signature },
    timeoutMs: SLOW_MS,
  });
}

export function preparePromotion(
  repo: string,
  action: PromoteAction,
  target: string,
  privacy: PrivacyLevel,
): Promise<PreparedPromotion> {
  return signedRequest("POST", `${LOOPS}/promote/prepare`, preparedPromotionSchema, {
    body: { repo, action, target, privacy },
    timeoutMs: SLOW_MS,
  });
}

export function commitPromotion(prepareId: string, nonce: string, signature: string): Promise<unknown> {
  return signedRequest("POST", `${LOOPS}/promote/commit`, actionSchema, {
    body: { prepare_id: prepareId, nonce, signature },
    timeoutMs: SLOW_MS,
  });
}

/** Ending a shadow early needs no Hello (it only stops spending; nothing goes live). */
export function stopShadow(repo: string): Promise<unknown> {
  return signedRequest("POST", `${LOOPS}/shadow/stop`, actionSchema, { body: { repo }, timeoutMs: SLOW_MS });
}

/** 5.2 D5: an A/B of version B against version A on the check or unseen items: prepared (nothing starts), then
 * committed with a Hello proof under mc-ab-v1. */
export function prepareAB(
  repo: string,
  a: string,
  b: string,
  split: ABSplit,
  privacy: PrivacyLevel,
): Promise<PreparedAB> {
  return signedRequest("POST", `${LOOPS}/ab/prepare`, preparedABSchema, {
    body: { repo, a, b, split, privacy },
    timeoutMs: SLOW_MS,
  });
}

export function commitAB(prepareId: string, nonce: string, signature: string): Promise<unknown> {
  return signedRequest("POST", `${LOOPS}/ab/commit`, actionSchema, {
    body: { prepare_id: prepareId, nonce, signature },
    timeoutMs: SLOW_MS,
  });
}

/** Ending an A/B early needs no Hello (nothing in any loop changes; what it spent stays spent). */
export function stopAB(repo: string): Promise<unknown> {
  return signedRequest("POST", `${LOOPS}/ab/stop`, actionSchema, { body: { repo }, timeoutMs: SLOW_MS });
}

/** 5.2 D4: what the user did next after one piece of advice: a fixed word, a signed window request (no Hello: it changes
 * nothing in the loop). */
export function recordNextAction(run: string, adviceId: string, action: NextAction): Promise<unknown> {
  return signedRequest("POST", `${LOOPS}/next-action`, actionSchema, {
    body: { run_id: run, advice_id: adviceId, action },
    timeoutMs: SLOW_MS,
  });
}

/** 5.2 U1: one repo's lineage (a signed read; every field is a number, a hash or a fixed label at every level). */
export function fetchLineage(repo: string, privacy: PrivacyLevel, signal?: AbortSignal): Promise<Lineage> {
  return signedRequest("POST", `${LOOPS}/lineage`, lineageSchema, {
    body: { repo, privacy },
    timeoutMs: SLOW_MS,
    ...(signal === undefined ? {} : { signal }),
  });
}

/** Stop needs no Hello (stopping is safe): a signed window request. */
export function stopLoop(run: string): Promise<unknown> {
  return signedRequest("POST", `${LOOPS}/stop`, actionSchema, { body: { run_id: run }, timeoutMs: SLOW_MS });
}

/* --- the hooks --------------------------------------------------------------------------------------------------------- */

export function useLoops(privacy: PrivacyLevel, intervalMs: number | false = LOOPS_INTERVAL_MS) {
  return useQuery({
    queryKey: [LOOPS_KEY, privacy],
    queryFn: ({ signal }) => fetchLoops(privacy, signal),
    refetchInterval: intervalMs,
    retry: false,
  });
}

/** The options route, fetched when first wanted and never polled (it runs git in the collector). */
export function useLoopOptions(privacy: PrivacyLevel) {
  return useQuery({
    queryKey: [LOOP_OPTIONS_KEY, privacy],
    queryFn: () => fetchLoopOptions(privacy),
    retry: false,
  });
}

export function useLoop(
  id: string | null,
  privacy: PrivacyLevel,
  intervalMs: number | false = LOOP_INTERVAL_MS,
  /** s5-loops-list fix round M1: true for a run that has ended (it never changes by itself): read once, kept fresh, so a
   * remount or going Back sends no new request; a change made here (`afterLoopChange`) still re-reads it */
  ended = false,
) {
  return useQuery({
    queryKey: [LOOP_KEY, id, privacy],
    queryFn: ({ signal }) => fetchLoop(id ?? "", privacy, signal),
    refetchInterval: intervalMs,
    retry: false,
    enabled: id !== null,
    ...(ended ? { staleTime: Infinity } : {}),
  });
}

/** 5.2 U1: a repo's lineage; null repo: nothing is read. Polled slowly while a run is live, read once otherwise. */
export function useLineage(repo: string | null, privacy: PrivacyLevel, live: boolean) {
  return useQuery({
    queryKey: [LINEAGE_KEY, repo, privacy],
    queryFn: ({ signal }) => fetchLineage(repo ?? "", privacy, signal),
    refetchInterval: live ? LINEAGE_INTERVAL_MS : false,
    retry: false,
    enabled: repo !== null,
  });
}

/**
 * What to read again after a change to one loop run (a stop, an approval or a turn-down): the list, the options (the
 * approved version moves) and that run's own detail, never the other runs' details (s5-loops-list fix round M1/M2).
 * 5.2 U1: and the lineage (a go-live, a revert or an approval changes a version's state there too).
 */
export function afterLoopChange(runId: string): (query: { queryKey: readonly unknown[] }) => boolean {
  return (query) => {
    const [key, id] = query.queryKey;
    return (
      key === LOOPS_KEY ||
      key === LOOP_OPTIONS_KEY ||
      key === LINEAGE_KEY ||
      (key === LOOP_KEY && id === runId)
    );
  };
}
