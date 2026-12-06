import { z } from "zod";
import { apiBase } from "@/api/base";
import { ApiError, describeIssues, reportOnce } from "@/api/client";
import { countDiag, noteFetch, setDiagState, takeDiag, type DiagReport } from "@/api/agentsDiag";
import { getAgentsSigner, nonceOf, sha256Hex } from "@/api/agentsSigner";
import { errorBodySchema } from "@/api/schemas";
import type { PrivacyLevel } from "@/widgets/privacy";

/* ---------------------------------------------------------------------------------------------------------------------
 * The agents API's payloads (core/agents/api.py). Every string is one the server re-checked against the schema's own
 * patterns; the client checks the shape again and never renders anything it did not parse.
 * ------------------------------------------------------------------------------------------------------------------- */

const kind = z.string().max(40);
const ts = z.string().max(30).nullable();
/** A salted project hash (A3b): served at privacy off only, so a project can be renamed. */
export const PROJECT_HASH_RX = /^h:[0-9a-f]{16}$/;
const projectHash = z.string().regex(PROJECT_HASH_RX).nullable();
/** A label's text (see LABEL_RX), declared here so the projects schema can use it. */
const LABEL_RX_SOURCE = /^[A-Za-z0-9 _.-]{1,40}$/;
/** The opt-in title (A3b): cleaned and cut to 80 characters by the server; served at privacy off with titles on only. */
const title = z.string().max(80).nullable();
/** Hand checks: a subagent's agent type (a built-in name, an Antigravity type, or "custom"), for its name when it has no
 * title; null at privacy full. Optional: an older server does not send it. */
const agentType = z
  .string()
  .regex(/^[A-Za-z0-9_-]{1,40}$/)
  .nullable()
  .optional();
export const RUN_CLASSES = ["orchestrator", "solo", "subagent"] as const;
export type RunClass = (typeof RUN_CLASSES)[number];
/** An Antigravity run's class and the model A6 assumes for it (the source reports none); null for every other run. */
const runClassFields = {
  run_class: z.enum(RUN_CLASSES).nullable(),
  assumed_model: z.string().max(100).nullable(),
  assumed_basis: z.enum(["assumed", "tier"]).nullable(),
};

export interface AgentRun {
  run_id: string;
  kind: string;
  model: string | null;
  project: string | null;
  project_masked: boolean;
  project_hash: string | null;
  title: string | null;
  agent_type?: string | null | undefined;
  run_class: RunClass | null;
  assumed_model: string | null;
  assumed_basis: "assumed" | "tier" | null;
  status: string;
  /** s4-fix2 review N1: live never holds an ended run (LIVE_STATUSES), but one slip must not fail the whole board. */
  pill: RunPill;
  waiting_for: string | null;
  since: string | null;
  seconds_in_status: number;
  tokens_today: number;
  link: string | null;
  desktop_id: string | null;
  /** Idle for longer than the server's stale_after_s: off the board, unless kept as the parent of a live child. */
  stale: boolean;
  /** 5.2 BG: an idle run's background work still open ("tests": a test run, "other": anything else); null otherwise.
   * 5.2 FE: a working or waiting run's too (the pill adds it to its own words; a working pill shows only the ring).
   * Absent from an older server (null). */
  background?: Background | null | undefined;
  /** 5.2 ETA: when that background test run should finish (only with background `tests`), else null. Absent from an
   * older server (null). */
  eta?: Eta | null | undefined;
  /** 5.2 FE: an idle session's helpers at work (null on every other run; absent from an older server: null). */
  family?: Family | null | undefined;
  children: AgentRun[];
}

/** 5.2 FE (core/agents/family.py): how many of an idle session's subagents are working or have background work open
 * (`helpers`), how many of them work, how many test runs are open (the session's own included), the soonest expected
 * result and the soonest low and high ends of the ranges (times), and `over` when every open test run is past its high
 * end. Counts and times only: it names nothing. */
export interface Family {
  helpers: number;
  helpers_working: number;
  tests_open: number;
  next_due: string | null;
  next_range: [string, string] | null;
  over: boolean;
}
const familyCount = z.number().int().nonnegative().max(256); // family.MAX_FAMILY_RUNS
/** A malformed summary is no summary (never fails the board). */
const family = z
  .object({
    helpers: familyCount.min(1),
    helpers_working: familyCount,
    tests_open: z.number().int().nonnegative().max(257),
    next_due: z.string().max(30).nullable(),
    next_range: z.tuple([z.string().max(30), z.string().max(30)]).nullable(),
    over: z.boolean(),
  })
  .nullable()
  .optional()
  .catch(null);

/** The pills a run is served with. 5.2 SY: + "done" (its turn ended with the done label: the Finished fold). */
export const RUN_PILLS = ["working", "waiting", "idle", "ended", "failed", "done"] as const;
export type RunPill = (typeof RUN_PILLS)[number];

export const BACKGROUNDS = ["tests", "other"] as const;
export type Background = (typeof BACKGROUNDS)[number];
/** 5.2 BG: an unknown or malformed value is no background (never fails the board). */
const background = z.enum(BACKGROUNDS).nullable().optional().catch(null);

/** 5.2 ETA: an idle run's open background test run, as the same repo's earlier test runs time it: when it started, the
 * usual duration and, when those runs vary a lot, a range (seconds), and how many runs it rests on (3 to 8). Times and
 * numbers only: the view computes the minutes left from its own clock. */
export interface Eta {
  started: string;
  /** 5.2 TP planner fix: null when there is no history to time it by (with `runs` 0, `range_s` null): the estimate is
   * then served only for the run's live counts (`progress`, never null then). */
  usual_s: number | null;
  range_s: [number, number] | null;
  runs: number;
  /** 5.2 TL: a full suite or a focused run (null from an older server). */
  scope?: "suite" | "focused" | null | undefined;
  /** 5.2 TL: the runs the estimate rests on, [end time, seconds], oldest first (null from an older server). */
  recent?: [string, number][] | null | undefined;
  /** 5.2 TP: the run's live counts from the recorder's progress file (null: none known, a stale file, an older
   * server). */
  progress?: EtaProgress | null | undefined;
}

/** 5.2 TP: how far a running test run has got: tests finished, collected and failed so far (numbers only). */
export interface EtaProgress {
  done: number;
  total: number;
  failed: number;
  /** Whole seconds those counts took (the run's start to its last update). */
  run_s?: number | undefined;
  /** The server's floor (core/agents/eta.py paced): enough done, for long enough, to time the rest by the run's own
   * rate. Missing or malformed is false: the words keep the history's. */
  paced?: boolean | undefined;
}
const testCount = z.number().int().nonnegative().max(10_000_000); // core/agents/eta.py MAX_TESTS
/** A malformed progress is no progress (the estimate itself still shows): whole counts, total above 0, done and
 * failed at most total. */
const etaSeconds = z
  .number()
  .int()
  .nonnegative()
  .max(7 * 24 * 3600);
const etaProgressSchema = z
  .object({
    done: testCount,
    total: testCount.min(1),
    failed: testCount,
    run_s: etaSeconds.optional().catch(undefined),
    paced: z.boolean().optional().catch(undefined),
  })
  .refine((p) => p.done <= p.total && p.failed <= p.total)
  .nullable()
  .optional()
  .catch(null);
/** A malformed estimate is no estimate (never fails the board). 5.2 TL: a malformed scope or recent list is only
 * that detail missing (the estimate itself still shows). */
const eta = z
  .object({
    started: z.string().max(30),
    usual_s: etaSeconds.nullable(),
    range_s: z.tuple([etaSeconds, etaSeconds]).nullable(),
    runs: z.number().int().min(0).max(8),
    scope: z.enum(["suite", "focused"]).nullable().optional().catch(null),
    recent: z
      .array(z.tuple([z.string().max(30), etaSeconds]))
      .max(8)
      .nullable()
      .optional()
      .catch(null),
    progress: etaProgressSchema, // 5.2 TP
  })
  // 5.2 TP planner fix: with history, 3 to 8 runs; without (usual_s null), 0 runs, no range, and live counts
  .refine((e) =>
    e.usual_s === null ? e.runs === 0 && e.range_s === null && e.progress != null : e.runs >= 3,
  )
  .nullable()
  .optional()
  .catch(null);

const agentRunSchema: z.ZodType<AgentRun> = z.lazy(() =>
  z.object({
    run_id: z.string().max(40),
    kind,
    model: z.string().max(100).nullable(),
    project: z.string().max(60).nullable(),
    project_masked: z.boolean(),
    project_hash: projectHash,
    title,
    agent_type: agentType,
    ...runClassFields,
    status: z.string().max(20),
    pill: z.enum(RUN_PILLS),
    waiting_for: z.string().max(40).nullable(),
    since: ts,
    seconds_in_status: z.number().nonnegative(),
    tokens_today: z.number().int().nonnegative(),
    link: z.string().max(20).nullable(),
    desktop_id: z.string().max(60).nullable(),
    stale: z.boolean(),
    background,
    eta, // 5.2 ETA
    family, // 5.2 FE
    children: z.array(agentRunSchema).max(200),
  }),
);

const envelope = {
  store: z.enum(["ok", "absent"]),
  partial: z.boolean(),
  privacy: z.enum(["off", "semi", "full"]),
  generated_at: z.string(),
};

/**
 * wi-m (core/agents/api.py WARMUP_STATES): whether the server's view of the store has been read to its head since it
 * started (or was reset). "loading": the answer holds nothing (no rows, no counts, no alerts), so the data layer shows it
 * as loading (useSource); "late": still catching up after the server's time cap, the rows are shown with a note and no
 * alert is served; "ready": as before. An older server sends none: ready.
 */
export const WARMUP_STATES = ["loading", "late", "ready"] as const;
export type Warmup = (typeof WARMUP_STATES)[number];
const warmup = { warmup: z.enum(WARMUP_STATES).default("ready") };
/** wi-m: the quiet line in place of the rows while the server catches up, and the note once the time cap has passed. */
export const WARMUP_LOADING_TEXT = "Loading agents…";
export const WARMUP_LATE_TEXT = "Still catching up: some agents may be missing or out of date.";

