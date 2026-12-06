import { http, type HttpHandler } from "msw";
import { signedJson, AGENTS_BASE } from "@/test/agents";
import raw from "./__fixtures__/loops.json";
import realistic from "./__fixtures__/realistic.json";
import {
  feedLineSchema,
  loopDetailSchema,
  loopRowSchema,
  type LoopDetail,
  type LoopOptions,
  type LoopPin,
  type LoopRow,
  type ABView,
  type Lineage,
  type LineageAppearance,
  type LineageEntry,
  type PreparedAB,
  type PreparedCard,
  type PreparedPromotion,
  type Promotion,
} from "./api";
import type { Prepared } from "@/api/agents";

/*
 * Test support for the loop UI: the fixtures tools/gen_loop_fixtures.py made with the real runner (parsed through the
 * same schemas the app uses, so a drift fails here first), and MSW handlers that answer the loop routes signed with the
 * demo key, like the other agents routes in tests.
 */

export type FixtureKey =
  | "setting-up"
  | "mid-loop"
  | "crash-streak"
  | "pending"
  | "superseded"
  | "approved"
  | "repeats" // RG
  | "plateau" // s5-loops-list: older ended calendar runs
  | "stopped-by-you"
  | "outer" // 5.2 D4: an arithmetic loop with free checks, advice and the rough band
  | "slices" // 5.2 D5: declared slices, a slice-guard turn-down, undeclared slices counted
  | "hygiene"; // 5.2 D6: fresh set needed, a re-export's segment and its carried looks

interface RawFile {
  loops: Record<string, { key: string; now: number; detail: unknown }>;
  list: unknown[];
}

const file = raw as unknown as RawFile;

export const FIXTURES: Record<FixtureKey, { detail: LoopDetail; now: number }> = Object.fromEntries(
  Object.values(file.loops).map((l) => [l.key, { detail: loopDetailSchema.parse(l.detail), now: l.now }]),
) as Record<FixtureKey, { detail: LoopDetail; now: number }>;

export const FIXTURE_ROWS: LoopRow[] = file.list.map((r) => loopRowSchema.parse(r));

/** The value, or a thrown error naming what was missing (tests use it instead of a non-null assertion). */
export function must<T>(value: T | null | undefined, what = "a value"): T {
  if (value === null || value === undefined) throw new Error(`expected ${what}`);
  return value;
}

export function fixture(key: FixtureKey): LoopDetail {
  return FIXTURES[key].detail;
}

/**
 * 5.2 LX3: the realistic loop the demo serves (tools/demo_loops.py realistic_detail): the approved fixture run with an
 * earlier run's lines after its own (two runs, setups, a decision between tries, a restart, the cost cap reached; shape
 * only). realistic.json is the demo's copy of the earlier lines (`--write-realistic`; a pytest checks it is current).
 */
export function realisticFixture(): LoopDetail {
  const base = fixture(realistic.key as FixtureKey);
  const earlier = realistic.earlier_feed.map((l) => feedLineSchema.parse(l));
  return { ...base, feed: [...base.feed, ...earlier] };
}

export function rowOf(key: FixtureKey): LoopRow {
  const id = fixture(key).run_id;
  const row = FIXTURE_ROWS.find((r) => r.run_id === id);
  if (row === undefined) throw new Error(`no row for ${key}`);
  return row;
}

export const REPO_CAL = "h:c0ffee00c0ffee01";
export const REPO_PIPE = "h:c0ffee00c0ffee02";
export const REPO_BROKEN = "h:c0ffee00c0ffee03";

export function optionsBody(overrides: Partial<LoopOptions> = {}): LoopOptions {
  return {
    ok: true,
    repos: [
      {
        id: REPO_CAL,
        name: "mc-loop-calendar",
        goal: "Schedules your day to match your calendar",
        noun_plural: "days",
        problem: null,
        approved: null,
      },
      {
        id: REPO_PIPE,
        name: "mc-loop-pipeline",
        goal: "Writes small dashboard steps that pass their hidden tests",
        noun_plural: "tasks",
        problem: null,
        approved: null,
      },
      {
        id: REPO_BROKEN,
        name: "notes",
        goal: null,
        noun_plural: null,
        problem: "No loop.json at the newest commit: this repo is not a loop.",
        approved: null,
      },
    ],
    bounds: {
      iterations: [1, 50],
      best_of: [1, 3],
      cost_cap_usd: [0.5, 200],
      plateau: [1, 20],
      repeats: [1, 3],
    },
    models: { proposer: ["sonnet", "opus", "haiku"], eval: ["haiku", "sonnet"] },
    loop_wall_s: 14_400,
    ...overrides,
  };
}

