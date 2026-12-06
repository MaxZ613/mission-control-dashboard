import type { CSSProperties } from "react";
import type { AttentionItem, Background, Eta, EtaProgress, Family } from "@/api/agents";
import { useSource } from "@/api/useSource";
import { clockTime, countdown } from "@/lib/format";
import { StatusPill, type StatusTone } from "@/ui";
import { Private } from "../privacy";
import privacyStyles from "../privacy.module.css";
import styles from "./Agents.module.css";

/** Shared by the three agents widgets (status board, usage, needs attention). */

const KIND_NAMES: Record<string, string> = {
  "claude-code": "Claude",
  "claude-code-3p": "Claude (enterprise)", // A3d: the enterprise desktop install (API-billed)
  antigravity: "Antigravity",
  codex: "Codex",
  "dashboard-sdk": "Dashboard",
  script: "Script", // B8b: a script run (the stage-end checks, or a loop reporting scores)
};

export function kindName(kind: string): string {
  return KIND_NAMES[kind] ?? "Other agent";
}

/** A small round badge with the agent's initial; the name is its accessible label and its tooltip (an agent kind is not
 * private). A3d: the enterprise install shares Claude's initial and is ringed, so the two tell apart at a glance. */
export function AgentIcon({ kind }: { kind: string }) {
  const name = kindName(kind);
  return (
    <span
      role="img"
      aria-label={name}
      title={name}
      className={styles["icon"]}
      data-kind={kind in KIND_NAMES ? kind : "other"}
    >
      <span aria-hidden="true">{name.charAt(0)}</span>
    </span>
  );
}

export type PillKind = "working" | "waiting" | "idle" | "failed" | "ended" | "done";

const PILLS: Record<PillKind, { tone: StatusTone; text: string }> = {
  working: { tone: "ok", text: "Working" },
  waiting: { tone: "warn", text: "Waiting for you" },
  idle: { tone: "muted", text: "Idle" },
  failed: { tone: "bad", text: "Failed" },
  ended: { tone: "muted", text: "Ended" },
  // 5.2 SY: its turn ended with the "done" label (its result went to its planner): muted like Ended; still a live
  // session (a new prompt makes it Working again)
  done: { tone: "muted", text: "Done" },
};

/** s4-fix2: the pill a run detail shows. An ended run's is Ended (Failed when it failed), whatever pill came with it: a
 * server from before the fix answered "idle" for every ended run, and the header said Idle beside "Ended". */
export function endedPill(status: string, pill: PillKind, outcome?: string): PillKind {
  if (status !== "ended") return pill;
  return outcome === "fail" || pill === "failed" ? "failed" : "ended";
}

/** 5.2 BG: an idle run whose background work is still going. The words carry the meaning; the ring around the idle dot
 * (dashed blue for a test run, a lighter neutral for anything else) only repeats them, and the title says it in full. */
export const BACKGROUND_PILLS: Record<
  Background,
  { text: string; words: string; title: string; ring: string }
> = {
  tests: {
    text: "Waiting on tests",
    words: "tests running",
    title: "A background test run is still going",
    ring: "bgTests",
  },
  other: {
    text: "Idle · background",
    words: "background",
    title: "Background work is still going",
    ring: "bgOther",
  },
};

/** 5.2 FE: the pills that show a run's background work: Idle (its words, as before), Waiting for you (its own words,
 * then the background as a quieter second part) and Working (its words unchanged: the ring only), the two busy ones
 * only where the caller asks (`busy`: the Running card's rows; Run details keeps the idle rule its answer serves).
 * Ended and Failed never do. */
const BACKGROUND_KINDS: ReadonlySet<PillKind> = new Set<PillKind>(["idle", "waiting", "working"]);

/** 5.2 ETA: whole minutes for the estimate's words, at least 1 (never "0 min"), half up. */
export function etaMinutes(seconds: number): number {
  return Math.max(1, Math.round(seconds / 60));
}

/** 5.2 RW: the hover title's lead words, one per line, the same wherever the title is built (the Running now row, the
 * grid's Agents widget, Run details), so each line says what it is. */
export const HOVER_LEADS = {
  status: "Status:",
  background: "Background:",
  run: "Run:",
  expected: "Expected:",
  progress: "Progress:",
  timeLeft: "Time left:",
  usual: "Usual time:",
  recent: "Recent runs:",
} as const;