export const agentsLiveSchema = z.object({
  ...envelope,
  ...warmup,
  counts: z.object({ working: z.number(), waiting: z.number(), idle: z.number(), older_idle: z.number() }),
  groups: z
    .array(z.object({ root_run_id: z.string().max(40), runs: z.array(agentRunSchema).max(200) }))
    .max(200),
  /** A3b: the stale runs left off the board, most recently active first (at most 100; counts.older_idle is exact). */
  older: z.array(agentRunSchema).max(100),
  stale_after_s: z.number().nonnegative(),
  /** B6b: the run tree (nodes plus typed edges, see liveTreeSchema below). Absent from an older server; a malformed one
   * is dropped rather than failing the whole board (the rows then come from `groups` and `older`). */
  tree: z
    .lazy(() => liveTreeSchema)
    .optional()
    .catch(undefined),
  /** HR: the runs the user hid from the board (newest hide first; at most 100, `hidden_total` is exact), named like the
   * board's rows. Absent from an older server; a malformed list is dropped rather than failing the whole board. */
  hidden: z.array(agentRunSchema).max(200).default([]).catch([]),
  hidden_total: z.number().int().nonnegative().default(0).catch(0),
  /** 5.2 SY: the sessions whose turn ended with the "done" label (their result went to their planner), off the board,
   * newest first (at most 100; `finished_total` is exact). Absent from an older server; a malformed list is dropped. */
  finished: z.array(agentRunSchema).max(100).default([]).catch([]),
  finished_total: z.number().int().nonnegative().default(0).catch(0),
});
export type AgentsLive = z.infer<typeof agentsLiveSchema>;

export const attentionItemSchema = z.object({
  run_id: z.string().max(40),
  group_key: z.string().max(40),
  reason: z.enum(["waiting_approval", "waiting_input", "failed"]),
  waiting_for: z.string().max(40).nullable(),
  since: ts,
  seconds: z.number().nonnegative(),
  kind,
  model: z.string().max(100).nullable(),
  project: z.string().max(60).nullable(),
  project_masked: z.boolean(),
  project_hash: projectHash,
  title,
  ...runClassFields,
  desktop_id: z.string().max(60).nullable(),
  transitions: z.array(z.tuple([ts, z.string().max(20), z.string().max(40).nullable()])).max(16),
});
export type AttentionItem = z.infer<typeof attentionItemSchema>;

/* --- B4: "your turn" and stuck runs (core/agents/api.py b4_attention) ----------------------------------------------- */

/** B4: what a row or an alert may carry, as data ("open-session" is rendered with B5's OpenSessionButton). */
export const alertActionSchema = z.discriminatedUnion("id", [
  z.object({ id: z.literal("mark-seen"), run_id: z.string().max(40), turn_ended_at: z.string().max(30) }),
  z.object({ id: z.literal("open-session"), desktop_id: z.string().max(60) }),
]);
export type AlertAction = z.infer<typeof alertActionSchema>;
const actions = z.array(alertActionSchema).max(2);

const b4RunFields = {
  run_id: z.string().max(40),
  group_key: z.string().max(40),
  kind,
  model: z.string().max(100).nullable(),
  project: z.string().max(60).nullable(),
  project_masked: z.boolean(),
  project_hash: projectHash,
  title,
  ...runClassFields,
  desktop_id: z.string().max(60).nullable(),
  actions,
};

/** B4: a session whose turn ended with no prompt from the user since (newest first). */
export const yourTurnItemSchema = z.object({
  ...b4RunFields,
  ended_at: ts,
  seconds: z.number().nonnegative(),
  /** Antigravity: the end is its DB's idle status, so the time is approximate. */
  approximate: z.boolean(),
  /** 5.2 BW: when the background work that held this turn back ended (null: nothing held it back; absent from an older
   * collector), and whether it was a test run. */
  work_ended_at: ts.default(null),
  work_label: z.enum(["tests", "other"]).nullable().default(null),
});
export type YourTurnItem = z.infer<typeof yourTurnItemSchema>;

/** B4: core/agents/stuck.py RULES. */
export const STUCK_RULES = ["api_retries", "tool_failures", "no_activity"] as const;
export type StuckRule = (typeof STUCK_RULES)[number];

/** B4: a working session that may be stuck (longest first). */
export const stuckItemSchema = z.object({
  ...b4RunFields,
  rule: z.enum(STUCK_RULES),
  since: ts,
  seconds: z.number().nonnegative(),
  /** Failures in a row, retries, or (no_activity) seconds without activity. */
  count: z.number().int().nonnegative(),
  /** tool_failures: a built-in tool's name (null for an MCP tool, and at privacy full). */
  tool: z.string().max(40).nullable(),
});
export type StuckItem = z.infer<typeof stuckItemSchema>;

/** A4: the kinds of alert (core/agents/alerts.py KIND_ORDER); B4 adds "finished" and "stuck". */
export const ALERT_KINDS = ["approval", "input", "failed", "finished", "stuck", "cost"] as const; // B7: "cost"
export type AlertKind = (typeof ALERT_KINDS)[number];

/**
 * A4: one open alert. Fixed fields only: a stable id (the same after a restart, a reconnect or a rebuild, so it is never
 * shown twice), the run, an enum kind, the source time it was raised at, and the project exactly as the attention item
 * names it (the label at privacy off, null at semi and full). B4: a finished or stuck alert may carry `actions` (data
 * only); the A4 kinds carry none.
 */
export const alertSchema = z.object({
  alert_id: z.string().max(40),
  run_id: z.string().max(40),
  kind: z.enum(ALERT_KINDS),
  raised_at: ts,
  project: z.string().max(60).nullable(),
  actions,
});
export type Alert = z.infer<typeof alertSchema>;

/** 5.2 SN (core/agents/api.py quiet_split): a snoozed row in force, named like the lists' rows (masked per privacy),
 * with its level (what it is when it comes back: "needs" you or "your turn"), when it was snoozed and when it wakes. */
export const snoozedItemSchema = z.object({
  run_id: z.string().max(40),
  group_key: z.string().max(40),
  kind,
  model: z.string().max(100).nullable(),
  project: z.string().max(60).nullable(),
  project_masked: z.boolean(),
  project_hash: projectHash,
  title,
  ...runClassFields,
  desktop_id: z.string().max(60).nullable(),
  level: z.enum(["needs", "turn"]),
  snoozed_at: z.string().max(30),
  until: z.string().max(30),
});
export type SnoozedItem = z.infer<typeof snoozedItemSchema>;

/** 5.2 FO: focus mode while it is on (`until` null: until the user turns it off). Times only. */
export const focusSchema = z.object({ since: z.string().max(30), until: z.string().max(30).nullable() });
export type Focus = z.infer<typeof focusSchema>;

/** 5.2 CM (core/agents/desk.py): one desk command as the collector logged it. Fixed words, numbers and the command's
 * id only: never a label, a run id or a token. */
export const DESK_COMMANDS = ["seen", "snooze", "focus", "open", "undo", "reply"] as const; // 5.2 RP: + reply
export const DESK_RESULTS = ["done", "nothing", "refused"] as const;
export const DESK_REASONS = [
  "done",
  "no_change",
  "nothing_waiting",
  "not_listed",
  "changed",
  "not_allowed",
  "gone",
  "app_closed",
  "moved",
  "nothing_to_undo",
  "too_late",
  "not_newest",
  "undo_of_undo",
  "rate_limited",
  "bad_request",
  "repeat_id",
  "not_saved",
  "timed_out",
  // 5.2 RP: a desk reply waiting for the user, tapped, sent, expired, cancelled; two sessions waiting; one pending
  "waiting",
  "opened",
  "sent",
  "expired",
  "cancelled",
  "ambiguous",
  "pending",
] as const;
export const deskEntrySchema = z.object({
  at: z.string().max(30),
  id: z.string().max(64).nullable(),
  source: z.enum(["voice", "gesture"]).nullable(),
  command: z.enum(DESK_COMMANDS).nullable(),
  minutes: z.number().int().min(0).max(60).nullable(),
  status: z.string().max(20).nullable(),
  kind: z.string().max(20).nullable(),
  result: z.enum(DESK_RESULTS),
  reason: z.enum(DESK_REASONS),
  /** A run of the same refusal (rate limited, not understood) is one entry with its count. */
  count: z.number().int().min(1).max(1_000_000).default(1),
  /** 5.2 RP: a reply's length in characters (never its words); null on every other command. */
  length: z.number().int().min(1).max(120).nullable().default(null),
});
export type DeskEntry = z.infer<typeof deskEntrySchema>;

/** 5.2 RP: a desk reply waiting for the user's confirm (the marker only: its words come from `deskReply("view")`). */
export const deskReplyMarkerSchema = z.object({ id: z.string().max(64), until: z.string().max(30) });
export type DeskReplyMarker = z.infer<typeof deskReplyMarkerSchema>;

/** 5.2 CM: the desk's "open" request (select that run on the Agents page), while it lasts (about 30 s). */
export const deskOpenSchema = z.object({
  id: z.string().max(64),
  run_id: z.string().max(40),
  until: z.string().max(30),
});
export type DeskOpen = z.infer<typeof deskOpenSchema>;

export const deskSchema = z.object({
  paired: z.boolean(),
  /** Newest first, at most 20; one malformed entry is dropped on its own. */
  recent: z
    .array(z.unknown())
    .max(20)
    .transform((rows) =>
      rows.flatMap((row): DeskEntry[] => {
        const parsed = deskEntrySchema.safeParse(row);
        return parsed.success ? [parsed.data] : [];
      }),
    ),
  open: deskOpenSchema.nullable().catch(null),
  /** 5.2 RP: a reply waiting for the user (an older server sends none). */
  reply: deskReplyMarkerSchema.nullable().default(null).catch(null),
});
export type Desk = z.infer<typeof deskSchema>;
export const NO_DESK: Desk = { paired: false, recent: [], open: null, reply: null };

