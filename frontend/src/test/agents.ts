import { fireEvent } from "@testing-library/react";
import { http, HttpResponse, type HttpHandler } from "msw";
import type {
  AgentRun,
  Alert,
  AgentsAttention,
  AgentsHealth,
  AgentsLive,
  AgentsProjects,
  AgentsUsage,
  AttentionItem,
  AutostartStatus,
  LaunchItem,
  LaunchRequestItem,
  Launches,
  PresenceState,
  RunDetail,
  StuckItem,
  TreeNode,
  UsageTotal,
  YourTurnItem,
} from "@/api/agents";
import { DEMO_KEY_HEX, nonceOf, sha256Hex, toHex } from "@/api/agentsSigner";

/**
 * The agents API as unit tests see it: MSW handlers that answer like `server.py` does, with an `X-MC-Auth-Response`
 * proof made with the demo key (the key the browser-side signer uses), so the signed fetch path runs for real. The
 * default handlers (`server.ts`) answer an empty store with the collector running; a test that needs data calls
 * `server.use(...agentsHandlers({ ... }))`.
 */

export const AGENTS_BASE = "http://127.0.0.1:8000";
const GENERATED = "2026-11-16T12:00:00+00:00";
const encoder = new TextEncoder();

let keyPromise: Promise<CryptoKey> | undefined;
function key(): Promise<CryptoKey> {
  const bytes = new Uint8Array(DEMO_KEY_HEX.length / 2);
  for (let i = 0; i < bytes.length; i += 1)
    bytes[i] = Number.parseInt(DEMO_KEY_HEX.slice(i * 2, i * 2 + 2), 16);
  keyPromise ??= crypto.subtle.importKey("raw", bytes, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return keyPromise;
}

/** The server's proof for an answer to the request with `nonce` (channel §3.4). */
export async function proofFor(nonce: string, status: number, body: string): Promise<string> {
  const text = ["mc-api-resp-v1", nonce, String(status), await sha256Hex(body)].join("\0");
  return toHex(await crypto.subtle.sign("HMAC", await key(), encoder.encode(text)));
}

export type Tamper = "none" | "no-proof" | "wrong-proof" | "body-changed";

/** A signed JSON answer to `request` (or a deliberately broken one, for the verification tests). */
export async function signedJson(request: Request, body: unknown, status = 200, tamper: Tamper = "none") {
  const text = JSON.stringify(body);
  const nonce = nonceOf(request.headers.get("X-MC-Auth") ?? "") ?? "0".repeat(32);
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (tamper !== "no-proof") {
    const proof = await proofFor(nonce, status, text);
    headers["X-MC-Auth-Response"] =
      tamper === "wrong-proof" ? proof.replace(/^./, (c) => (c === "0" ? "1" : "0")) : proof;
  }
  return new HttpResponse(tamper === "body-changed" ? text.replace("}", " }") : text, { status, headers });
}

const envelope = { store: "ok" as const, partial: false, privacy: "off" as const, generated_at: GENERATED };
/** wi-m: the live, attention and usage answers' warm-up state (a caught-up server). */
const ready = { warmup: "ready" as const };

export function run(overrides: Partial<AgentRun> = {}): AgentRun {
  return {
    run_id: "r-main",
    kind: "claude-code",
    model: "claude-opus-4-6",
    project: "Orion",
    project_masked: false,
    project_hash: "h:a1b2c3d4e5f60001",
    title: null,
    run_class: null,
    assumed_model: null,
    assumed_basis: null,
    status: "working",
    pill: "working",
    waiting_for: null,
    since: GENERATED,
    seconds_in_status: 75,
    tokens_today: 12_300,
    link: null,
    desktop_id: null,
    stale: false,
    children: [],
    ...overrides,
  };
}

/** A live answer for `runs` (the board) and `older` (the stale runs behind the "older idle" line). */
export function liveBody(
  runs: AgentRun[] = [],
  overrides: Partial<AgentsLive> = {},
  older: AgentRun[] = [],
): AgentsLive {
  const all: AgentRun[] = [];
  const walk = (r: AgentRun) => {
    all.push(r);
    r.children.forEach(walk);
  };
  runs.forEach(walk);
  const count = (pill: AgentRun["pill"]) => all.filter((r) => r.pill === pill && !r.stale).length;
  return {
    ...envelope,
    ...ready,
    counts: {
      working: count("working"),
      waiting: count("waiting"),
      idle: count("idle"),
      older_idle: older.length,
    },
    groups: runs.map((r) => ({ root_run_id: r.run_id, runs: [r] })),
    older,
    stale_after_s: 21_600,
    hidden: [], // HR: no hidden runs
    hidden_total: 0,
    finished: [], // 5.2 SY: no done sessions
    finished_total: 0,
    ...overrides,
  };
}

export function attentionItem(overrides: Partial<AttentionItem> = {}): AttentionItem {
  return {
    run_id: "r-wait",
    group_key: "r-wait",
    reason: "waiting_approval",
    waiting_for: "approval",
    since: GENERATED,
    seconds: 300,
    kind: "claude-code",
    model: "claude-sonnet-4-5",
    project: "Vega",
    project_masked: false,
    project_hash: "h:b2c3d4e5f6a70002",
    title: null,
    run_class: null,
    assumed_model: null,
    assumed_basis: null,
    desktop_id: null,
    transitions: [],
    ...overrides,
  };
}

/** A4: an open alert for `item`'s run, named as the item is (the server derives both from the same row). */
export function alertFor(item: AttentionItem, overrides: Partial<Alert> = {}): Alert {
  const kinds = { waiting_approval: "approval", waiting_input: "input", failed: "failed" } as const;
  return {
    alert_id: `a-${item.run_id}`,
    run_id: item.run_id,
    kind: kinds[item.reason],
    raised_at: item.since,
    project: item.project,
    actions: [],
    ...overrides,
  };
}

/** An attention answer for `items`, with one open alert per item unless `overrides.alerts` says otherwise. */
export function attentionBody(
  items: AttentionItem[] = [],
  overrides: Partial<AgentsAttention> = {},
): AgentsAttention {
  return {
    ...envelope,
    ...ready,
    count: items.length,
    items,
    your_turn: [],
    stuck: [],
    alerts: items.map((item) => alertFor(item)),
    snoozed: [], // 5.2 SN/FO: nothing snoozed, focus off
    hold: null,
    hold_all: false,
    woke: [],
    desk: { paired: false, recent: [], open: null, reply: null }, // 5.2 CM: not paired (5.2 RP: no reply waiting)
    ...overrides,
  };
}

/* --- B4: "your turn" and stuck rows ----------------------------------------------------------------------------------- */

export function yourTurnItem(overrides: Partial<YourTurnItem> = {}): YourTurnItem {
  const runId = overrides.run_id ?? "r-done";
  const endedAt = overrides.ended_at ?? "2026-11-16T11:55:00.000Z";
  return {
    run_id: runId,
    group_key: runId,
    kind: "claude-code",
    model: "claude-opus-4-6",
    project: "Lyra",
    project_masked: false,
    project_hash: "h:c3d4e5f6a7b80003",
    title: null,
    run_class: null,
    assumed_model: null,
    assumed_basis: null,
    desktop_id: null,
    ended_at: endedAt,
    seconds: 300,
    approximate: false,
    work_ended_at: null, // 5.2 BW
    work_label: null,
    actions: [{ id: "mark-seen", run_id: runId, turn_ended_at: endedAt }],
    ...overrides,
  };
}

export function stuckItem(overrides: Partial<StuckItem> = {}): StuckItem {
  const runId = overrides.run_id ?? "r-stuck";
  return {
    run_id: runId,
    group_key: runId,
    kind: "claude-code",
    model: "claude-sonnet-4-5",
    project: "Orion",
    project_masked: false,
    project_hash: "h:a1b2c3d4e5f60001",
    title: null,
    run_class: null,
    assumed_model: null,
    assumed_basis: null,
    desktop_id: null,
    rule: "no_activity",
    since: "2026-11-16T11:48:00.000Z",
    seconds: 720,
    count: 720,
    tool: null,
    actions: [],
    ...overrides,
  };
}

/** B4: an attention answer with "your turn" and stuck rows too, each with its alert, and the server's count (B4
 * defaults: needs you plus stuck; "your turn" rows are not counted). */
export function b4AttentionBody(
  items: AttentionItem[],
  turns: YourTurnItem[],
  stuck: StuckItem[],
): AgentsAttention {
  return attentionBody(items, {
    count: items.length + stuck.length,
    your_turn: turns,
    stuck,
    alerts: [
      ...items.map((item) => alertFor(item)),
      ...turns.map((t) => ({
        alert_id: `f-${t.run_id}`,
        run_id: t.run_id,
        kind: "finished" as const,
        raised_at: t.ended_at,
        project: t.project,
        actions: t.actions,
      })),
      ...stuck.map((s) => ({
        alert_id: `s-${s.run_id}`,
        run_id: s.run_id,
        kind: "stuck" as const,
        raised_at: s.since,
        project: s.project,
        actions: s.actions,
      })),
    ],
  });
}

export function total(tokens: number, cost: Partial<UsageTotal["cost"]> = {}): UsageTotal {
  return {
    input: tokens,
    output: 0,
    cache_read: 0,
    cache_write: 0,
    total: tokens,
    requests: 1,
    cost: {
      usd: null,
      complete: false,
      basis: "unknown",
      label: null,
      note: null,
      priced_requests: 0,
      requests: 1,
      masked: false,
      ...cost,
    },
  };
}

export function usageBody(kinds: Record<string, [UsageTotal, UsageTotal, UsageTotal]> = {}): AgentsUsage {
  const window = (index: 0 | 1 | 2) => ({
    since: GENERATED,
    kinds: Object.fromEntries(Object.entries(kinds).map(([k, totals]) => [k, totals[index]])),
    models: {},
  });
  return {
    ...envelope,
    ...ready,
    windows: { today: window(0), week: window(1), five_hours: window(2) },
    plan_limit: null,
  };
}

/** A7: the start-at-logon switch, off, the collector running (the default). */
export function autostartBody(overrides: Partial<AutostartStatus> = {}): AutostartStatus {
  return {
    state: "off",
    registered: false,
    current: null,
    problems: [],
    collector: "running",
    others: 0,
    others_stale: 0,
    in_worktree: false,
    error: null,
    name: "MissionControl-Agents" + "Collector-0123456789ab",
    ...overrides,
  };
}

export function healthBody(overrides: Partial<AgentsHealth> = {}): AgentsHealth {
  return {
    generated_at: GENERATED,
    collector: "running",
    collector_detail: null,
    store: { present: true, events: 1234, max_seq: 1234, bytes: 2_621_440, partial: false },
    cost_note: "Costs are estimates from list prices, not bills.",
    ...overrides,
  };
}

export function projectsBody(
  projects: AgentsProjects["projects"] = [],
  overrides: Partial<AgentsProjects> = {},
): AgentsProjects {
  return {
    ...envelope,
    masked: false,
    titles: false,
    side_sessions: false,
    projects,
    total: projects.length,
    ...overrides,
  };
}

export function projectItem(
  overrides: Partial<AgentsProjects["projects"][number]> = {},
): AgentsProjects["projects"][number] {
  return {
    project_hash: "h:a1b2c3d4e5f60001",
    label: "Orion",
    name: "Orion",
    last_seen: GENERATED,
    runs: 3,
    kinds: ["claude-code"],
    hidden: false,
    suggestion: null,
    ...overrides,
  };
}

/** B1: the collector's presence state: nothing enrolled, presence on (the default). */
export function presenceBody(overrides: Partial<PresenceState> = {}): PresenceState {
  return {
    enrolled: false,
    fingerprint: null,
    enrolled_at: null,
    tpm_backed: null,
    off_reason: null,
    alerts: [],
    ...overrides,
  };
}

export interface AgentsAnswers {
  live?: AgentsLive;
  projects?: AgentsProjects;
  attention?: AgentsAttention;
  usage?: AgentsUsage;
  health?: AgentsHealth;
  autostart?: AutostartStatus; // A7
  launches?: Launches; // B7
  presence?: PresenceState; // B1
  tamper?: Tamper;
}

/** Signed handlers for the four read routes (and the stream ticket), answering `answers` or an empty store. */
export function agentsHandlers(answers: AgentsAnswers = {}): HttpHandler[] {
  const tamper = answers.tamper ?? "none";
  const route = (path: string, body: () => unknown) =>
    http.get(`${AGENTS_BASE}/api/agents/${path}`, ({ request }) => signedJson(request, body(), 200, tamper));
  return [
    route("live", () => answers.live ?? liveBody()),
    route("attention", () => answers.attention ?? attentionBody()),
    route("usage", () => answers.usage ?? usageBody()),
    route("health", () => answers.health ?? healthBody()),
    route("projects", () => answers.projects ?? projectsBody()),
    route("autostart", () => ({ ok: true, ...(answers.autostart ?? autostartBody()) })), // A7
    route("launches", () => answers.launches ?? launchesBody()), // B7
    route("presence", () => answers.presence ?? presenceBody()), // B1
    http.post(`${AGENTS_BASE}/api/agents/stream-ticket`, ({ request }) =>
      signedJson(request, { ticket: "a".repeat(32), expires_in_s: 30, path: "/api/agents/stream" }),
    ),
    // HC-lag: the notices' counters, posted once a minute while the notices run
    http.post(`${AGENTS_BASE}/api/agents/diag`, ({ request }) =>
      signedJson(request, { ok: true, logged: true }),
    ),
  ];
}

/* --- B6a: the run detail ------------------------------------------------------------------------------------------- */

export const DETAIL_RUN_ID = "0a1b2c3d-0000-4000-8000-000000000001";
export const DETAIL_DESKTOP_ID = "local_0a1b2c3d-0000-4000-8000-000000000001";

/** One run's detail as server.py serves it at privacy off (override any part). */
export function runDetailBody(
  overrides: Partial<Omit<RunDetail, "run">> & { run?: Partial<RunDetail["run"]> } = {},
): RunDetail {
  const { run: runOverrides, ...rest } = overrides;
  return {
    ...envelope,
    events_capped: false,
    scores: [], // B8b
    scores_total: 0,
    holdout_counts: [],
    run: {
      run_id: DETAIL_RUN_ID,
      kind: "claude-code",
      model: "claude-opus-4-6",
      project: "Orion",
      project_masked: false,
      project_hash: "h:a1b2c3d4e5f60001",
      title: null,
      run_class: null,
      assumed_model: null,
      assumed_basis: null,
      status: "working",
      pill: "working",
      waiting_for: null,
      since: "2026-11-16T11:48:00.000Z",
      seconds_in_status: 720,
      outcome: "unknown",
      link: null,
      parent_run_id: null,
      desktop_id: DETAIL_DESKTOP_ID,
      stale: false,
      last_active: "2026-11-16T11:59:00.000Z",
      started: "2026-11-16T10:00:00.000Z",
      ...runOverrides,
    },
    transitions: [
      { at: "2026-11-16T10:30:00.000Z", status: "working", waiting_for: null, seconds: 1200 },
      {
        at: "2026-11-16T10:50:00.000Z",
        status: "waiting_approval",
        waiting_for: "permission prompt",
        seconds: 120,
      },
      { at: "2026-11-16T11:48:00.000Z", status: "working", waiting_for: null, seconds: 720 },
    ],
    transitions_total: 3,
    tools: [
      { tool: "Read", calls: 6, failed: 0, denied: 0 },
      { tool: "Bash", calls: 4, failed: 2, denied: 1 },
      { tool: "h:7e57ab1e00c0ffee", calls: 2, failed: 0, denied: 0 },
    ],
    tools_total: 3,
    tool_calls: 12,
    tool_calls_pruned: 0,
    usage: total(73_100, {
      usd: 1.25,
      complete: true,
      basis: "estimated:v1",
      label: "estimate (subscription)",
    }),
    usage_since: "2026-11-08T12:00:00.000Z",
    children: [
      {
        run_id: "0a1b2c3d-0000-4000-8000-000000000002",
        kind: "claude-code",
        model: "claude-haiku-4-5",
        project: "Orion",
        project_masked: false,
        project_hash: "h:a1b2c3d4e5f60001",
        title: null,
        link: "subagent",
        status: "working",
        pill: "working",
        since: "2026-11-16T11:51:00.000Z",
        desktop_id: null,
      },
    ],
    children_total: 1,
    approvals: [
      {
        source: "classifier",
        decision: "allow",
        count: 3,
        first: "2026-11-16T10:40:00.000Z",
        last: "2026-11-16T11:10:00.000Z",
      },
      {
        source: "user",
        decision: "deny",
        count: 1,
        first: "2026-11-16T11:00:00.000Z",
        last: "2026-11-16T11:00:00.000Z",
      },
    ],
    ...rest,
  };
}

/** The detail route: `answer(runId, privacy)` gives the body, or null for the signed "not found". Every request is
 * recorded in `seen` (the exact signed path), so a test can check what was asked. */
export function runDetailHandler(
  answer: (runId: string, privacy: string) => RunDetail | null,
  seen: string[] = [],
): HttpHandler {
  return http.get(`${AGENTS_BASE}/api/agents/run`, ({ request }) => {
    const url = new URL(request.url);
    seen.push(`${url.pathname}${url.search}`);
    const body = answer(url.searchParams.get("id") ?? "", url.searchParams.get("privacy") ?? "");
    return body === null
      ? signedJson(request, { detail: { message: "no such run", error: "not found" } }, 404)
      : signedJson(request, body);
  });
}

/* --- B7: the launched runs ----------------------------------------------------------------------------------------- */

export const LAUNCH_ID = "1b2c3d4e-0000-4000-8000-0000000000a1";
export const LAUNCH_REPO = "h:7a6b5c4d3e2f1a0b";

/** B8a: the pipeline facts of a launch outside any pipeline (every one null). */
export const NO_PIPELINE = {
  pipeline_id: null,
  step: null,
  parent_launch: null,
  diff_base: null,
  snapshot_commit: null,
  verdict: null,
  findings: null,
  fix_status: null,
  fixed: null,
  skipped: null,
  // B8b: and an agent launch's script facts (no checks, no commands)
  kind: "agent",
  checks_passed: null,
  commands: null,
} as const;

/** One launched run as /api/agents/launches serves it (running, at privacy off). */
export function launchItem(overrides: Partial<LaunchItem> = {}): LaunchItem {
  return {
    launch_id: LAUNCH_ID,
    run_id: DETAIL_RUN_ID,
    template_id: "smoke",
    template_version: "a".repeat(64),
    status: "running",
    stop_by: null,
    started_at: "2026-11-16T11:50:00.000Z",
    ended_at: null,
    elapsed_s: 600,
    wall_s: 7200,
    outcome: null,
    end_reason: null,
    repo: LAUNCH_REPO,
    repo_name: "Orion",
    base_commit: "b".repeat(40),
    model: "haiku",
    permission_mode: "acceptEdits",
    may_run_commands: false,
    resumed_from_launch: null,
    fix_round: 0,
    report_path: "mc-smoke-1b2c3d4e.txt",
    report_exists: null,
    num_turns: null,
    cost_usd: 0.42,
    cost_basis: "estimated",
    cost_rate_per_hour: 2.5,
    denied: {},
    ...NO_PIPELINE,
    next: null,
    job: null, // 5.3 E2b item 4: no saved job's own limit (the launch cap applies)
    ...overrides,
  };
}

/** The launches answer: no launches and no repos by default (the Agents page then hides its Launched section). */
export function launchesBody(
  overrides: Omit<Partial<Launches>, "settings"> & { settings?: Partial<Launches["settings"]> } = {},
): Launches {
  const { settings, ...rest } = overrides;
  return {
    store: "ok",
    privacy: "off",
    generated_at: GENERATED,
    collector: "ok",
    presence: true,
    breakaway: "silent",
    running: 0,
    launches: [],
    settings_approved: true,
    settings_alert: false,
    requests: [], // B8c
    requests_on: false,
    ...rest,
    settings: {
      status: "defaults",
      max_runs: 3,
      wall_s: 7200,
      cost_per_hour: 30,
      template_ref: null,
      repos: [],
      bounds: { max_runs: [1, 6], wall_s: [600, 28800], cost_per_hour: [1, 1000], repos: 20 },
      requests: false, // B8c
      requests_in_approval: false,
      ...settings,
    },
  };
}

/* --- B8c: launch requests ------------------------------------------------------------------------------------------- */

export const REQUEST_ID = "5e6f7a8b-0000-4000-8000-00000000000c";
export const CLAIMED_SESSION = "0a1b2c3d-0000-4000-8000-0000000000aa";

/** One open launch request as /api/agents/launches serves it (an implementer, at privacy off). */
export function launchRequest(overrides: Partial<LaunchRequestItem> = {}): LaunchRequestItem {
  return {
    request_id: REQUEST_ID,
    template_id: "implementer",
    repo: LAUNCH_REPO,
    repo_name: "Orion",
    brief: "docs/briefs/demo-step.md",
    slot: 4,
    model: "opus",
    parent_launch: null,
    claimed_session: null,
    claimed_run_id: null,
    created_at: "2026-11-16T11:55:00.000Z",
    age_s: 300,
    expires_in_s: 86_100,
    ...overrides,
  };
}

/* --- B6b: the run tree ---------------------------------------------------------------------------------------------- */

/** A tree node: a fixture row without its children, plus the pipeline facts (none by default). */
export function treeNode(overrides: Partial<TreeNode> & { run_id: string }): TreeNode {
  const fields: Omit<AgentRun, "children"> & Partial<Pick<AgentRun, "children">> = { ...run(overrides) };
  delete fields.children;
  return { ...fields, pipeline_id: null, step: null, fix_round: null, verdict: null, ...overrides };
}

/** A closed family's toggle ("Show the 3 runs under it"). */
export const CLOSED_TOGGLE = 'button[data-tree-toggle][aria-label^="Show the"]';

/** The grid starts every family closed: open them all (a click per closed item, outermost first). */
export function openAllFamilies(): void {
  for (let guard = 0; guard < 50; guard++) {
    // the toggle is pointer-only (aria-hidden, so it has no accessible name to query): found by its attributes
    const toggle = document.querySelector<HTMLElement>(CLOSED_TOGGLE);
    if (toggle === null) return;
    fireEvent.click(toggle);
  }
  throw new Error("a family did not open");
}