export const PIN_NEW = "1".repeat(40);
export const PIN_OLD = "2".repeat(40);

export function pinBody(overrides: Partial<LoopPin> = {}): LoopPin {
  return {
    ok: true,
    repo: REPO_CAL,
    commits: [
      { commit: PIN_NEW, age_s: 3_600, label: null, same_as_approved: null },
      { commit: PIN_OLD, age_s: 86_400 * 3, label: null, same_as_approved: null },
    ],
    commit: PIN_NEW,
    approved: null,
    start_default: "pin",
    last_pin: PIN_OLD,
    files: [
      { path: "immutable/eval.py", size: 8_412, author_date: "2026-11-21" },
      { path: "immutable/ics.py", size: 5_120, author_date: "2026-11-21" },
      { path: "immutable/model_call.py", size: 2_001, author_date: "2026-11-20" },
      { path: "loop.json", size: 612, author_date: "2026-11-20" },
    ],
    changed: ["immutable/eval.py"],
    loop: {
      goal: "Schedules your day to match your calendar",
      noun_plural: "days",
      runs_candidate_code: false,
      models: { proposer: "sonnet", eval: "haiku" },
      splits: { practice: 60, check: 30, unseen: 12 },
      direction: "max",
    },
    defaults: { iterations: 10, best_of: 1, cost_cap_usd: 8, plateau: 4, repeats: 1 },
    reruns: 3,
    // RG: haiku at $0.004 an item; no earlier run measured the headroom
    estimates: { propose: 0.3, practice: 0.24, check: 0.12, unseen: 0.048 },
    headroom: { low: 0.3, high: 0.7, share: null, state: null },
    headrooms: null,
    ...overrides,
  };
}

export const SETUP_LEAD =
  "First step: score the starting version (3 times in all on check days, to measure the noise); these cost model calls (about $0.45).";

/** A shortened stand-in for a loop launch's summary (the dialog shows it as served); the collector's full shape is
 * agents/summaryFixtures.ts LOOP_SUMMARY. */
export function preparedLoopBody(overrides: Partial<Prepared> = {}): Prepared {
  return {
    ok: true,
    launch_id: "6c0d7e8f-0000-4000-8000-0000000000c6",
    nonce: "ab".repeat(16),
    summary: [
      SETUP_LEAD,
      "Template: loop-run",
      "Repository: mc-loop-calendar",
      "Grader pin: 1111111111111111111111111111111111111111",
      "Grader changed since the last approved pin: 1 file (immutable/eval.py)",
      "Model: writer sonnet, grader haiku",
      "Limits: 10 tries, best of 1, cost cap $8.00, stop after 4 versions in a row are rejected by the rules, 4 h",
    ].join("\n"),
    summary_sha256: "0".repeat(64),
    expires_in_s: 300,
    may_run_commands: false,
    presence: true,
    ...overrides,
  };
}

export function preparedCardBody(overrides: Partial<PreparedCard> = {}): PreparedCard {
  return {
    ok: true,
    prepare_id: "7d0e8f9a-0000-4000-8000-0000000000c6",
    nonce: "cd".repeat(16),
    summary: "Change: make version 3 the active version of the loop\nRepository: mc-loop-calendar",
    summary_sha256: "0".repeat(64),
    expires_in_s: 300,
    presence: true,
    purpose: "mc-card-v1", // (5.2 FX2, D9 S-L1: required)
    ...overrides,
  };
}

/** 5.2 D3: version ids as lineage makes them (`<commit>:<harness tree hash>`) */
export const VERSION_A = `${"a".repeat(40)}:${"1".repeat(64)}`;
export const VERSION_B = `${"b".repeat(40)}:${"2".repeat(64)}`;
export const VERSION_C = `${"c".repeat(40)}:${"3".repeat(64)}`;

/** 5.2 D3: a promotion view: version 5 live, version 7 approved and waiting (shadow possible), version 3 once live. */
export function promotionBody(overrides: Partial<Promotion> = {}): Promotion {
  return {
    repo: REPO_CAL,
    readable: true,
    active: { id: VERSION_A, number: 5, commit: "a".repeat(40) },
    ref: "ok",
    blocked: null,
    shadow: null,
    candidates: [
      {
        id: VERSION_B,
        number: 7,
        commit: "b".repeat(40),
        state: "approved",
        question:
          "Version 7 is approved. A shadow test on 12 new days (about $0.10) checks it is no worse than version 5 first. Shadow test it first?",
        recommend: "shadow",
        shadow_possible: true,
        no_shadow: null,
        result: null,
      },
    ],
    reverts: [{ id: VERSION_C, number: 3, commit: "c".repeat(40) }],
    worn: null,
    ...overrides,
  };
}