export const agentsAttentionSchema = z.object({
  ...envelope,
  ...warmup,
  /** The rows that need the user plus the stuck ones; never "your turn" (B4 defaults). The sidebar badge and the
   * attention card's header show it. */
  count: z.number().int().nonnegative(),
  items: z.array(attentionItemSchema).max(500),
  /** B4 (an older server sends neither: empty). */
  your_turn: z.array(yourTurnItemSchema).max(500).default([]),
  stuck: z.array(stuckItemSchema).max(500).default([]),
  /** A4: the open alerts, oldest first (one per run on the lists). */
  alerts: z.array(alertSchema).max(500),
  /** 5.2 SN: the snoozed rows (off the lists, the count and the alerts), soonest wake first. 5.2 FO: focus mode and
   * "hold everything". An older server sends none of them (nothing snoozed, focus off); a malformed one is dropped (a
   * snoozed row on its own: one bad row never hides the others, nor their Wake now). */
  snoozed: z
    .array(z.unknown())
    .max(200)
    .default([])
    .catch([])
    .transform((rows) =>
      rows.flatMap((row): SnoozedItem[] => {
        const parsed = snoozedItemSchema.safeParse(row);
        return parsed.success ? [parsed.data] : [];
      }),
    ),
  hold: focusSchema.nullable().default(null).catch(null),
  hold_all: z.boolean().default(false).catch(false),
  /** 5.2 SN: the run ids woken by time and back on a list (the app chimes once for a row that moves here from
   * `snoozed`). */
  woke: z.array(z.string().max(40)).max(200).default([]).catch([]),
  /** 5.2 CM: the desk (pairing, its recent commands, and an `open` request while it lasts). An older server sends
   * none: not paired. */
  desk: deskSchema.default(NO_DESK).catch(NO_DESK),
});
export type AgentsAttention = z.infer<typeof agentsAttentionSchema>;

export const costSchema = z.object({
  usd: z.number().nonnegative().nullable(),
  complete: z.boolean(),
  basis: z.string().max(60),
  label: z.string().max(60).nullable(),
  /** A8: "incl. 2 images" when the total holds billed images (Antigravity's generate_image, priced per image). */
  note: z.string().max(80).nullable().optional(),
  priced_requests: z.number().int().nonnegative(),
  requests: z.number().int().nonnegative(),
  masked: z.boolean(),
});
export type Cost = z.infer<typeof costSchema>;

export const usageTotalSchema = z.object({
  input: z.number().int().nonnegative(),
  output: z.number().int().nonnegative(),
  cache_read: z.number().int().nonnegative(),
  cache_write: z.number().int().nonnegative(),
  total: z.number().int().nonnegative(),
  requests: z.number().int().nonnegative(),
  /** A8: billed images in this total (an image model's row has zero tokens); absent from an older server. */
  images: z.number().int().nonnegative().optional(),
  cost: costSchema,
});
export type UsageTotal = z.infer<typeof usageTotalSchema>;

const windowSchema = z.object({
  since: z.string(),
  kinds: z.record(z.string().max(40), usageTotalSchema),
  models: z.record(z.string().max(40), z.record(z.string().max(100), usageTotalSchema)),
  /** A3d: per kind, what the source itself reported (the enterprise install's usage ledger), beside the estimate. */
  reported: z.record(z.string().max(40), usageTotalSchema).optional(),
});
export const USAGE_WINDOWS = ["today", "week", "five_hours"] as const;
export type UsageWindow = (typeof USAGE_WINDOWS)[number];

export const agentsUsageSchema = z.object({
  ...envelope,
  ...warmup,
  windows: z.object({ today: windowSchema, week: windowSchema, five_hours: windowSchema }),
  plan_limit: z.null(),
});
export type AgentsUsage = z.infer<typeof agentsUsageSchema>;

/** A3d: the enterprise install's source states (core/agents/api.py INSTANCE_STATES). */
export const INSTANCE_STATES = ["watching", "absent", "off"] as const;

export const agentsHealthSchema = z.object({
  generated_at: z.string(),
  collector: z.enum(["running", "not_running", "unverified"]),
  /** 5.2 CR: whether the running collector's code is this checkout's current code (an older server sends none). */
  server_code: z.enum(["current", "stale"]).optional(),
  collector_detail: z
    .object({
      uptime_s: z.number().nullable(),
      store_events: z.number().nullable(),
      store_runs: z.number().nullable(),
      live: z.record(z.string(), z.number().nullable()),
      /** A3d: the enterprise Claude install as a source (core/agents/api.py `_instances`). */
      instances: z
        .object({
          "claude-code-3p": z
            .object({
              state: z.enum(INSTANCE_STATES),
              sessions: z.number().nullable(),
              skipped: z.number().nullable(),
            })
            .optional(),
        })
        .optional(),
    })
    .nullable(),
  store: z.object({
    present: z.boolean(),
    events: z.number().int().nonnegative(),
    max_seq: z.number().int().nonnegative(),
    bytes: z.number().int().nonnegative(),
    partial: z.boolean(),
  }),
  cost_note: z.string().max(200),
});
export type AgentsHealth = z.infer<typeof agentsHealthSchema>;

export const wipeResultSchema = z.object({
  ok: z.literal(true),
  salt_reset: z.boolean(),
  events_before: z.number().int().nonnegative().nullable(),
});
export type WipeResult = z.infer<typeof wipeResultSchema>;

/** The agent kinds a projects row may list (core/agents/api.py PROJECT_KINDS). */
export const PROJECT_KINDS = [
  "claude-code",
  "claude-code-3p",
  "antigravity",
  "codex",
  "dashboard-sdk",
] as const;

export const agentsProjectsSchema = z.object({
  ...envelope,
  /** True from privacy semi up: the list is then empty (names and hashes are never served masked). */
  masked: z.boolean(),
  titles: z.boolean(),
  /** CS: "Show side sessions in Your turn" (off by default; an older server sends none: off). */
  side_sessions: z.boolean().default(false),
  projects: z
    .array(
      z.object({
        project_hash: z.string().regex(PROJECT_HASH_RX),
        label: z.string().max(40).nullable(),
        name: z.string().max(60).nullable(),
        last_seen: ts,
        runs: z.number().int().nonnegative(),
        /** A3c: the agent kinds of the project's runs, in a fixed order. */
        kinds: z.array(z.enum(PROJECT_KINDS)).max(PROJECT_KINDS.length),
        /** A3c: hidden from the Settings list by the user (nothing else changes). */
        hidden: z.boolean(),
        /** A3c: the folder's name, offered for a project with no label (privacy off only; the collector's memory). */
        suggestion: z.string().regex(LABEL_RX_SOURCE).nullable(),
      }),
    )
    .max(500),
  total: z.number().int().nonnegative(),
});
export type AgentsProjects = z.infer<typeof agentsProjectsSchema>;

export const settingsResultSchema = z.object({
  ok: z.literal(true),
  titles: z.boolean().nullable(),
  labels: z.number().int().nonnegative().nullable(),
  hidden: z.number().int().nonnegative().nullable().optional(),
  purged: z.number().int().nonnegative().nullable(),
});
export type SettingsResult = z.infer<typeof settingsResultSchema>;

/** A label's allowed text (the collector's rule, core/agents/agents_settings.py): 1-40 letters, digits, space, _ . - */
export const LABEL_RX = LABEL_RX_SOURCE;

/** The label as the collector would store it (trimmed), or null when the collector would refuse it. */
export function cleanLabel(text: string): string | null {
  const trimmed = text.trim();
  return trimmed !== "" && LABEL_RX.test(trimmed) ? trimmed : null;
}

const ticketSchema = z.object({
  ticket: z.string().regex(/^[0-9a-f]{32}$/),
  expires_in_s: z.number(),
  path: z.literal("/api/agents/stream"),
});

/* --- the signed fetch path ----------------------------------------------------------------------------------------- */

const DEFAULT_TIMEOUT_MS = 10_000;
const WIPE_TIMEOUT_MS = 45_000;
const AUTH_HEADER = "X-MC-Auth";
const PROOF_HEADER = "X-MC-Auth-Response";

/** An answer whose proof is missing or wrong: treated as no answer (a process squatting on the port could fake one). */
export const UNVERIFIED = "unverified answer";

export interface SignedOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
  body?: unknown;
}

/**
 * One signed call to an agents route: sign (method, raw path with its query, body hash) through the signer, send the
 * `X-MC-Auth` header, then verify the `X-MC-Auth-Response` proof of the answer BEFORE reading anything from it; a
 * missing or wrong proof is an `ApiError` with `error: "unverified answer"`. A 401 has no proof (there is no request to
 * bind it to) and is reported as `unauthorized`. Errors keep the app's one error shape.
 */
/** A failed agents action that was partly done (the backend's `detail.changed`; A7: e.g. the collector was stopped but
 * the logon task could not be removed). */
export class PartialChangeError extends ApiError {
  constructor(status: number, message: string, error: string | null) {
    super(status, message, error);
    this.name = "PartialChangeError";
  }
}

export async function signedRequest<S extends z.ZodType>(
  method: "GET" | "POST",
  path: string,
  schema: S,
  options: SignedOptions = {},
): Promise<z.infer<S>> {
  if (!path.startsWith("/api/agents/")) throw new Error("signedRequest is for the agents API only");
  // HC-lag: a GET's whole time (signing included) and how it ended go to the diagnostics (api/agentsDiag.ts)
  const began = Date.now();
  const outcome: Outcome = { value: "failed" };
  try {
    return await signedCall(method, path, schema, options, outcome);
  } finally {
    if (method === "GET") noteFetch(Date.now() - began, outcome.value);
  }
}

interface Outcome {
  value: "ok" | "aborted" | "failed";
}

async function signedCall<S extends z.ZodType>(
  method: "GET" | "POST",
  path: string,
  schema: S,
  { signal, timeoutMs = DEFAULT_TIMEOUT_MS, body }: SignedOptions,
  outcome: Outcome,
): Promise<z.infer<S>> {
  const url = `${apiBase()}${path}`;
  const text = body === undefined ? "" : JSON.stringify(body);
  const signer = getAgentsSigner();
  let header: string;
  try {
    header = await signer.sign(method, path, await sha256Hex(text));
  } catch {
    throw new ApiError(0, "Agents data needs the app secret (start the collector once).", "no signer");
  }
  const nonce = nonceOf(header);
  if (nonce === null) throw new ApiError(0, "The signer returned an unexpected value.", "no signer");

  const controller = new AbortController();
  const state = { timedOut: false };
  const timer = setTimeout(() => {
    state.timedOut = true;
    controller.abort();
  }, timeoutMs);
  const onAbort = () => {
    controller.abort();
  };
  if (signal?.aborted === true) controller.abort();
  signal?.addEventListener("abort", onAbort);
  try {
    let response: Response;
    let answer: string;
    try {
      const headers: Record<string, string> = { [AUTH_HEADER]: header };
      if (body !== undefined) headers["Content-Type"] = "application/json";
      response = await fetch(url, {
        method,
        signal: controller.signal,
        headers,
        ...(body === undefined ? {} : { body: text }),
      });
      answer = await response.text();
    } catch (error: unknown) {
      if (signal?.aborted === true) {
        outcome.value = "aborted";
        throw error;
      }
      if (state.timedOut) throw new ApiError(0, "The backend did not answer in time.", "timeout");
      throw new ApiError(0, "The backend is unreachable.", "unreachable");
    }
    if (response.status === 401) throw new ApiError(401, "unauthorized", "unauthorized");
    const proof = response.headers.get(PROOF_HEADER);
    const verified =
      proof !== null && (await signer.verify(nonce, response.status, await sha256Hex(answer), proof));
    if (!verified) throw new ApiError(response.status, UNVERIFIED, UNVERIFIED);

    let json: unknown;
    try {
      json = JSON.parse(answer);
    } catch {
      json = undefined;
    }
    if (!response.ok) {
      const parsed = errorBodySchema.safeParse(json);
      if (parsed.success) {
        const { message, error } = parsed.data.detail;
        if (parsed.data.detail["changed"] === true)
          throw new PartialChangeError(response.status, message, error);
        throw new ApiError(response.status, message, error);
      }
      throw new ApiError(response.status, `HTTP ${String(response.status)}`, null);
    }
    const result = schema.safeParse(json);
    if (!result.success) {
      reportOnce(path, json === undefined ? "(root): not JSON" : describeIssues(result.error));
      throw new ApiError(200, "unexpected response", "unexpected response");
    }
    outcome.value = "ok"; // only a verified, parsed answer: a 401, an unverified or a 5xx answer counts as failed
    return result.data;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", onAbort);
  }
}