/** 5.2 RW: the run kind the history is kept for, in the hover's words ("for a full suite here"). The server keeps one
 * history per repo and kind (core/agents/eta.py), so the usual time and the recent runs are always this kind's. */
const SCOPE_HISTORY = { suite: "a full suite", focused: "a focused run" } as const;

/** 5.2 ETA: what the estimate rests on, for a hover title. 5.2 RW: with its lead and the kind of run it was timed
 * from: "Usual time: 20–45 min for a full suite here (last 5 runs)". */
export function etaBasis(eta: Eta): string {
  // 5.2 TP planner fix: a first-ever (or scope-less) run has no history: say so, and that the count is all there is
  if (eta.usual_s === null) return `${HOVER_LEADS.usual} none yet (no earlier runs of this kind here)`;
  const kind = eta.scope != null ? SCOPE_HISTORY[eta.scope] : "this kind of run";
  const from = `for ${kind} here (last ${String(eta.runs)} runs)`;
  if (eta.range_s === null)
    return `${HOVER_LEADS.usual} about ${String(etaMinutes(eta.usual_s))} min ${from}`;
  const [low, high] = eta.range_s;
  return `${HOVER_LEADS.usual} ${String(etaMinutes(low))}–${String(etaMinutes(high))} min ${from}`;
}

/** 5.2 TL: the expected finish, in seconds from the start: the usual time, or the high end of the range. 5.2 TP
 * planner fix: null with no history (nothing to expect, so never "over"). */
export function etaExpected(eta: Eta): number | null {
  if (eta.range_s !== null) return eta.range_s[1];
  return eta.usual_s;
}

/** 5.2 TP: the run's own counts, when the server knows them (a whole total above 0, done and failed within it), else
 * null: the ring and the words then fall back to the time-based look. */
export function etaCounts(eta: Eta): EtaProgress | null {
  const p = eta.progress;
  if (p == null || !(p.total > 0) || p.done < 0 || p.done > p.total || p.failed < 0 || p.failed > p.total)
    return null;
  return p;
}

/** 5.2 TP: the share of the run done, in whole percent, rounded down (100% only when every test has finished). */
export function etaPercent(counts: EtaProgress): number {
  return Math.floor((counts.done / counts.total) * 100);
}

/** 5.2 TP (the user, 2026-12-01: under load the history is too short): the seconds left at the run's own rate,
 * left = run_s x (total - done) / done, once the server says the counts are enough to go by (`paced`: at least 5% done
 * and 30 s measured), else null and the words keep the history's. The rate is measured to the file's last update; a
 * run that stops updating goes stale on the server and loses its counts, so this never freezes. */
export function etaPace(eta: Eta): number | null {
  const counts = etaCounts(eta);
  if (counts?.paced !== true || counts.done <= 0) return null;
  const runS = counts.run_s;
  if (typeof runS !== "number" || !Number.isFinite(runS) || runS < 0) return null;
  return (runS * (counts.total - counts.done)) / counts.done;
}

/** 5.2 TP: the pace's time left in words: "about 8 min left", "under 1 min left" in the last half minute (and at
 * 100% done, until the file goes), never "over". */
function paceWords(pace: number): string {
  return pace < 30 ? "under 1 min left" : `about ${String(etaMinutes(pace))} min left`;
}

/** A count as the words say it: "3,410". */
function countText(n: number): string {
  return n.toLocaleString("en-US");
}

/** 5.2 TL: how far the run is toward its expected finish at `now` (ms): `fraction` from 0 to 1 (the ring fills that
 * much), `over` from the moment the elapsed time equals the expected finish (the ring turns dashed: "over time, not
 * sure when"). Null when the start can't be read. tools/agents_status.py eta_progress says the same. 5.2 TP: when the
 * run's own counts are known, `fraction` is done / total instead (`counted` true) and the ring keeps filling past the
 * expected finish (the words say the overrun); `over` still follows the clock. */