export function preparedPromotionBody(overrides: Partial<PreparedPromotion> = {}): PreparedPromotion {
  return {
    ok: true,
    prepare_id: "8e1f9a0b-0000-4000-8000-0000000000d3",
    nonce: "ef".repeat(16),
    summary: [
      `Target: ${VERSION_B}`,
      `Active commit: ${"a".repeat(40)}`,
      "Change: make version 7 the live version of the loop (version 5 is live now)",
      "Repository: mc-loop-calendar",
    ].join("\n"),
    summary_sha256: "0".repeat(64),
    expires_in_s: 300,
    presence: true,
    purpose: "mc-golive-v1",
    action: "go_live",
    ...overrides,
  };
}

/** 5.2 D5: an A/B id, an A/B view (versions 5 and 7 to compare, one answer so far) and a prepared A/B */
export const AB_ID = "0123456789abcdef";

export function abBody(overrides: Partial<ABView> = {}): ABView {
  return {
    options: [
      { id: VERSION_B, number: 7, state: "approved" },
      { id: VERSION_A, number: 5, state: "active" },
    ],
    splits: ["dev", "holdout"],
    cost_cap_usd: 2,
    running: null,
    recorded_running: null,
    results: [
      {
        ab_id: "fedcba9876543210",
        a_number: 5,
        b_number: 7,
        split: "dev",
        items: 20,
        spent_usd: 0.16,
        looks: 2,
        verdict: "within_noise",
        words: "Version 7 is within the noise of version 5 (+0.010; the bar was 0.040)",
      },
    ],
    ...overrides,
  };
}

export function preparedABBody(overrides: Partial<PreparedAB> = {}): PreparedAB {
  return {
    ok: true,
    prepare_id: "9f2a0b1c-0000-4000-8000-0000000000d5",
    nonce: "ab".repeat(16),
    summary: [
      `Target: ${VERSION_B}`,
      `Active commit: ${"a".repeat(40)}`,
      `Against: ${VERSION_A}`,
      "Split: check items",
      "A/B: version 7 against version 5 (needs Windows Hello)",
      "Items: the same 20 check days for both, each version scored once; every scoring counts as a look",
    ].join("\n"),
    summary_sha256: "0".repeat(64),
    expires_in_s: 300,
    presence: true,
    purpose: "mc-ab-v1",
    ...overrides,
  };
}

/* --- 5.2 U1: tidy lineage builders (one rule per test). The realistic lineage is the demo's own answer: lineage.json -- */

/** A lineage version id from a small number and a run tag (`<commit>:<tree>`, both hex, distinct per pair). */
export function lineageId(n: number, run = "a"): string {
  const tag = (run.charCodeAt(0) % 16).toString(16);
  const hex = `${tag}${n.toString(16).padStart(7, "0")}`; // 8 hex: commit 40, tree 64
  return `${hex.repeat(5)}:${hex.repeat(8)}`;
}

export function appearance(over: Partial<LineageAppearance> = {}): LineageAppearance {
  return {
    run_id: "run-a",
    number: 1,
    status: "candidate",
    scores: { train: 0.6, dev: 0.6, holdout: null },
    proposed_at: 1_763_600_000,
    ...over,
  };
}

/** One entry: number n of run "run-a" by default; `parent` a number (its id in the same run tag) or an id or null. */
export function entry(
  n: number,
  over: Partial<Omit<LineageEntry, "parent_id">> & { parent?: number | string | null; run?: string } = {},
): LineageEntry {
  const { parent = null, run = "a", ...rest } = over;
  const appearances = rest.appearances ?? [appearance({ number: n, run_id: `run-${run}` })];
  return {
    id: lineageId(n, run),
    number: n,
    numbers: [...new Set(appearances.map((a) => a.number))].sort((x, y) => x - y),
    parent_id: typeof parent === "number" ? lineageId(parent, run) : parent,
    state: "candidate",
    decision: null,
    was_active: false,
    edit: { files: 1, added: 3, removed: 1 },
    appearances,
    appearances_total: appearances.length,
    ...rest,
  };
}

export function lineageBody(entries: LineageEntry[], over: Partial<Lineage> = {}): Lineage {
  return {
    ok: true,
    repo: REPO_CAL,
    readable: true,
    history_incomplete: false,
    entries,
    active: entries.find((e) => e.state === "active")?.id ?? null,
    archived_count: 0,
    total_entries: entries.length,
    truncated: 0,
    ...over,
  };
}