/* --- the routes ------------------------------------------------------------------------------------------------------ */

export const AGENTS_KEYS = [
  "agents-live",
  "agents-attention",
  "agents-usage",
  "agents-health",
  "agents-projects",
] as const;
export type AgentsKey = (typeof AGENTS_KEYS)[number];

export const AGENTS_ROUTES = {
  "agents-live": { path: "/api/agents/live", schema: agentsLiveSchema, intervalMs: 15_000, private: true },
  "agents-attention": {
    path: "/api/agents/attention",
    schema: agentsAttentionSchema,
    intervalMs: 15_000,
    private: true,
    // A4: the alerts ride on this answer, and toasts matter most while the window is minimized or hidden, so this poll
    // keeps going in the background (the change notices alone would leave toasts to the stream being up)
    background: true,
  },
  "agents-usage": { path: "/api/agents/usage", schema: agentsUsageSchema, intervalMs: 30_000, private: true },
  "agents-health": {
    path: "/api/agents/health",
    schema: agentsHealthSchema,
    intervalMs: 10_000,
    private: false,
  },
  "agents-projects": {
    path: "/api/agents/projects",
    schema: agentsProjectsSchema,
    intervalMs: 60_000,
    private: true,
  },
} as const;

export interface AgentsBodies {
  "agents-live": AgentsLive;
  "agents-attention": AgentsAttention;
  "agents-usage": AgentsUsage;
  "agents-health": AgentsHealth;
  "agents-projects": AgentsProjects;
}

/** The path of one agents key at a privacy level: the level is part of the signed path, so the server masks too. */
export function agentsPath(key: AgentsKey, privacy: PrivacyLevel): string {
  const route = AGENTS_ROUTES[key];
  return route.private ? `${route.path}?privacy=${privacy}` : route.path;
}

export function fetchAgents<K extends AgentsKey>(
  key: K,
  privacy: PrivacyLevel,
  signal?: AbortSignal,
): Promise<AgentsBodies[K]> {
  const route = AGENTS_ROUTES[key];
  return signedRequest(
    "GET",
    agentsPath(key, privacy),
    route.schema,
    signal === undefined ? {} : { signal },
  ) as Promise<AgentsBodies[K]>;
}

/* --- 5.2 AS: Windows Hello on the wipe, turning start-at-logon off and desk pairing (core/agents/hello_gate.py) ---- */

/** The moves that need Hello (the salt reset is its own approval, so one never stands in for the other). */
export const HELLO_GATE_ACTIONS = ["wipe", "wipe_salt", "autostart_off", "desk_pair", "desk_unpair"] as const;
export type HelloGateAction = (typeof HELLO_GATE_ACTIONS)[number];

/** The user's Hello answer to one prepared approval: the collector checks it once, before anything changes. */
export interface HelloProof {
  id: string;
  nonce: string;
  signature: string;
}

export const preparedHelloSchema = z.object({
  ok: z.literal(true),
  action: z.enum(HELLO_GATE_ACTIONS),
  id: z.string().regex(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/),
  nonce: z.string().regex(/^[0-9a-f]{32}$/),
  summary: z.string().regex(/^[ -~]{1,200}$/),
  expires_in_s: z.number().int().min(1).max(3600),
  presence: z.literal(true),
});
export type PreparedHello = z.infer<typeof preparedHelloSchema>;

/** A challenge and the fixed summary Hello approves, through the signed settings route (no new route: no app rebuild). */
export function prepareHelloGate(action: HelloGateAction): Promise<PreparedHello> {
  return signedRequest("POST", "/api/agents/settings", preparedHelloSchema, {
    body: { hello_prepare: action },
  });
}

/** Settings → Agents data → wipe, with the user's Hello answer. Signed, and the backend verifies the collector's answer. */
export function wipeAgents(includeSalt: boolean, hello: HelloProof): Promise<WipeResult> {
  return signedRequest("POST", "/api/agents/wipe", wipeResultSchema, {
    body: { include_salt: includeSalt, hello },
    timeoutMs: WIPE_TIMEOUT_MS,
  });
}

/** A3b, one settings change: a project's label set (text) or cleared (null), (A3c) a project hidden from or shown again in
 * the Settings list, or the titles opt-in. Signed both ways; the
 * collector is the only writer of the file. Turning titles off purges every stored title, so it gets the wipe's timeout. */
export type SettingsChange =
  | { project_hash: string; label: string | null }
  | { project_hash: string; hidden: boolean }
  | { titles: boolean }
  /** B4: mark a run's turn end seen (it leaves "Your turn" until its next turn ends). */
  | { run_id: string; turn_ended_at: string }
  /** CS: show side sessions in "Your turn" (off: one whose parent session is live is left out, with its toasts). */
  | { side_sessions: boolean }
  /** HR: hide a run from the board (it comes back when it does anything new), or show it again. */
  | { run_id: string; hidden: boolean }
  /** 5.3 E2b item 7: Mark finished (an idle run moves to the Finished fold until its next turn starts), or undo it. */
  | { run_id: string; finished: boolean }
  /** 5.2 SN: snooze a row for 15 min or 1 h, or wake it now (core/agents/quiet.py, the one rules function). */
  | { snooze: string; minutes: 15 | 60 }
  | { wake: string }
  /** 5.2 FO: focus mode on (minutes null: until turned off) or off, and "hold everything". */
  | { focus: "on"; minutes: 30 | 60 | null }
  | { focus: "off" }
  | { focus_hold_all: boolean }
  /** 5.2 CM: pair the desk (the collector makes a new desk key, which ends any older one) or unpair it (the key is
   * removed). The key itself never reaches the app. 5.2 AS: either needs the user's Hello answer. */
  | { desk: "pair" | "unpair"; hello: HelloProof };

export function changeAgentsSettings(change: SettingsChange): Promise<SettingsResult> {
  return signedRequest("POST", "/api/agents/settings", settingsResultSchema, {
    body: change,
    timeoutMs: WIPE_TIMEOUT_MS,
  });
}

/* --- 5.2 RP: a desk reply (core/agents/desk_reply.py) --------------------------------------------------------------- */

/** A pending desk reply as the collector hands it to the app: the full text, the target's label and run (to find its
 * desktop id), and when it expires. The words never go into a URL or a log. */
export const deskReplySchema = z.object({
  id: z.string().max(64),
  // printable ASCII only, 1 to 120 (the desk's own contract: nothing invisible can ride behind the words shown)
  text: z.string().regex(/^[ -~]{1,120}$/),
  label: z.string().regex(/^[ -~]{0,120}$/),
  run_id: z.string().max(40),
  until: z.string().max(30),
  length: z.number().int().min(1).max(120),
});
export type DeskReply = z.infer<typeof deskReplySchema>;
export const DESK_REPLY_RESULTS = ["waiting", "opened", "cancelled", "changed", "gone"] as const;
export const deskReplyResultSchema = z.object({
  ok: z.literal(true),
  result: z.enum(DESK_REPLY_RESULTS),
  reply: deskReplySchema.nullable(),
});
export type DeskReplyResult = z.infer<typeof deskReplyResultSchema>;
export type DeskReplyAction = "view" | "open" | "cancel";

/** The app's side of a desk reply, through the signed settings route (no new route: no Tauri rebuild). `view` shows it,
 * `open` (the user's tap) re-checks the session and hands the text back once, `cancel` drops it. The tap is not a
 * security gate: the user's own paste and Enter in the Claude app is. */
export function deskReply(action: DeskReplyAction, id: string): Promise<DeskReplyResult> {
  return signedRequest("POST", "/api/agents/settings", deskReplyResultSchema, {
    body: { desk_reply: action, id },
  });
}

/* --- A7: the collector's start-at-logon switch ---------------------------------------------------------------------- */

/** Why a registered task no longer runs this checkout's collector (fixed labels from core/agents/autostart.py). */
export const AUTOSTART_PROBLEMS = [
  "disabled",
  "settings changed",
  "interpreter missing",
  "interpreter changed",
  "module missing",
  "working folder changed",
  "arguments changed",
  "no logon trigger",
  "runs elevated",
  "other user",
  "restart task missing",
  "restart task changed",
  "task not ours",
  "watchdog interval old", // 5.2 FX2 (the SF3 follow-up): served by its own label now
] as const;

export const autostartStatusSchema = z.object({
  state: z.enum(["off", "on", "stale", "error"]),
  registered: z.boolean().nullable(),
  current: z.boolean().nullable(),
  problems: z.array(z.enum(AUTOSTART_PROBLEMS)).max(AUTOSTART_PROBLEMS.length),
  collector: z.enum(["running", "not_running", "unverified"]),
  others: z.number().int().nonnegative(),
  others_stale: z.number().int().nonnegative(),
  in_worktree: z.boolean(),
  error: z.string().max(80).nullable(),
  name: z.string().regex(/^MissionControl-AgentsCollector-[0-9a-f]{12}$/),
});
export type AutostartStatus = z.infer<typeof autostartStatusSchema>;