export function etaProgress(
  eta: Eta,
  now: number,
): { fraction: number; over: boolean; counted?: true } | null {
  const started = Date.parse(eta.started);
  if (Number.isNaN(started)) return null;
  const elapsed = Math.max(0, (now - started) / 1000);
  const expected = etaExpected(eta);
  const over = expected !== null && (expected <= 0 || elapsed >= expected);
  const counts = etaCounts(eta);
  if (counts !== null) return { fraction: Math.min(1, counts.done / counts.total), over, counted: true };
  if (expected === null) return null; // (no history and no counts: the server never serves that)
  if (expected <= 0) return { fraction: 1, over: true };
  return { fraction: Math.min(1, elapsed / expected), over };
}

/** 5.2 TP: the overrun in words at `elapsed` seconds: "12 min over", then " · +40%" (the overrun as a share of the
 * expected finish it is measured from: the usual time, or the range's high end, so both numbers have one baseline;
 * whole percent, said only from 1% on). */
function overWords(eta: Eta, elapsed: number): string {
  const expected = etaExpected(eta) ?? 0;
  const over = Math.max(0, elapsed - expected);
  const share = expected > 0 ? Math.round((over / expected) * 100) : 0;
  return `${String(etaMinutes(over))} min over${share >= 1 ? ` · +${String(share)}%` : ""}`;
}

/** 5.2 TL: the estimate in short words at `now` (ms), the absolute time the ring alone does not say: "~12 min left",
 * then (5.2 TP) "12 min over · +40%" from the usual time on (the overrun, and its share of the usual time). With a
 * range: "~10–25 min left", "up to 15 min left" once past its low end, then "3 min over · +12%" past its high end. 5.2
 * TP: with the run's own counts, the share done comes first ("62% · ~12 min left"). Null when the start can't be read.
 * tools/agents_status.py eta_words says the time part (with a hyphen; its overrun words are still TL's "over by"). */
export function etaShort(eta: Eta, now: number): string | null {
  if (etaProgress(eta, now) === null) return null;
  const time = etaTimeWords(eta, now);
  const counts = etaCounts(eta);
  // 5.2 TP planner fix: with no history and no pace yet, the share alone ("62%"): no guess, never "over"
  const parts = [counts === null ? null : `${String(etaPercent(counts))}%`, time].filter((p) => p !== null);
  return parts.length === 0 ? null : parts.join(" · ");
}

/** The time part of etaShort: "about 8 min left" at the run's own pace once it is known (5.2 TP), else the history's
 * "~12 min left", "up to 15 min left", "12 min over · +40%" ("over" only while the pace is unknown). */
function etaTimeWords(eta: Eta, now: number): string | null {
  const progress = etaProgress(eta, now);
  if (progress === null) return null;
  const elapsed = Math.max(0, (now - Date.parse(eta.started)) / 1000);
  const m = etaMinutes;
  const pace = etaPace(eta); // 5.2 TP: a moving run reads by its own rate, never "over"
  if (pace !== null) return paceWords(pace);
  if (eta.usual_s === null) return null; // planner fix: no history, no pace yet: no time words
  if (progress.over) return overWords(eta, elapsed);
  if (eta.range_s === null) return `~${String(m(eta.usual_s - elapsed))} min left`;
  const [low, high] = eta.range_s;
  if (elapsed >= low) return `up to ${String(m(high - elapsed))} min left`;
  const a = m(low - elapsed);
  const b = m(high - elapsed);
  return a === b ? `~${String(a)} min left` : `~${String(a)}–${String(b)} min left`;
}

/** 5.2 TP: the summary level (Run details' status line): the share and the counts, the failed count only when above 0,
 * then the time words: "62% · 3,410 of 5,500 · 2 failed · ~12 min left". Without counts: the time words alone. */
export function etaSummary(eta: Eta, now: number): string | null {
  if (etaProgress(eta, now) === null) return null;
  const time = etaTimeWords(eta, now);
  const counts = etaCounts(eta);
  if (counts === null) return time;
  const failed = counts.failed > 0 ? ` · ${countText(counts.failed)} failed` : "";
  const share = `${String(etaPercent(counts))}% · ${countText(counts.done)} of ${countText(counts.total)}${failed}`;
  return time === null ? share : `${share} · ${time}`;
}

const SCOPE_WORDS = { suite: "Full suite", focused: "Focused run" } as const;
const RECENT_SHOWN = 4; // the hover's "last few" runs, newest first