export interface LoopAnswers {
  rows?: LoopRow[];
  details?: LoopDetail[];
  options?: LoopOptions;
  pin?: (body: Record<string, unknown>) => LoopPin | Promise<LoopPin>;
  preparedLoop?: Prepared;
  preparedCard?: PreparedCard;
  preparedPromotion?: PreparedPromotion | ((body: Record<string, unknown>) => PreparedPromotion);
  preparedAB?: PreparedAB;
  /** 5.2 U1: the lineage answer (default: an empty history for the asked repo) */
  lineage?: Lineage | ((body: Record<string, unknown>) => Lineage);
  /** 5.2 U1: called with each lineage request's body (kept out of onPost: it is a read every loop page makes) */
  onLineage?: (body: Record<string, unknown>) => void;
  /** called with each POST body, keyed by its route's last part ("stop", "card/prepare", ...) */
  onPost?: (route: string, body: Record<string, unknown>) => void;
  /** an error answer for a POST route */
  fail?: Record<string, { status: number; message: string; error: string }>;
}

/** Signed handlers for every loop route (an empty list by default: the shell's other tests see no loops). */
export function loopsHandlers(answers: LoopAnswers = {}): HttpHandler[] {
  const rows = answers.rows ?? [];
  const details = answers.details ?? [];
  const post = (route: string, answer: (body: Record<string, unknown>) => unknown) =>
    http.post(`${AGENTS_BASE}/api/agents/loops/${route}`, async ({ request }) => {
      const body = (await request.clone().json()) as Record<string, unknown>;
      answers.onPost?.(route, body);
      const fail = answers.fail?.[route];
      if (fail !== undefined)
        return signedJson(request, { detail: { message: fail.message, error: fail.error } }, fail.status);
      return signedJson(request, await answer(body));
    });
  return [
    http.get(`${AGENTS_BASE}/api/agents/loops`, ({ request }) => signedJson(request, { loops: rows })),
    post("options", () => answers.options ?? optionsBody()),
    post("pin", (body) => (answers.pin === undefined ? pinBody() : answers.pin(body))),
    post("prepare", () => answers.preparedLoop ?? preparedLoopBody()),
    post("commit", () => ({ ok: true, run_id: "new-loop-run", status: "starting" })),
    post("card/prepare", () => answers.preparedCard ?? preparedCardBody()),
    post("card/commit", () => ({ ok: true })),
    post("stop", () => ({ ok: true, status: "stopping" })),
    post("promote/prepare", (body) =>
      typeof answers.preparedPromotion === "function"
        ? answers.preparedPromotion(body)
        : (answers.preparedPromotion ?? preparedPromotionBody()),
    ),
    post("promote/commit", () => ({
      ok: true,
      action: "go_live",
      target: VERSION_B,
      active: VERSION_B,
      ref: "ok",
    })),
    post("shadow/stop", () => ({ ok: true, repo: REPO_CAL, status: "ended_early" })),
    post("next-action", (body) => ({ ok: true, ...body })), // 5.2 D4
    post("ab/prepare", () => answers.preparedAB ?? preparedABBody()), // 5.2 D5
    post("ab/commit", () => ({ ok: true, repo: REPO_CAL, status: "running", ab_id: AB_ID })),
    post("ab/stop", () => ({ ok: true, repo: REPO_CAL, status: "ended_early" })),
    // 5.2 U1: the lineage read. Not reported through onPost (every loop page now reads it, and the tests that list a
    // page's POSTs list its actions); onLineage sees its bodies instead
    http.post(`${AGENTS_BASE}/api/agents/loops/lineage`, async ({ request }) => {
      const body = (await request.clone().json()) as Record<string, unknown>;
      answers.onLineage?.(body);
      const fail = answers.fail?.["lineage"];
      if (fail !== undefined)
        return signedJson(request, { detail: { message: fail.message, error: fail.error } }, fail.status);
      const repo = typeof body["repo"] === "string" ? body["repo"] : REPO_CAL;
      return signedJson(
        request,
        typeof answers.lineage === "function"
          ? answers.lineage(body)
          : (answers.lineage ?? lineageBody([], { repo })),
      );
    }),
    http.get(`${AGENTS_BASE}/api/agents/loops/:id`, ({ request, params }) => {
      const found = details.find((d) => d.run_id === params["id"]);
      return found === undefined
        ? signedJson(request, { detail: { message: "no such loop", error: "not found" } }, 404)
        : signedJson(request, found);
    }),
  ];
}