// the answer carries ok: true beside the status; the status schema then drops it (zod strips unknown keys)
const autostartAnswerSchema = autostartStatusSchema
  .extend({ ok: z.literal(true) })
  .transform((answer) => autostartStatusSchema.parse(answer));

export const AUTOSTART_ACTIONS = ["enable", "disable", "repair", "start"] as const;
export type AutostartAction = (typeof AUTOSTART_ACTIONS)[number];

export const autostartResultSchema = z.object({
  ok: z.literal(true),
  action: z.enum(AUTOSTART_ACTIONS),
  changed: z.boolean(),
  note: z.string().max(80),
  status: autostartStatusSchema.nullable(),
});
export type AutostartResult = z.infer<typeof autostartResultSchema>;

/** The switch's status (the Task Scheduler is read on demand: Settings open, after an action). Signed both ways. */
export async function fetchAutostart(signal?: AbortSignal): Promise<AutostartStatus> {
  return signedRequest(
    "GET",
    "/api/agents/autostart",
    autostartAnswerSchema,
    signal === undefined ? {} : { signal },
  );
}

/** One action: the body is the action word only; server.py computes the command (never the webview). "start" waits for
 * the collector to answer, so it gets the wipe's timeout. 5.2 AS: "disable" carries the user's Hello answer (turning
 * it on, repair and start need none). */
export function changeAutostart(action: AutostartAction, hello?: HelloProof): Promise<AutostartResult> {
  return signedRequest("POST", "/api/agents/autostart", autostartResultSchema, {
    body: hello === undefined ? { action } : { action, hello },
    timeoutMs: WIPE_TIMEOUT_MS,
  });
}

export async function streamTicket(): Promise<string> {
  const body = await signedRequest("POST", "/api/agents/stream-ticket", ticketSchema, { body: {} });
  return body.ticket;
}

/* --- change notices ---------------------------------------------------------------------------------------------------- */

export interface NoticeSource {
  addEventListener(type: string, listener: (event: Event) => void): void;
  close(): void;
}
export type NoticeSourceConstructor = new (url: string) => NoticeSource;

export interface NoticeOptions {
  onNotice: () => void;
  EventSource?: NoticeSourceConstructor;
  getTicket?: () => Promise<string>;
  /** Wait before a new ticket after the connection failed (doubles up to 60 s; back to this once a connection opens). */
  retryMs?: number;
  /** HC-lag: a connection that brings nothing (no open, notice or ping) for this long is closed and opened again. */
  watchdogMs?: number;
  /** HC-lag: the diagnostics report, every `reportMs` while the notices run (default: POST /api/agents/diag). */
  report?: (report: DiagReport) => Promise<unknown>;
  reportMs?: number;
}

/** The server pings every 15 s on a quiet store (server.py `stream_heartbeat_s`): three missed pings is a dead line. */
export const NOTICE_WATCHDOG_MS = 45_000;
export const DIAG_REPORT_MS = 60_000;

const diagAnswerSchema = z.object({ ok: z.literal(true), logged: z.boolean() });

/** HC-lag: this interval's notice counters to backend.log (signed; counts only, api/agentsDiag.ts). */
export function postDiag(report: DiagReport): Promise<unknown> {
  return signedRequest("POST", "/api/agents/diag", diagAnswerSchema, { body: report });
}

/**
 * The agents change notices (`/api/agents/stream`): a single-use ticket from a signed POST, then an EventSource whose
 * `agents` events say only "something changed" (no data: the data is always read through the signed routes, so a forged
 * notice can cause a refetch, nothing else). On any error the connection is closed (the browser's own retry would reuse
 * the spent ticket) and a new ticket is fetched after `retryMs`, doubling up to 60 s. Returns a stop function.
 *
 * HC-lag: the server pings (`event: ping`) on a quiet store, so a connection silent for `watchdogMs` is frozen (an open
 * socket nothing arrives on: a proxy or scanner holding the bytes, a half-open line); it is closed and opened again with
 * a new ticket. A connection that opens sets the back-off to `retryMs` again. Everything is counted for the diagnostics.
 */
export function openAgentsNotices(options: NoticeOptions): () => void {
  // jsdom (and an old webview) has no EventSource: then there are no notices and the polls alone keep the data fresh.
  const Ctor = options.EventSource ?? (globalThis as { EventSource?: NoticeSourceConstructor }).EventSource;
  const getTicket = options.getTicket ?? streamTicket;
  const base = options.retryMs ?? 5000;
  const watchdogMs = options.watchdogMs ?? NOTICE_WATCHDOG_MS;
  let delay = base;
  let source: NoticeSource | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let watchdog: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;
  const isStopped = () => stopped;

  const retry = () => {
    if (stopped) return;
    timer = setTimeout(() => void open(), delay);
    delay = Math.min(delay * 2, 60_000);
  };
  const drop = (current: NoticeSource) => {
    clearTimeout(watchdog);
    current.close();
    source = null;
    setDiagState(3);
    retry();
  };
  const alive = (current: NoticeSource) => {
    clearTimeout(watchdog);
    watchdog = setTimeout(() => {
      if (source !== current) return;
      countDiag("watchdog");
      drop(current);
    }, watchdogMs);
  };
  const open = async () => {
    if (stopped || Ctor === undefined) return;
    let ticket: string;
    try {
      ticket = await getTicket();
    } catch {
      countDiag("ticket_failures");
      retry();
      return;
    }
    countDiag("tickets");
    if (isStopped()) return; // stopped while the ticket was on its way
    const current = new Ctor(`${apiBase()}/api/agents/stream?ticket=${ticket}`);
    source = current;
    setDiagState(0);
    alive(current);
    current.addEventListener("open", () => {
      if (source !== current) return;
      delay = base;
      countDiag("opens");
      setDiagState(1);
      alive(current);
    });
    current.addEventListener("ping", () => {
      if (source !== current) return;
      countDiag("pings");
      alive(current);
    });
    current.addEventListener("agents", () => {
      if (source !== current) return;
      delay = base;
      countDiag("notices");
      alive(current);
      options.onNotice();
    });
    current.addEventListener("error", () => {
      if (source !== current) return; // a connection already dropped (by the watchdog) retries no second time
      countDiag("errors");
      setDiagState(2);
      drop(current);
    });
  };
  const report = options.report ?? postDiag;
  const reportMs = options.reportMs ?? DIAG_REPORT_MS;
  let lastReport = Date.now();
  const reporter =
    Ctor === undefined
      ? undefined
      : setInterval(() => {
          const now = Date.now();
          const body = takeDiag(now - lastReport);
          lastReport = now;
          report(body).catch(() => undefined); // a lost report is only a missing log line
        }, reportMs);
  void open();
  return () => {
    stopped = true;
    clearTimeout(timer);
    clearTimeout(watchdog);
    clearInterval(reporter);
    source?.close();
    source = null;
    setDiagState(3);
  };
}

/* --- B7: the launcher (core/agents/launcher.py; server.py /api/agents/launches and /api/agents/launch/*) ------------- */