/** A clock time for the hover: `23:40`, with the weekday when it is not on `now`'s day. */
function hoverClock(ms: number, now: number): string {
  const day = new Date(ms).toDateString() !== new Date(now).toDateString();
  return clockTime(Math.round(ms / 1000), day);
}

/** 5.2 TL: the hover's detail, one line each. 5.2 RW (the user, 2026-12-01): each line opens with its lead word
 * (HOVER_LEADS), in this order:
 *   Run: Full suite, 28 min so far
 *   Expected: done between 21:45 and 22:11, from past runs   (left out with no history: nothing to expect)
 *   Progress: 3,410 of 5,500 tests finished     (the run's own count, when the server knows it)
 *   Time left: about 8 min at this run's own pace, around 22:05   (once the pace is known)
 *   Usual time: 4–30 min for a full suite here (last 8 runs)
 *   Recent runs: 45 min at 21:00, …             (this kind's, newest first)
 * "Expected" and "Usual time" come from the same served range, so they always agree. Null when the start can't be
 * read. */
export function etaDetail(eta: Eta, now: number): string | null {
  const progress = etaProgress(eta, now);
  if (progress === null) return null;
  const started = Date.parse(eta.started);
  const elapsed = Math.max(0, (now - started) / 1000);
  const kind = eta.scope != null ? SCOPE_WORDS[eta.scope] : "Test run";
  const done =
    eta.range_s !== null
      ? `between ${hoverClock(started + eta.range_s[0] * 1000, now)} and ${hoverClock(started + eta.range_s[1] * 1000, now)}`
      : eta.usual_s !== null
        ? `around ${hoverClock(started + eta.usual_s * 1000, now)}`
        : null;
  const pace = etaPace(eta); // 5.2 TP: the rate the words use; the history line stays as the basis
  const counts = etaCounts(eta); // 5.2 TP: what the share rests on, before the time basis
  const lines: string[] = [
    `${HOVER_LEADS.run} ${kind}, ${elapsed < 60 ? "under 1 min" : `${String(Math.floor(elapsed / 60))} min`} so far`,
  ];
  if (done !== null)
    // planner fix: no history, no expected finish to name
    lines.push(
      // D9 P-2: each finish time names its source, so two different times never read as one contradicting the other
      `${HOVER_LEADS.expected} ${pace !== null ? "usually done" : progress.over ? "was due" : "done"} ${done}, from past runs`,
    );
  if (counts !== null)
    lines.push(
      `${HOVER_LEADS.progress} ${countText(counts.done)} of ${countText(counts.total)} tests finished` +
        (counts.failed > 0 ? `, ${countText(counts.failed)} failed` : "") +
        " (the run's own count)",
    );
  if (pace !== null)
    lines.push(
      `${HOVER_LEADS.timeLeft} ${pace < 30 ? "under 1 min" : `about ${String(etaMinutes(pace))} min`} at this ` +
        `run's own pace, around ${hoverClock(now + pace * 1000, now)}`,
    );
  lines.push(etaBasis(eta));
  const recent = (eta.recent ?? []).slice(-RECENT_SHOWN).reverse();
  if (recent.length > 0) {
    const shown = recent.map(([end, seconds]) => {
      const at = Date.parse(end);
      return Number.isNaN(at)
        ? `${String(etaMinutes(seconds))} min`
        : `${String(etaMinutes(seconds))} min at ${hoverClock(at, now)}`;
    });
    lines.push(`${HOVER_LEADS.recent} ${shown.join(", ")}`);
  }
  return lines.join("\n");
}

/** 5.2 FE: an idle session's helpers in short words at `now` (ms), the same minutes as the estimate's words:
 * "Waiting on 3 helpers · next result in ~8 min (5–20)", "… (up to 20)" once past the soonest low end, "Waiting on 2
 * helpers · overdue", "Waiting on 1 helper · tests running" (test runs open with no estimate yet), or "Waiting on 2
 * helpers". tools/agents_status.py family_words says the same (lower case, with a comma and a hyphen). */
export function familyWords(family: Family, now: number): string {
  const n = family.helpers;
  const head = `Waiting on ${String(n)} ${n === 1 ? "helper" : "helpers"}`;
  if (family.over) return `${head} · overdue`;
  if (family.next_due === null) return family.tests_open > 0 ? `${head} · tests running` : head;
  const due = Date.parse(family.next_due);
  if (Number.isNaN(due)) return head;
  const left = (due - now) / 1000;
  const words = `${head} · next result in ~${String(etaMinutes(Math.max(0, left)))} min`;
  if (family.next_range === null) return words;
  const [low, high] = family.next_range.map((v) => Math.max(0, (Date.parse(v) - now) / 1000));
  if (low === undefined || high === undefined || Number.isNaN(low) || Number.isNaN(high)) return words;
  // past the soonest usual time, inside its range: "up to", as the pill's words (never a stuck "~1 min")
  if (left <= 0) return `${head} · next result in up to ${String(etaMinutes(high))} min`;
  const a = etaMinutes(low);
  const b = etaMinutes(high);
  if (low <= 0) return `${words} (up to ${String(b)})`;
  return a === b ? words : `${words} (${String(a)}–${String(b)})`;
}

/** 5.2 FE: the hover title of the family line: the counts in full, and when the next result is due (clock times). */
export function familyTitle(family: Family, now: number): string {
  const n = family.helpers;
  const lines = [
    `${String(n)} ${n === 1 ? "helper is" : "helpers are"} working or running background work: ` +
      `${String(family.helpers_working)} working, ${String(family.tests_open)} test ${family.tests_open === 1 ? "run" : "runs"} open`,
  ];
  const due = family.next_due === null ? Number.NaN : Date.parse(family.next_due);
  if (family.over) lines.push("Every open test run is past its usual time");
  else if (!Number.isNaN(due)) {
    const range = family.next_range?.map((v) => Date.parse(v)) ?? [];
    const [low, high] = range;
    lines.push(
      low !== undefined && high !== undefined && !Number.isNaN(low) && !Number.isNaN(high)
        ? `Next result due around ${hoverClock(due, now)} (between ${hoverClock(low, now)} and ${hoverClock(high, now)})`
        : `Next result due around ${hoverClock(due, now)}`,
    );
  }
  return lines.join("\n");
}

/** 5.2 FE: the family line beside an idle session's pill (nothing when it has none). The words carry the meaning; the
 * comma before it is read only, so the row's name says "… Idle, Waiting on 3 helpers · next result in ~8 min". */
export function FamilyLine({ family, now }: { family: Family | null | undefined; now: number }) {
  if (family == null) return null;
  return (
    <span className={styles["family"]} data-family="" title={familyTitle(family, now)}>
      <span className={styles["srOnly"]}>, </span>
      {familyWords(family, now)}
    </span>
  );
}

/** 5.2 RW: a background pill's hover title. One line alone stays a plain sentence ("A background test run is still
 * going"); a title of several lines gives every line its lead word: "Status: Waiting for you", "Background: A background
 * test run is still going", then the estimate's lines (etaDetail). 5.2 FE: the main words first. */
export function pillTitle(main: string | null, background: string, detail: string | null): string {
  if (main === null && detail === null) return background;
  const head =
    main === null
      ? [`${HOVER_LEADS.status} ${background}`]
      : [`${HOVER_LEADS.status} ${main}`, `${HOVER_LEADS.background} ${background}`];
  return [...head, ...(detail === null ? [] : [detail])].join("\n");
}

/** The status pill; `label` replaces the text (the attention list says why: "Needs approval"), the tone stays. 5.2 BG:
 * an idle pill with `background` says so (its words, a ring on the dot and a hover title). 5.2 ETA: a "tests" pill with
 * an `eta` and the time `now` adds when the run should finish, and the title says what that rests on. Its words change
 * at most once a minute (they are whole minutes); no timer of its own: `now` is the caller's shared tick. 5.2 TL: the
 * ring fills like a progress circle toward the expected finish (`data-ring="progress"`, `--bg-fill`), and past it turns
 * into the dashed turning ring (`data-ring="over"`); the words are short ("~12 min left", "8 min over · +20%") and the
 * hover has the detail. `etaWords` false (Run details, which says the estimate once on its status line) keeps the
 * ring and leaves the words and the detail out. Under reduced motion the ring still fills; it never turns. */