const uuid = z.string().regex(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
const hex64 = z.string().regex(/^[0-9a-f]{64}$/);
const commit = z.string().regex(/^[0-9a-f]{40}$/);
/** tool name (built-in) or "other" -> how many calls Claude denied (under -p, anything the template does not allow) */
const deniedMap = z.record(z.string().max(40), z.number().int().positive()).catch({});
export const LAUNCH_STATUSES = ["starting", "running", "stopping", "ended"] as const;
export const END_REASONS = ["completed", "stopped", "limit", "lost", "error"] as const;

/** B8a: a pipeline's steps, the reviewer agent's verdict (its own claim) and a fix round's result (also a claim). */
export const PIPELINE_STEPS = ["implementer", "second-reviewer", "fix-round", "stage-end-checks"] as const;
export const VERDICTS = ["pass", "changes", "fail", "missing", "invalid"] as const;
export const FIX_STATUSES = ["reported", "missing", "invalid"] as const;
const findingsSchema = z
  .object({
    high: z.number().int().min(0).max(999),
    medium: z.number().int().min(0).max(999),
    low: z.number().int().min(0).max(999),
  })
  .strict()
  .nullable()
  .catch(null);
const countSchema = z.number().int().min(0).max(999).nullable().catch(null);
export const nextStepSchema = z
  .object({ template_id: z.enum(["second-reviewer", "fix-round", "stage-end-checks"]), parent_launch: uuid })
  .strict()
  .nullable()
  .catch(null);
export type NextStep = z.infer<typeof nextStepSchema>;
/** The pipeline facts every launch item and the run detail carry (null outside a pipeline; an older backend: nulls). */
const pipelineFacts = {
  pipeline_id: uuid.nullable().default(null).catch(null),
  step: z.string().max(40).nullable().default(null).catch(null),
  parent_launch: uuid.nullable().default(null).catch(null),
  diff_base: commit.nullable().default(null).catch(null),
  snapshot_commit: commit.nullable().default(null).catch(null),
  verdict: z.enum(VERDICTS).nullable().default(null).catch(null),
  findings: findingsSchema.default(null),
  fix_status: z.enum(FIX_STATUSES).nullable().default(null).catch(null),
  fixed: countSchema.default(null),
  skipped: countSchema.default(null),
};

/** C2's restart words (schema.RESTART_WORD): what the restart helper wrote, as the next collector read it. */
export const RESTART_WORDS = [
  "ok",
  "still running",
  "task failed",
  "no health",
  "refused",
  "unreadable",
] as const;
export type RestartWord = (typeof RESTART_WORDS)[number];
/** api.C2_RESTART_STATES: starting (prepared, not handed yet), handed (the helper has it), done (a word came back), ended
 * (it ended without one: lost or error, as the launch's end reason says) */
export const RESTART_STATES = ["starting", "handed", "done", "ended"] as const;

/** C2u: a collector restart's facts (api.c2_restart_view: each field re-checked there, null when off; read the same way). */
export const restartFactsSchema = z.object({
  state: z.enum(RESTART_STATES).nullable().catch(null),
  word: z.enum(RESTART_WORDS).nullable().catch(null),
  seconds: z.number().int().min(0).max(3600).nullable().catch(null),
});
export type RestartFacts = z.infer<typeof restartFactsSchema>;
/** On a launch item and the run detail's launch: null for every launch but a restart (absent from a server before C2). */
const restartField = restartFactsSchema.nullish().catch(null);

export const launchItemSchema = z.object({
  launch_id: uuid,
  run_id: uuid,
  template_id: z.string().max(40).nullable(),
  template_version: hex64.nullable(),
  status: z.enum(LAUNCH_STATUSES),
  stop_by: z.enum(["user", "limit"]).nullable(),
  started_at: ts,
  ended_at: ts,
  elapsed_s: z.number().nonnegative(),
  wall_s: z.number().int().positive().nullable(),
  outcome: z.string().max(20).nullable(),
  end_reason: z.enum(END_REASONS).nullable(),
  repo: z.string().max(20).nullable(),
  repo_name: z.string().max(40).nullable(),
  base_commit: commit.nullable(),
  model: z.string().max(100).nullable(),
  permission_mode: z.string().max(20).nullable(),
  may_run_commands: z.boolean(),
  resumed_from_launch: uuid.nullable(),
  fix_round: z.number().int().nonnegative(),
  report_path: z.string().max(400).nullable(),
  report_exists: z.boolean().nullable(),
  num_turns: z.number().int().nonnegative().nullable(),
  cost_usd: z.number().nonnegative().nullable(),
  cost_basis: z.enum(["reported", "estimated", "unknown"]),
  cost_rate_per_hour: z.number().nonnegative().nullable(),
  denied: deniedMap,
  ...pipelineFacts,
  next: nextStepSchema.default(null),
  // B8b: a script launch's kind, checks verdict and commands (an agent launch and an older server: agent, nulls)
  kind: z.enum(["agent", "script"]).default("agent").catch("agent"),
  checks_passed: z.boolean().nullable().default(null).catch(null),
  commands: z
    .lazy(() => checkCommandsSchema)
    .default(null)
    .catch(null),
  restart: restartField, // C2: the collector restart's state and result (it can't be stopped)
  // 5.3 E2b item 4: a saved job's own limit (its commands' computed timeouts), read for the running row's "of …"; the
  // rest of the job facts are the jobs page's (agents/jobs/api.ts). Null for any other launch and an older server
  job: z
    .object({ limit_s: z.number().int().positive().max(86_400).nullish().catch(null) })
    .nullable()
    .default(null)
    .catch(null),
});
export type LaunchItem = z.infer<typeof launchItemSchema>;

export const launchSettingsSchema = z.object({
  status: z.enum(["defaults", "file", "invalid"]),
  max_runs: z.number().int().positive(),
  wall_s: z.number().int().positive(),
  cost_per_hour: z.number().positive(),
  template_ref: z.string().max(100).nullable(),
  repos: z
    .array(
      z.object({
        id: z.string().regex(PROJECT_HASH_RX),
        name: z.string().max(40).nullable(),
        path: z.string().max(260).nullable(),
      }),
    )
    .max(20),
  bounds: z.object({
    max_runs: z.tuple([z.number(), z.number()]),
    wall_s: z.tuple([z.number(), z.number()]),
    cost_per_hour: z.tuple([z.number(), z.number()]),
    repos: z.number(),
  }),
  /** B8c: the file's "allow launch requests" switch (off when absent; requests_on says whether Hello approved it) */
  requests: z.boolean().default(false),
  /** B8c second review L5: the last Hello approval still allows requests, so an "off" is not locked yet */
  requests_in_approval: z.boolean().default(false),
});
export type LaunchSettings = z.infer<typeof launchSettingsSchema>;

export const launchesSchema = z.object({
  store: z.enum(["ok", "absent"]),
  privacy: z.enum(["off", "semi", "full"]),
  generated_at: z.string().max(30),
  /** "down": the collector is not running, so nothing is enforced (the wall-clock limit included) until it is back */
  collector: z.enum(["ok", "down", "unverified", "no launcher"]),
  presence: z.boolean(),
  breakaway: z.enum(["not in a job", "silent", "allowed", "not allowed"]).nullable(),
  running: z.number().int().nonnegative(),
  settings: launchSettingsSchema,
  launches: z.array(launchItemSchema).max(50),
  /** B8a H1: the settings in force carry a valid Hello approval (null: unknown, the collector is down) */
  settings_approved: z.boolean().nullable().default(null),
  /** B8a H1: a launch was refused because of unapproved settings (a hand edit) */
  settings_alert: z.boolean().default(false),
  /** B8c: the open launch requests (an agent asked; nothing runs before a Hello approval), and whether requests are on */
  requests: z.lazy(() => launchRequestsSchema).default([]),
  requests_on: z.boolean().default(false),
});
export type Launches = z.infer<typeof launchesSchema>;

export const LAUNCHES_KEY = "agents-launches";
/** The launch dialog's options (templates at the ref, briefs). b9b F4: a settings change invalidates it. */
export const LAUNCH_OPTIONS_KEY = "agents-launch-options";

export function launchesPath(privacy: PrivacyLevel): string {
  return `/api/agents/launches?privacy=${privacy}`;
}

export function fetchLaunches(privacy: PrivacyLevel, signal?: AbortSignal): Promise<Launches> {
  return signedRequest("GET", launchesPath(privacy), launchesSchema, signal === undefined ? {} : { signal });
}

/** What prepare answers: nothing has started; `summary` is exactly what Hello is asked to approve. */
export const preparedSchema = z.object({
  ok: z.literal(true),
  launch_id: uuid,
  nonce: z.string().regex(/^[0-9a-f]{32}$/),
  summary: z.string().max(64_000), // up to 200 lines of 300 (one tool rule per line; B8a: and each safety rule)
  summary_sha256: hex64,
  expires_in_s: z.number().nullable(),
  may_run_commands: z.boolean(),
  presence: z.boolean(),
});
export type Prepared = z.infer<typeof preparedSchema>;

const launchActionSchema = z.object({
  ok: z.literal(true),
  launch_id: uuid.nullable(),
  status: z.enum(LAUNCH_STATUSES),
  run_id: uuid.nullable(),
});
export type LaunchAction = z.infer<typeof launchActionSchema>;

/** A launch request: ids and typed params only (never free text; the launcher validates every value again). */
export interface LaunchRequest {
  template_id: string;
  repo: string;
  /** B8b: absent for a script template (the stage-end checks run no model) */
  model?: string;
  params: Record<string, string | number>;
  base?: string;
  /** continue an ended launch of the same repo (`--resume`, its worktree); the launcher checks it */
  resume_from?: string;
  /** the privacy level the summary is built for (the repo path and the prompt's first lines only at "off") */
  privacy?: "off" | "semi" | "full";
  /** B8a M3: the launch this pipeline step follows (the launcher derives the pipeline, the step and the fix round) */
  parent_launch?: string;
}

const LAUNCH_TIMEOUT_MS = 35_000; // prepare runs git in the collector

export function prepareLaunch(request: LaunchRequest): Promise<Prepared> {
  return signedRequest("POST", "/api/agents/launch/prepare", preparedSchema, {
    body: request,
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

export function commitLaunch(launchId: string, nonce: string, signature: string): Promise<LaunchAction> {
  return signedRequest("POST", "/api/agents/launch/commit", launchActionSchema, {
    body: { launch_id: launchId, nonce, signature },
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

/** Stop needs no Hello: it only ever ends a run (the collector terminates the run's whole process tree). */
export function stopLaunch(launchId: string): Promise<LaunchAction> {
  return signedRequest("POST", "/api/agents/launch/stop", launchActionSchema, {
    body: { launch_id: launchId },
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

export type LaunchSettingsChange =
  | { limits: { max_runs: number; wall_s: number; cost_per_hour: number } }
  | { template_ref: string | null }
  | { repo_add: { path: string; name: string } }
  | { repo_rename: { id: string; name: string } }
  | { repo_remove: { id: string } }
  | { approve: "current" }
  | { requests: boolean }; // B8c: on needs Hello, off never does

export function changeLaunchSettings(change: LaunchSettingsChange): Promise<{ ok: true }> {
  return signedRequest("POST", "/api/agents/launch/settings", z.object({ ok: z.literal(true) }), {
    body: change,
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

/* --- B8a: the launch dialog's options, and settings changes approved with Windows Hello -------------------------------- */

export const launchTemplateSchema = z.object({
  id: z.string().regex(/^[a-z0-9][a-z0-9-]{0,39}$/),
  title: z.string().max(60),
  version: hex64,
  models: z.array(z.string().max(100)).max(8), // B8b: empty for a script template (no model)
  params: z.array(z.enum(["brief_path", "slot"])),
  step: z.enum(PIPELINE_STEPS).nullable(),
  may_run_commands: z.boolean(),
  kind: z.enum(["agent", "script"]).default("agent"), // B8b
});
export type LaunchTemplate = z.infer<typeof launchTemplateSchema>;

export const launchOptionsSchema = z.object({
  ok: z.literal(true),
  /** one malformed item is dropped, not the whole list (review L7) */
  templates: z
    .array(launchTemplateSchema.nullable().catch(null))
    .max(32)
    .transform((items) => items.filter((t): t is LaunchTemplate => t !== null)),
  /** brief NAMES under docs/briefs/ at the base commit; null unless privacy is off */
  briefs: z
    .array(z.string().max(200).nullable().catch(null))
    .max(500)
    .transform((items) => items.filter((b): b is string => b !== null))
    .nullable(),
  base_commit: commit.nullable(),
  template_commit: commit.nullable(),
  settings_approved: z.boolean(),
});
export type LaunchOptions = z.infer<typeof launchOptionsSchema>;

export function fetchLaunchOptions(repo: string, privacy: PrivacyLevel): Promise<LaunchOptions> {
  return signedRequest("POST", "/api/agents/launch/options", launchOptionsSchema, {
    body: { repo, privacy },
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

/** What a Hello-approved settings change prepares: the summary (old -> new) and the new approval's digest it binds. */
export const preparedSettingsSchema = z.object({
  ok: z.literal(true),
  change_id: uuid,
  nonce: z.string().regex(/^[0-9a-f]{32}$/),
  summary: z.string().max(64_000),
  doc_sha256: hex64,
  expires_in_s: z.number().nullable(),
  presence: z.boolean(),
});
export type PreparedSettings = z.infer<typeof preparedSettingsSchema>;

export function prepareSettingsChange(
  change: LaunchSettingsChange,
  privacy: PrivacyLevel,
): Promise<PreparedSettings> {
  return signedRequest("POST", "/api/agents/launch/settings/prepare", preparedSettingsSchema, {
    body: { change, privacy },
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

export function commitSettingsChange(
  changeId: string,
  nonce: string,
  signature: string,
): Promise<{ ok: true }> {
  return signedRequest("POST", "/api/agents/launch/settings/commit", z.object({ ok: z.literal(true) }), {
    body: { change_id: changeId, nonce, signature },
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

/* --- B8c: launch requests (an agent asks; the user reviews the normal summary and approves with Hello) ---------------- */

/** One open request as /api/agents/launches serves it. `claimed_session` is a CLAIM (any agent with the ingest token can
 * name any session); `claimed_run_id` is the board's run with that session id, if there is one. */
export const launchRequestSchema = z.object({
  request_id: uuid,
  template_id: z.string().regex(/^[a-z0-9][a-z0-9-]{0,39}$/),
  repo: z.string().regex(PROJECT_HASH_RX),
  repo_name: z.string().max(40).nullable(),
  /** the brief path, at privacy off only */
  brief: z.string().max(200).nullable(),
  slot: z.number().int().min(1).max(9).nullable(),
  model: z.string().max(100).nullable(),
  parent_launch: uuid.nullable(),
  claimed_session: uuid.nullable(),
  claimed_run_id: z.string().max(40).nullable(),
  created_at: ts,
  age_s: z.number().nonnegative(),
  expires_in_s: z.number().nonnegative(),
});
export type LaunchRequestItem = z.infer<typeof launchRequestSchema>;

/** At most 3 open; one malformed item is dropped, not the whole answer. */
export const launchRequestsSchema = z
  .array(launchRequestSchema.nullable().catch(null))
  .max(3)
  .transform((items) => items.filter((r): r is LaunchRequestItem => r !== null));

/** Prepare a request's launch: the launcher builds it from the request's STORED fields (Draft 2 H6); the body is
 * exactly the request id and the privacy level the summary is built for. */
export function prepareFromRequest(requestId: string, privacy: PrivacyLevel): Promise<Prepared> {
  return signedRequest("POST", "/api/agents/launch/prepare", preparedSchema, {
    body: { request_id: requestId, privacy },
    timeoutMs: LAUNCH_TIMEOUT_MS,
  });
}

/** Dismiss one request, or all of them (no Hello: a dismissal only takes something away). */
export function dismissRequests(
  which: { request_id: string } | { all: true },
): Promise<{ dismissed: number }> {
  return signedRequest(
    "POST",
    "/api/agents/launch/requests/dismiss",
    z.object({ ok: z.literal(true), dismissed: z.number().int().nonnegative() }),
    { body: which, timeoutMs: LAUNCH_TIMEOUT_MS },
  );
}

/** The run detail's launch facts (null: not an owned run). */
export const runLaunchSchema = z
  .object({
    launch_id: uuid,
    template_id: z.string().max(40).nullable(),
    template_version: hex64.nullable(),
    launched_at: ts,
    ended_at: ts,
    status: z.enum(["running", "stopping", "ended"]),
    stop_by: z.enum(["user", "limit"]).nullable(),
    outcome: z.string().max(20).nullable(),
    end_reason: z.enum(END_REASONS).nullable(),
    num_turns: z.number().int().nonnegative().nullable(),
    total_cost_usd: z.number().nonnegative().nullable(),
    duration_ms: z.number().int().nonnegative().nullable(),
    is_error: z.boolean().nullable(),
    subtype: z.string().max(40).nullable(),
    denied: deniedMap,
    report_path: z.string().max(400).nullable(),
    report_exists: z.boolean().nullable(),
    base_commit: commit.nullable(),
    permission_mode: z.string().max(20).nullable(),
    max_turns: z.number().int().positive().nullable(),
    may_run_commands: z.boolean(),
    resumed_from_launch: uuid.nullable(),
    fix_round: z.number().int().nonnegative(),
    brief_path: z.string().max(400).nullable(),
    slot: z.number().int().nullable(),
    ...pipelineFacts,
    // B8b: as on a launch item
    kind: z.enum(["agent", "script"]).default("agent").catch("agent"),
    checks_passed: z.boolean().nullable().default(null).catch(null),
    commands: z
      .lazy(() => checkCommandsSchema)
      .default(null)
      .catch(null),
    // C2: a restart's result, once job.result is in the store (state "done"); null before it and for every other launch
    restart: restartField,
  })
  .nullable()
  .catch(null);
export type RunLaunch = z.infer<typeof runLaunchSchema>;

/** "3 tool calls denied: Bash ×2, WebFetch" (empty when none). */
export function deniedText(denied: Record<string, number>): string {
  const entries = Object.entries(denied).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  const total = entries.reduce((sum, [, n]) => sum + n, 0);
  if (total === 0) return "";
  const parts = entries.map(([name, n]) => (n > 1 ? `${name} ×${String(n)}` : name));
  return `${String(total)} tool call${total === 1 ? "" : "s"} denied: ${parts.join(", ")}`;
}

/* --- B6a: one run's detail (core/agents/api.py run_detail; GET /api/agents/run?id=<run_id>&privacy=<level>) --------- */

/** A run id the detail route accepts (the store's UUID shape): anything else is never sent. */
export const RUN_ID_RX = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** The detail's query key head (refetched with the other agents queries: change notices, a wipe, a rename). */
export const AGENTS_RUN_KEY = "agents-run";

const count = z.number().int().nonnegative();
/** An enum word the server picked from a closed list (a permission source or decision): never free text. */
const word = z.string().regex(/^[a-z_]{1,40}$/);
const desktopId = z.string().max(60).nullable();
const namedFields = {
  project: z.string().max(60).nullable(),
  project_masked: z.boolean(),
  project_hash: projectHash,
  title,
  agent_type: agentType,
};

export const runDetailSchema = z.object({
  ...envelope,
  events_capped: z.boolean(),
  run: z.object({
    run_id: z.string().regex(RUN_ID_RX),
    kind,
    model: z.string().max(100).nullable(),
    ...namedFields,
    ...runClassFields,
    status: z.string().max(20),
    pill: z.enum(RUN_PILLS),
    waiting_for: z.string().max(40).nullable(),
    since: ts,
    seconds_in_status: z.number().nonnegative(),
    outcome: z.string().max(20),
    link: z.string().max(20).nullable(),
    parent_run_id: z.string().regex(RUN_ID_RX).nullable(),
    desktop_id: desktopId,
    stale: z.boolean(),
    last_active: ts,
    started: ts,
    background, // 5.2 BG: an idle run's open background work (absent from an older server: none)
    eta, // 5.2 ETA: when its background test run should finish (absent from an older server: none)
  }),
  transitions: z
    .array(
      z.object({
        at: ts,
        status: z.string().max(20),
        waiting_for: z.string().max(40).nullable(),
        seconds: z.number().nonnegative().nullable(),
      }),
    )
    .max(50),
  transitions_total: count,
  tools: z.array(z.object({ tool: z.string().max(40), calls: count, failed: count, denied: count })).max(50),
  tools_total: count,
  tool_calls: count,
  tool_calls_pruned: count,
  usage: usageTotalSchema,
  usage_since: z.string().max(30),
  children: z
    .array(
      z.object({
        run_id: z.string().max(40),
        kind,
        model: z.string().max(100).nullable(),
        ...namedFields,
        link: z.string().max(20).nullable(),
        status: z.string().max(20),
        pill: z.enum(RUN_PILLS),
        since: ts,
        desktop_id: desktopId,
        background, // 5.2 BG
      }),
    )
    .max(50),
  children_total: count,
  approvals: z.array(z.object({ source: word, decision: word, count, first: ts, last: ts })).max(50),
  launch: runLaunchSchema.optional(), // B7: an owned run's launch facts (absent from a server before B7)
  // B8b: the run's scores (newest last), their total, and the holdout uses per dataset version
  scores: z
    .lazy(() => scoresListSchema)
    .default([])
    .catch([]),
  scores_total: z.number().int().nonnegative().default(0).catch(0),
  holdout_counts: z
    .lazy(() => holdoutCountsSchema)
    .default([])
    .catch([]),
});
export type RunDetail = z.infer<typeof runDetailSchema>;

/** The signed path of one run's detail at a privacy level (both are part of the signature). */
export function runDetailPath(runId: string, privacy: PrivacyLevel): string {
  return `/api/agents/run?id=${runId}&privacy=${privacy}`;
}

/** One run's detail. An id that is not a run id is refused here, before anything is signed or sent. */
export function fetchRunDetail(
  runId: string,
  privacy: PrivacyLevel,
  signal?: AbortSignal,
): Promise<RunDetail> {
  if (!RUN_ID_RX.test(runId)) return Promise.reject(new ApiError(404, "no such run", "not found"));
  return signedRequest(
    "GET",
    runDetailPath(runId, privacy),
    runDetailSchema,
    signal === undefined ? {} : { signal },
  );
}

/* --- B6b: the run tree (core/agents/api.py b6b_tree; the `tree` field of /api/agents/live) ---------------------------- */

/** The edge kinds: a run's family (its tree parent), and a pipeline's order (the next step, a launcher resume). */
export const EDGE_KINDS = [
  "subagent",
  "side_session",
  "fork",
  "resume",
  "pipeline_next",
  "iteration",
] as const;
export type EdgeKind = (typeof EDGE_KINDS)[number];
/** A pipeline step as the launcher saw it end (finished, stopped by the user or the time limit, or an error). */
export const STEP_STATES = ["running", "finished", "stopped", "error"] as const;
export type StepState = (typeof STEP_STATES)[number];

const stepName = z
  .string()
  .regex(/^[a-z0-9][a-z0-9-]{0,39}$/)
  .nullable();

/** A node: exactly a live row's fields without `children`, plus the pipeline facts (the verdict is the agent's claim). */
export interface TreeNode extends Omit<AgentRun, "children"> {
  pipeline_id: string | null;
  step: string | null;
  fix_round: number | null;
  verdict: (typeof VERDICTS)[number] | null;
}

const treeNodeSchema = z.object({
  run_id: z.string().max(40),
  kind,
  model: z.string().max(100).nullable(),
  ...namedFields,
  ...runClassFields,
  status: z.string().max(20),
  pill: z.enum(RUN_PILLS),
  waiting_for: z.string().max(40).nullable(),
  since: ts,
  seconds_in_status: z.number().nonnegative(),
  tokens_today: z.number().int().nonnegative(),
  link: z.string().max(20).nullable(),
  desktop_id: desktopId,
  stale: z.boolean(),
  background,
  eta, // 5.2 ETA
  family, // 5.2 FE
  pipeline_id: uuid.nullable(),
  step: stepName,
  fix_round: z.number().int().min(0).max(100).nullable(),
  verdict: z.enum(VERDICTS).nullable(),
});

export const treeEdgeSchema = z.object({
  from: z.string().max(40),
  to: z.string().max(40),
  kind: z.enum(EDGE_KINDS),
});
export type TreeEdge = z.infer<typeof treeEdgeSchema>;

export const pipelineStepSchema = z.object({
  launch_id: uuid,
  /** null while the store knows no run for it: shown, never as a link (the detail would answer "not found") */
  run_id: z.string().regex(RUN_ID_RX).nullable(),
  step: stepName,
  fix_round: z.number().int().min(0).max(100),
  verdict: z.enum(VERDICTS).nullable(),
  state: z.enum(STEP_STATES),
  launched_at: ts,
  ended_at: ts,
  seconds: z.number().nonnegative().nullable(),
  /** B8b: a stage-end checks step's verdict (every check exited 0); null for any other step, or until it ended */
  checks_passed: z.boolean().nullable().default(null).catch(null),
});
export type PipelineStep = z.infer<typeof pipelineStepSchema>;

export const pipelineSchema = z.object({
  pipeline_id: uuid,
  /** the implementer's run (else the earliest step the store still knows), which heads the group */
  root: z.string().regex(RUN_ID_RX).nullable(),
  steps: z.array(pipelineStepSchema).max(50),
});
export type Pipeline = z.infer<typeof pipelineSchema>;

export const liveTreeSchema = z.object({
  nodes: z.array(treeNodeSchema).max(500),
  edges: z.array(treeEdgeSchema).max(2000),
  pipelines: z.array(pipelineSchema).max(100),
  cut: z.object({ left_out: count, cycles: count }),
});
export type LiveTree = z.infer<typeof liveTreeSchema>;

/* --- B1: the presence proof (Windows Hello; core/agents/presence.py) ------------------------------------------------- */

export const PRESENCE_FINGERPRINT_RX = /^[0-9a-f]{64}$/;
export const PRESENCE_NONCE_RX = /^[0-9a-f]{32}$/;
const fingerprintValue = z.string().regex(PRESENCE_FINGERPRINT_RX);
const presenceTs = z.string().max(30);

export const PRESENCE_ALERT_KINDS = ["enrolled", "changed", "removed"] as const;
export type PresenceAlertKind = (typeof PRESENCE_ALERT_KINDS)[number];
/** Why presence is off: the key file changed outside the dashboard, can't be read, or holds the demo key. */
export const PRESENCE_OFF_REASONS = ["changed", "unreadable", "demo_key"] as const;
export type PresenceOffReason = (typeof PRESENCE_OFF_REASONS)[number];

export const presenceAlertSchema = z.object({
  alert_id: z.string().regex(/^[0-9a-f-]{36}$/),
  kind: z.enum(PRESENCE_ALERT_KINDS),
  raised_at: presenceTs,
});
export type PresenceAlert = z.infer<typeof presenceAlertSchema>;

/** The collector's side: the enrolled key (its fingerprint even while off), why presence is off, and its alerts. */
export const presenceStateSchema = z.object({
  enrolled: z.boolean(),
  fingerprint: fingerprintValue.nullable(),
  enrolled_at: presenceTs.nullable(),
  tpm_backed: z.boolean().nullable(),
  off_reason: z.enum(PRESENCE_OFF_REASONS).nullable(),
  alerts: z.array(presenceAlertSchema).max(20),
});
export type PresenceState = z.infer<typeof presenceStateSchema>;

const presenceChallengeSchema = z.object({
  ok: z.literal(true),
  nonce: z.string().regex(PRESENCE_NONCE_RX),
  expires_in_s: z.number().int().min(1).max(3600),
});
const presenceEnrolledSchema = z.object({
  ok: z.literal(true),
  fingerprint: fingerprintValue,
  enrolled_at: presenceTs,
});
const presenceRemovedSchema = z.object({ ok: z.literal(true) });

export function fetchPresence(signal?: AbortSignal): Promise<PresenceState> {
  return signedRequest(
    "GET",
    "/api/agents/presence",
    presenceStateSchema,
    signal === undefined ? {} : { signal },
  );
}

/** A single-use challenge for enrolling with the current key (bind: the new key's fingerprint) or removing it (bind:
 * the current key's). */
export async function presenceChallenge(
  purpose: "mc-enrol-v1" | "mc-remove-v1",
  bind: string,
): Promise<string> {
  const answer = await signedRequest("POST", "/api/agents/presence/challenge", presenceChallengeSchema, {
    body: { purpose, bind },
  });
  return answer.nonce;
}

export interface PresenceEnrolment {
  public_key_spki_der_b64: string;
  tpm_backed: boolean | null;
  /** With a key already enrolled: a challenge and the CURRENT key's signature over `mc-enrol-v1 \0 nonce \0 new fp`. */
  nonce?: string;
  signature?: string;
}

export async function enrolPresence(body: PresenceEnrolment): Promise<string> {
  const answer = await signedRequest("POST", "/api/agents/presence/enrol", presenceEnrolledSchema, {
    body,
  });
  return answer.fingerprint;
}

export async function removePresence(nonce: string, signature: string): Promise<void> {
  await signedRequest("POST", "/api/agents/presence/remove", presenceRemovedSchema, {
    body: { nonce, signature },
  });
}

/* --- B8b: scores, script runs and the stage-end checks (core/agents/api.py's B8b block) ------------------------------- */

/** A launch's kind: an agent (a claude run) or a script (the stage-end checks: commands, no model). */
export const LAUNCH_KINDS = ["agent", "script"] as const;
export type LaunchKind = (typeof LAUNCH_KINDS)[number];
const metricName = z.string().regex(/^[a-z0-9_]{1,40}$/);
const label = z.string().regex(/^[A-Za-z0-9 _.-]{1,40}$/);
const datasetId = z.string().regex(/^[a-z0-9][a-z0-9_.-]{0,63}$/);
const datasetVersion = z.string().regex(/^[A-Za-z0-9_.-]{1,40}$/);

/** One score. `source` says who ran it: "dashboard" (the collector ran the commands; the counts are parsed from the run's
 * own output, and the code under test is agent-written) or "client" (an ingest script's own claim). */
export const scoreSchema = z.object({
  ts: ts,
  source: z.enum(["dashboard", "client"]),
  dataset_id: datasetId.nullable(), // null from semi up
  dataset_version: datasetVersion.nullable(),
  split: z.enum(["train", "dev", "test", "holdout"]).nullable(),
  metrics: z.record(metricName, z.number()),
  checks: z.record(metricName, z.boolean()),
  primary: metricName.nullable(),
  direction: z.enum(["higher", "lower"]).nullable(),
  slice: label.nullable(), // null from semi up
  artifact_path: z.string().max(200).nullable(), // null at full
  parsed_from: z.literal("run_output").nullable(),
});
export type Score = z.infer<typeof scoreSchema>;

export const holdoutCountSchema = z.object({
  dataset_id: datasetId.nullable(),
  dataset_version: datasetVersion.nullable(),
  holdout: z.number().int().nonnegative(),
});
export type HoldoutCount = z.infer<typeof holdoutCountSchema>;

/** One command of a stage-end checks launch: its symbolic name, exit code and counts (never a byte of its output). */
export const checkCommandSchema = z.object({
  index: z.number().int().min(0).max(15),
  name: z.string().regex(/^[a-z][a-z0-9_-]{0,31}$/),
  check: z.boolean(),
  /** the template's symbolic argv (`pnpm install --offline ...`): tool names and plain arguments, never a path */
  argv: z.array(z.string().max(80)).max(24).default([]),
  check_kind: z.enum(["pytest", "verify", "e2e"]).nullable(),
  exit_code: z.number().int().nullable(),
  timed_out: z.boolean(),
  skipped: z.boolean(),
  duration_ms: z.number().int().nonnegative().nullable(),
  counts: z.record(metricName, z.number().int().nonnegative()),
});
export type CheckCommand = z.infer<typeof checkCommandSchema>;

/** The commands list, one malformed item dropped (not the whole answer); null when the launch is no script. */
export const checkCommandsSchema = z
  .array(checkCommandSchema.nullable().catch(null))
  .max(16)
  .transform((items) => items.filter((c): c is CheckCommand => c !== null))
  .nullable();

/** The run detail's scores, one malformed score dropped. */
export const scoresListSchema = z
  .array(scoreSchema.nullable().catch(null))
  .max(50)
  .transform((items) => items.filter((s): s is Score => s !== null));
export const holdoutCountsSchema = z.array(holdoutCountSchema).max(100);

export const datasetSchema = z.object({
  dataset_id: datasetId.nullable(),
  dataset_version: datasetVersion.nullable(),
  scores: z.number().int().nonnegative(),
  holdout: z.number().int().nonnegative(),
  runs: z.number().int().nonnegative(),
  last: ts,
  sources: z.array(z.enum(["dashboard", "client"])).max(2),
});
export type Dataset = z.infer<typeof datasetSchema>;

export const datasetsSchema = z.object({
  store: z.enum(["ok", "absent"]),
  privacy: z.enum(["off", "semi", "full"]),
  generated_at: z.string().max(30),
  masked: z.boolean(),
  datasets: z.array(datasetSchema).max(100),
  datasets_total: z.number().int().nonnegative(),
});
export type Datasets = z.infer<typeof datasetsSchema>;

export function datasetsPath(privacy: PrivacyLevel): string {
  return `/api/agents/datasets?privacy=${privacy}`;
}

/** Every dataset the kept scores name, with its counts (ids only at privacy off). */
export function fetchDatasets(privacy: PrivacyLevel, signal?: AbortSignal): Promise<Datasets> {
  return signedRequest("GET", datasetsPath(privacy), datasetsSchema, signal === undefined ? {} : { signal });
}

/** "4 metrics · checks 2/3 pass" (the Scores fold's summary); the checks part only when a score carries checks. */
export function scoresSummary(scores: Score[]): string {
  const latest = scores.at(-1);
  if (latest === undefined) return "no scores";
  const metrics = Object.keys(latest.metrics).length;
  const checks = Object.values(latest.checks);
  const passed = checks.filter(Boolean).length;
  const head = `${String(metrics)} metric${metrics === 1 ? "" : "s"}`;
  return checks.length === 0 ? head : `${head} · checks ${String(passed)}/${String(checks.length)} pass`;
}