export function AgentPill({
  pill,
  label,
  background,
  eta,
  now,
  etaWords = true,
  busy = false,
}: {
  pill: PillKind;
  label?: string;
  background?: Background | null | undefined;
  eta?: Eta | null | undefined;
  now?: number;
  etaWords?: boolean;
  busy?: boolean;
}) {
  const { tone, text } = PILLS[pill];
  // 5.2 SY: a Done pill shows its open background work wherever it is drawn, as Idle does ("Done · tests running")
  const shows = pill === "idle" || pill === "done" || (busy && BACKGROUND_KINDS.has(pill));
  const bg = shows && background != null ? BACKGROUND_PILLS[background] : undefined;
  if (bg === undefined) return <StatusPill tone={tone}>{label ?? text}</StatusPill>;
  const timed = background === "tests" && eta != null && now !== undefined;
  const progress = timed ? etaProgress(eta, now) : null;
  const words = timed && etaWords ? etaShort(eta, now) : null;
  const detail = timed && etaWords ? etaDetail(eta, now) : null;
  const title = pillTitle(pill === "idle" ? null : (label ?? text), bg.title, detail);
  const filling = progress !== null && (!progress.over || progress.counted === true); // 5.2 TP: counts keep filling
  // 5.2 FE: Idle says it in its own words (as before); Waiting for you keeps its words and adds the background as a
  // quieter second part ("Waiting for you · tests running · ~12 min left"); Working keeps its words (the ring only)
  const content =
    pill === "idle" ? (
      (label ?? (words === null ? bg.text : `${bg.text} · ${words}`))
    ) : pill === "waiting" || pill === "done" ? (
      <>
        {label ?? text}
        <span className={styles["bgWords"]} data-background-words="">
          {` · ${bg.words}${words === null ? "" : ` · ${words}`}`}
        </span>
      </>
    ) : (
      (label ?? text)
    );
  return (
    <StatusPill
      tone={tone}
      className={styles[filling ? "bgProgress" : bg.ring]}
      title={title}
      data-background={background}
      data-ring={progress === null ? undefined : filling ? "progress" : "over"}
      data-ring-basis={progress === null ? undefined : progress.counted === true ? "count" : "time"}
      style={filling ? ({ "--bg-fill": progress.fraction.toFixed(3) } as CSSProperties) : undefined}
    >
      {content}
    </StatusPill>
  );
}

/** The project label: the text (masked from semi up by `<Private>`), a bar when the server already masked it, or a
 * muted "no project" when the run has none. */
export function ProjectLabel({ project, masked }: { project: string | null; masked: boolean }) {
  if (project !== null) return <Private level="names">{project}</Private>;
  if (masked)
    // the server already masked it (the level is part of the request): a bar whatever the level says now
    return <span role="img" aria-label="hidden" className={privacyStyles["bar"]} style={{ width: "12ch" }} />;
  return <span className={styles["muted"]}>No project</span>;
}

/** The time in status now: the server's seconds at the answer's time, plus what passed since it arrived. */
export function secondsNow(seconds: number, receivedAt: number | null, now: number): number {
  return seconds + (receivedAt === null ? 0 : Math.max(0, (now - receivedAt) / 1000));
}

export function duration(seconds: number): string {
  return countdown(seconds);
}

export const REASONS: Record<AttentionItem["reason"], { pill: PillKind; text: string }> = {
  waiting_approval: { pill: "waiting", text: "Needs approval" },
  waiting_input: { pill: "waiting", text: "Needs input" },
  failed: { pill: "failed", text: "Failed" },
};

/** A line under a widget's body when the collector does not answer (the data shown is the last stored state). */
export function CollectorNote() {
  const health = useSource("agents-health");
  if (health.data === null) return null;
  const { collector, store } = health.data;
  if (!store.present) {
    return (
      <p className={styles["note"]} role="status">
        The collector has not run yet: no agent data is stored.
      </p>
    );
  }
  if (collector === "running") return null;
  return (
    <p className={styles["note"]} role="status">
      {collector === "unverified"
        ? "Something answered on the collector's port without a valid proof: ignored."
        : "Collector not running: showing the last stored status."}
    </p>
  );
}

/** Errors the agents widgets know: a fixed sentence (names nothing private), shown at every privacy level. */
export function agentsReason(error: string): string | null {
  if (error === "agents unavailable" || error === "no signer")
    return "Agents data needs the app secret: start the collector once, then restart the app.";
  if (error === "unverified answer") return "The answer could not be verified: ignored.";
  if (error === "unauthorized") return "The request was refused.";
  return null;
}
