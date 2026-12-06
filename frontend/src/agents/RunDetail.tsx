import { useQuery } from "@tanstack/react-query";
import { useId, useState } from "react";
import { AGENTS_RUN_KEY, fetchRunDetail, RUN_ID_RX, type RunDetail, type RunLaunch } from "@/api/agents";
import { useSource } from "@/api/useSource";
import { ApiError } from "@/api/client";
import { clockTime, compact } from "@/lib/format";
import { useSettings } from "@/settings";
import { Button, Card, Chip, IconButton } from "@/ui";
import { costHint, costText } from "@/widgets/agents-usage/AgentsUsage";
import {
  AgentIcon,
  AgentPill,
  agentsReason,
  BACKGROUND_PILLS,
  duration,
  endedPill,
  etaBasis,
  etaDetail,
  etaSummary,
  kindName,
} from "@/widgets/agents-status/common";
import {
  FINISH_EXPLAINER,
  HIDE_EXPLAINER,
  useFinishRun,
  useHideRun,
} from "@/widgets/agents-status/HiddenRuns";
import { RunNames } from "@/widgets/agents-status/naming";
import { useNow } from "@/widgets/clock";
import { Private, PrivacyProvider, type PrivacyLevel } from "@/widgets/privacy";
import styles from "./agents.module.css";
import { FlowStrip } from "./FlowStrip";
import { JobRunSummary } from "./jobs/JobRunSummary";
import { useJobLaunch } from "./jobs/useJobs";
import { Fold, FOLDS_KEY } from "./Fold";
import { isRestart, LaunchFacts, STEP_TEXT, StopDialog, useLaunches } from "./launch";
import { OpenSessionButton } from "./OpenSessionButton";
import { ChecksChip, ChecksFold, ScoresFold } from "./Scores";
import {
  DETAIL_HEADING_ATTR,
  DETAIL_PANEL_ID,
  DETAILS_ATTR,
  detailHeading,
  shortRunId,
  useForcedRuns,
  useRunSelection,
} from "./selection";

/** How often an open detail is read again (the change notices refetch it sooner). */
export const DETAIL_INTERVAL_MS = 15_000;

const STATUS_TEXT: Record<string, string> = {
  starting: "Starting",
  working: "Working",
  waiting_approval: "Waiting for approval",
  waiting_input: "Waiting for input",
  idle: "Idle",
  stopping: "Stopping",
  ended: "Ended",
  unknown: "Unknown",
};

const SOURCE_TEXT: Record<string, string> = {
  user: "You",
  user_temporary: "You, this session",
  user_permanent: "You, always",
  user_reject: "You",
  user_abort: "You (stopped)",
  config: "Settings",
  hook: "A hook",
  classifier: "Auto mode",
  rule: "A permission rule",
  policy: "Policy",
  mode: "Permission mode",
  session: "Session",
  sdk: "SDK",
  cli: "Command line",
  other: "Other",
  unknown: "Unknown",
};

const DECISION_TEXT: Record<string, string> = {
  allow: "Allowed",
  deny: "Denied",
  ask: "Asked you",
  defer: "Deferred",
  timeout: "Timed out",
  other: "Other",
};

const OUTCOME_TEXT: Record<string, string> = {
  success: "finished",
  fail: "failed",
  cancelled: "cancelled",
  interrupted: "interrupted",
  abandoned: "abandoned",
};

const word = (table: Record<string, string>, key: string): string => table[key] ?? key.replaceAll("_", " ");

/** A time in the detail: `Mon 14:35` (local), or a dash. */
function at(ts: string | null): string {
  if (ts === null) return "—";
  return clockTime(Math.floor(Date.parse(ts) / 1000), true);
}

/** A tool as the detail names it: a built-in name, a salted hash as "Tool #7e57ab" (privacy off only), else "Other". */
export function toolName(tool: string, privacy: string): string {
  if (/^h:[0-9a-f]{16}$/.test(tool)) return `Tool #${tool.slice(2, 8)}`;
  if (tool === "other") return privacy === "full" ? "All tools (names hidden)" : "Other tools";
  return tool;
}

export const NOT_FOUND_TEXT = "This run is no longer in the store.";
/** (review R2) a very long run: the tool and decision counts cover only the newest events one request reads. */
export const CAPPED_TEXT = "A long run: tools and decisions count its newest 10,000 events only.";
/** (review R6) what the usage covers: the server's kept window, from `usage_since`. */
export function sinceText(since: string, locale?: string): string {
  const when = new Date(since);
  if (Number.isNaN(when.getTime())) return "what the store keeps";
  return `since ${when.toLocaleDateString(locale, { month: "short", day: "numeric" })}`;
}
/** (fix round) each child's Details button is described by its row's names, as the board's rows are. */
const childWhoId = (runId: string) => `run-detail-who-${runId}`;
export const DETAIL_ERROR_TEXT = "The run's details could not be loaded.";

function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.error === "not found") return NOT_FOUND_TEXT;
    const known = error.error === null ? null : agentsReason(error.error);
    if (known !== null) return known;
  }
  return DETAIL_ERROR_TEXT;
}

function CloseIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      aria-hidden="true"
    >
      <path d="M6 6l12 12M18 6L6 18" strokeLinecap="round" />
    </svg>
  );
}

/** s4-ui: the closed folds' one-line summaries (every figure here is also inside the fold). */
export function historySummary(detail: RunDetail): string {
  const newest = detail.transitions[detail.transitions.length - 1];
  if (detail.transitions_total === 0 || newest === undefined) return "none recorded";
  const n = detail.transitions_total;
  return `${String(n)} change${n === 1 ? "" : "s"}, now ${word(STATUS_TEXT, newest.status)}`;
}

export function toolsSummary(detail: RunDetail): string {
  if (detail.tool_calls === 0 && detail.tools.length === 0) return "no calls";
  const failed = detail.tools.reduce((sum, t) => sum + t.failed, 0);
  const calls = detail.tool_calls;
  return `${String(calls)} call${calls === 1 ? "" : "s"}, ${String(failed)} failed`;
}

export function approvalsSummary(detail: RunDetail): string {
  const total = detail.approvals.reduce((sum, a) => sum + a.count, 0);
  if (total === 0) return "none recorded";
  const denied = detail.approvals.filter((a) => a.decision === "deny").reduce((sum, a) => sum + a.count, 0);
  return `${String(total)} decision${total === 1 ? "" : "s"}${denied > 0 ? `, ${String(denied)} denied` : ""}`;
}

/** A cost as the detail shows it: "—" and a server-masked cost as they are, else masked per privacy (amounts). */
function CostValue({ cost }: { cost: RunDetail["usage"]["cost"] }) {
  const text = costText(cost);
  return text === "—" || cost.masked ? <>{text}</> : <Private level="amounts">{text}</Private>;
}

function History({ detail }: { detail: RunDetail }) {
  const rows = [...detail.transitions].reverse(); // newest first
  return (
    <Fold
      id="history"
      storeKey={FOLDS_KEY}
      title="Status history"
      summary={historySummary(detail)}
      defaultOpen={false}
    >
      {rows.length === 0 ? (
        <p className={styles["muted"]}>No status recorded yet.</p>
      ) : (
        <table className={styles["table"]}>
          <thead>
            <tr>
              <th scope="col">Status</th>
              <th scope="col">From</th>
              <th scope="col" className={styles["num"]}>
                Lasted
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.map((t, i) => (
              <tr key={`${t.at ?? ""}-${String(i)}`}>
                <td>
                  {word(STATUS_TEXT, t.status)}
                  {t.waiting_for !== null && <span className={styles["muted"]}> · {t.waiting_for}</span>}
                </td>
                <td className="mono">{at(t.at)}</td>
                <td className={`mono ${styles["num"] ?? ""}`}>
                  {t.seconds === null ? "—" : i === 0 ? `${duration(t.seconds)} so far` : duration(t.seconds)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {detail.transitions_total > detail.transitions.length && (
        <p className={styles["muted"]}>
          The last {String(detail.transitions.length)} of {String(detail.transitions_total)} changes.
        </p>
      )}
    </Fold>
  );
}

function Tools({ detail, privacy }: { detail: RunDetail; privacy: string }) {
  const more = detail.tools_total - detail.tools.length;
  return (
    <Fold id="tools" storeKey={FOLDS_KEY} title="Tools" summary={toolsSummary(detail)} defaultOpen={false}>
      {detail.tools.length === 0 ? (
        <p className={styles["muted"]}>No tool calls recorded.</p>
      ) : (
        <table className={styles["table"]}>
          <thead>
            <tr>
              <th scope="col">Tool</th>
              <th scope="col" className={styles["num"]}>
                Calls
              </th>
              <th scope="col" className={styles["num"]}>
                Failed
              </th>
            </tr>
          </thead>
          <tbody>
            {detail.tools.map((t) => (
              <tr key={t.tool}>
                <td>{toolName(t.tool, privacy)}</td>
                <td className={`mono ${styles["num"] ?? ""}`}>{t.calls}</td>
                <td className={`mono ${styles["num"] ?? ""}`}>
                  {t.failed}
                  {t.denied > 0 && <span className={styles["muted"]}> ({String(t.denied)} denied)</span>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {(more > 0 || detail.tool_calls_pruned > 0) && (
        <p className={styles["muted"]}>
          {more > 0 ? `and ${String(more)} more tools` : ""}
          {more > 0 && detail.tool_calls_pruned > 0 ? " · " : ""}
          {detail.tool_calls_pruned > 0
            ? `${String(detail.tool_calls_pruned)} older calls were summarised`
            : ""}
        </p>
      )}
    </Fold>
  );
}

function Usage({ detail }: { detail: RunDetail }) {
  const { usage } = detail;
  const cost = usage.cost;
  return (
    <Fold
      id="usage"
      storeKey={FOLDS_KEY}
      title="Tokens and cost"
      summary={
        <>
          {compact(usage.total)} tokens · <CostValue cost={cost} />
        </>
      }
      defaultOpen={false}
    >
      <dl className={styles["figures"]}>
        <div>
          <dt>Tokens</dt>
          <dd className="mono">{compact(usage.total)}</dd>
        </div>
        <div>
          <dt>Requests</dt>
          <dd className="mono">{usage.requests}</dd>
        </div>
        <div>
          <dt>Cost</dt>
          <dd className="mono">
            <CostValue cost={cost} />
          </dd>
        </div>
      </dl>
      <p className={styles["muted"]}>
        {costHint(cost)} · {sinceText(detail.usage_since)}
      </p>
    </Fold>
  );
}

function Children({
  detail,
  onOpen,
}: {
  detail: RunDetail;
  onOpen: (runId: string, el: HTMLElement) => void;
}) {
  const highlighted = useForcedRuns();
  if (detail.children_total === 0) return null;
  const more = detail.children_total - detail.children.length;
  const n = detail.children_total;
  return (
    <Fold
      id="children"
      storeKey={FOLDS_KEY}
      title="Subagents and side sessions"
      summary={`${String(n)} run${n === 1 ? "" : "s"}`}
      defaultOpen
      force={highlighted.length > 0 && detail.children.some((c) => highlighted.includes(c.run_id))}
    >
      <ul className={styles["children"]}>
        {detail.children.map((child) => (
          <li key={child.run_id} className={styles["childRow"]}>
            <AgentIcon kind={child.kind} />
            <div id={childWhoId(child.run_id)} className={styles["detailWho"]}>
              <RunNames
                run={{ ...child, run_class: null, assumed_model: null, assumed_basis: null }}
                prefix={child.link === null ? "" : `${child.link} · `}
              />
            </div>
            <AgentPill pill={endedPill(child.status, child.pill)} background={child.background} />
            <span className={styles["openCell"]}>
              <OpenSessionButton desktopId={child.desktop_id} session={child} compact />
              {RUN_ID_RX.test(child.run_id) && (
                <IconButton
                  aria-label="Run details"
                  aria-describedby={childWhoId(child.run_id)}
                  title="Run details"
                  className={styles["openIcon"] ?? ""}
                  {...{ [DETAILS_ATTR]: child.run_id }}
                  onClick={(event) => {
                    onOpen(child.run_id, event.currentTarget);
                  }}
                >
                  <svg
                    viewBox="0 0 24 24"
                    width="16"
                    height="16"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2"
                    aria-hidden="true"
                  >
                    <path d="M9 6l6 6-6 6" strokeLinecap="round" strokeLinejoin="round" />
                  </svg>
                </IconButton>
              )}
            </span>
          </li>
        ))}
      </ul>
      {more > 0 && <p className={styles["muted"]}>and {String(more)} more</p>}
    </Fold>
  );
}

function Approvals({ detail }: { detail: RunDetail }) {
  return (
    <Fold
      id="approvals"
      storeKey={FOLDS_KEY}
      title="Permission decisions"
      summary={approvalsSummary(detail)}
      defaultOpen={false}
    >
      {detail.approvals.length === 0 ? (
        <p className={styles["muted"]}>None recorded for this run.</p>
      ) : (
        <table className={styles["table"]}>
          <thead>
            <tr>
              <th scope="col">Decided by</th>
              <th scope="col">Decision</th>
              <th scope="col" className={styles["num"]}>
                Count
              </th>
              <th scope="col">Last</th>
            </tr>
          </thead>
          <tbody>
            {detail.approvals.map((a) => (
              <tr key={`${a.source}-${a.decision}`}>
                <td>{word(SOURCE_TEXT, a.source)}</td>
                <td>{word(DECISION_TEXT, a.decision)}</td>
                <td className={`mono ${styles["num"] ?? ""}`}>{a.count}</td>
                <td className="mono">{at(a.last)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Fold>
  );
}

/** HR: whether the live answer lists this run as hidden (the board's own query: the same key, no second poll). */
function useListedHidden(runId: string): boolean {
  // 5.2 WU/RW: the board held steady through a warm-up (a half-read one lists nothing hidden yet: the fold would flip);
  // the data hook holds it for every reader (api/steadyLive.ts)
  const live = useSource("agents-live").data;
  return live?.hidden.some((r) => r.run_id === runId) === true;
}

/** HR: the last fold, "More": hide this run from the board (or show it again). Only for a run the board can show (not
 * ended). 5.3 FX1: a Running now row has the same action (useRowHide, the same hide call). Nothing is deleted: the collector keeps a mark, and the run
 * comes back by itself when it does anything new. */
function HideFold({ runId, status }: { runId: string; status: string }) {
  const hidden = useListedHidden(runId);
  const { run, busy, problem } = useHideRun();
  const [done, setDone] = useState<boolean | null>(null);
  const explainId = useId();
  if (status === "ended" || !RUN_ID_RX.test(runId)) return null;
  return (
    <Fold
      id="more"
      storeKey={FOLDS_KEY}
      title="More"
      summary={hidden ? "hidden from the board" : "hide this run"}
      defaultOpen={false}
    >
      <div className={styles["hideRow"]}>
        <Button
          aria-describedby={explainId}
          disabled={busy}
          onClick={() => {
            const hide = !hidden;
            void run(runId, hide).then((ok) => {
              setDone(ok ? hide : null);
            });
          }}
        >
          {hidden ? "Show again" : "Hide this run"}
        </Button>
        <p id={explainId} className={styles["muted"]}>
          {hidden ? "Nothing was deleted; it comes back if it does anything new." : HIDE_EXPLAINER}
        </p>
      </div>
      {done !== null && problem === null && (
        <p role="status" className={styles["muted"]}>
          {done ? "Hidden from the board." : "Back on the board."}
        </p>
      )}
      {problem !== null && (
        <p role="alert" className={styles["muted"]}>
          {problem}
        </p>
      )}
    </Fold>
  );
}

/** 5.3 E2b item 7: "Mark finished" on an idle session (the user, 2026-12-05: "make it go away without hiding it"): it
 * moves to the Finished fold at once, where a "done" label puts it, and comes back to Running now on a new turn start.
 * Shown only on an idle run that is not finished yet; after a click, "Moved to Finished." with an Undo. The collector
 * refuses a run that is working or waiting by then (its sentence is shown). */
function FinishRow({ runId, status, pill }: { runId: string; status: string; pill: string }) {
  const { run, busy, problem } = useFinishRun();
  const [marked, setMarked] = useState<boolean | null>(null);
  const explainId = useId();
  if (!RUN_ID_RX.test(runId)) return null;
  const offered = status === "idle" && pill !== "done";
  if (!offered && marked === null && problem === null) return null;
  return (
    <div className={styles["hideRow"]} data-finish-row="">
      {marked === true ? (
        <p role="status" className={styles["muted"]}>
          Moved to Finished.{" "}
          <Button
            disabled={busy}
            onClick={() => {
              void run(runId, false).then((ok) => {
                if (ok) setMarked(false);
              });
            }}
          >
            Undo
          </Button>
        </p>
      ) : (
        offered && (
          <>
            <Button
              aria-describedby={explainId}
              disabled={busy}
              onClick={() => {
                void run(runId, true).then((ok) => {
                  if (ok) setMarked(true);
                });
              }}
            >
              Mark finished
            </Button>
            <p id={explainId} className={styles["muted"]}>
              {FINISH_EXPLAINER}
            </p>
          </>
        )
      )}
      {marked === false && problem === null && (
        <p role="status" className={styles["muted"]}>
          Back in Running now.
        </p>
      )}
      {problem !== null && (
        <p role="alert" className={styles["muted"]}>
          {problem}
        </p>
      )}
    </div>
  );
}

/** s4-ui (M8): how long the run ran: a live run since it started (ticking), an ended one its launch's Took, else
 * last_active − started; null when the times are unknown. */
export function ranSeconds(detail: RunDetail, now: number): number | null {
  const { run, launch } = detail;
  const started = run.started === null ? Number.NaN : Date.parse(run.started);
  if (run.status !== "ended") return Number.isNaN(started) ? null : Math.max(0, (now - started) / 1000);
  if (launch !== undefined && launch !== null && launch.duration_ms !== null)
    return launch.duration_ms / 1000;
  const last = run.last_active === null ? Number.NaN : Date.parse(run.last_active);
  return Number.isNaN(started) || Number.isNaN(last) ? null : Math.max(0, (last - started) / 1000);
}

/** C2u: the launch facts, told by the launches list when a script launch is a restart still going (the feed has its
 * facts only once its result is in). */
function RunLaunchFacts({ launch }: { launch: RunLaunch | undefined }) {
  const script = launch !== undefined && launch !== null && launch.kind === "script";
  const listed = useJobLaunch(script ? launch.launch_id : null);
  return <LaunchFacts launch={launch} listedRestart={listed !== null && listed.restart !== null} />;
}

/** The Stop button of a run whose launch is in the cached launches answer and still live (no fetch of its own). */
function SummaryStop({ launchId }: { launchId: string }) {
  const privacy = useSettings((s) => s.privacy);
  const cached = useLaunches(privacy, false).data;
  const [stopping, setStopping] = useState(false);
  const item = cached?.launches.find((l) => l.launch_id === launchId);
  // C2u: a collector restart can't be stopped (the helper has it)
  if (item === undefined || !(item.status === "running" || item.status === "starting") || isRestart(item))
    return null;
  return (
    <>
      <Button
        aria-label={`Stop ${item.template_id ?? "launch"}`}
        onClick={() => {
          setStopping(true);
        }}
      >
        Stop
      </Button>
      {stopping && (
        <StopDialog
          item={item}
          onClose={() => {
            setStopping(false);
          }}
          fallbackFocus={detailHeading}
        />
      )}
    </>
  );
}

/** s4-ui: the summary card at the top of Run details: who, status, when and how long, cost, the launch's template and
 * step, the verdict (the agent's claim), and the run's actions. Every fact here is also in a fold below or was in the
 * B6a head. */
function Summary({
  detail,
  receivedAt,
  onOpen,
}: {
  detail: RunDetail;
  receivedAt: number;
  onOpen: (runId: string, el: HTMLElement) => void;
}) {
  const now = useNow();
  const selection = useRunSelection();
  const { run, launch } = detail;
  const owned = launch !== undefined && launch !== null ? launch : null;
  const seconds = run.seconds_in_status + Math.max(0, (now - receivedAt) / 1000);
  const outcome = run.status === "ended" ? OUTCOME_TEXT[run.outcome] : undefined;
  const ran = ranSeconds(detail, now);
  const background = run.stale ? null : run.background; // 5.2 BG: the Running card's own words
  // 5.2 ETA: when its background test run should finish, the Running card's own words and basis
  const eta = run.status === "idle" && background === "tests" ? (run.eta ?? null) : null;
  // 5.2 TL: the short words, the detail on hover; 5.2 TP: the summary level, with the counts ("62% · 3,410 of 5,500")
  const etaWords = eta === null ? null : etaSummary(eta, now);
  const etaHover = eta === null ? null : etaDetail(eta, now);
  return (
    <div className={styles["summaryCard"]} data-run-summary="">
      <div className={styles["detailHead"]}>
        <AgentIcon kind={run.kind} />
        <div className={styles["detailWho"]}>
          <RunNames run={run} prefix={run.link === null ? "" : `${run.link} · `} />
        </div>
        {/* 5.2 ETA: the estimate is said once, on the status line below (the pill keeps BG's words); 5.2 TL: the
            pill's ring still shows the progress */}
        <AgentPill
          pill={endedPill(run.status, run.pill, run.outcome)}
          background={background}
          eta={eta}
          now={now}
          etaWords={false}
        />
      </div>
      <p className={styles["statusLine"]}>
        <span>
          {run.status === "idle" && background != null
            ? BACKGROUND_PILLS[background].text
            : word(STATUS_TEXT, run.status)}
          {outcome === undefined ? "" : ` (${outcome})`}
          {run.status === "ended" ? "" : ` for ${duration(seconds)}`}
        </span>
        {eta !== null && etaWords !== null && (
          <span title={etaHover ?? etaBasis(eta)} data-run-eta="">
            · {etaWords}
          </span>
        )}
        <span>· {kindName(run.kind)}</span>
        {run.started !== null && <span>· started {at(run.started)}</span>}
        {ran !== null && (
          <span>
            · {run.status === "ended" ? "ran" : "running"} {duration(ran)}
          </span>
        )}
        <span>
          · cost <CostValue cost={detail.usage.cost} />
        </span>
        <span>
          · run id{" "}
          <span className="mono" title={run.run_id}>
            {shortRunId(run.run_id)}
          </span>
        </span>
      </p>
      {owned !== null && (
        <p className={styles["statusLine"]}>
          <span>{owned.template_id ?? "launch"}</span>
          {owned.step !== null && (
            <span>
              · {STEP_TEXT[owned.step] ?? owned.step}
              {owned.fix_round > 0 ? ` · round ${String(owned.fix_round)}` : ""}
            </span>
          )}
          {owned.verdict !== null && (
            <Chip
              data-chip="verdict"
              title="The reviewer agent's verdict (its own claim)"
              {...(owned.verdict === "pass"
                ? { tone: "green" as const }
                : owned.verdict === "changes"
                  ? {}
                  : { tone: "red" as const })}
            >
              {`${owned.verdict} (agent's claim)`}
            </Chip>
          )}
          {owned.kind === "script" && <ChecksChip passed={owned.checks_passed} />}
        </p>
      )}
      {run.parent_run_id !== null && (
        <p className={styles["muted"]}>
          Part of a larger run.{" "}
          <button
            type="button"
            className={styles["linkButton"]}
            onClick={(event) => {
              if (run.parent_run_id !== null) onOpen(run.parent_run_id, event.currentTarget);
            }}
          >
            Show its parent
          </button>
        </p>
      )}
      <div className={styles["summaryActions"]}>
        {owned !== null && <SummaryStop launchId={owned.launch_id} />}
        <OpenSessionButton desktopId={run.desktop_id} session={run} />
        {selection?.reveal !== undefined && (
          <button
            type="button"
            className={styles["linkButton"]}
            onClick={() => {
              selection.reveal?.(run.run_id, owned?.launch_id ?? null);
            }}
          >
            Show in list
          </button>
        )}
      </div>
    </div>
  );
}

function Body({
  detail,
  privacy,
  receivedAt,
  onOpen,
}: {
  detail: RunDetail;
  privacy: PrivacyLevel;
  receivedAt: number;
  onOpen: (runId: string, el: HTMLElement) => void;
}) {
  const { run } = detail;
  return (
    <>
      <Summary detail={detail} receivedAt={receivedAt} onOpen={onOpen} />
      <FinishRow key={`finish-${run.run_id}`} runId={run.run_id} status={run.status} pill={run.pill} />
      <JobRunSummary launch={detail.launch} />
      <FlowStrip
        runId={run.run_id}
        pipelineId={detail.launch?.pipeline_id}
        privacy={privacy}
        onOpen={onOpen}
      />
      {/* s4-ui: the folds; the two that are usually wanted open first, the rare ones closed (remembered per section) */}
      <RunLaunchFacts launch={detail.launch} />
      <ChecksFold commands={detail.launch?.commands} />
      <ScoresFold detail={detail} />
      <Children detail={detail} onOpen={onOpen} />
      <History detail={detail} />
      <Tools detail={detail} privacy={privacy} />
      <Usage detail={detail} />
      <Approvals detail={detail} />
      <HideFold key={run.run_id} runId={run.run_id} status={run.status} />
      {detail.partial && (
        <p className={styles["muted"]}>Still reading: some of this run's history isn't counted yet.</p>
      )}
      {detail.events_capped && <p className={styles["muted"]}>{CAPPED_TEXT}</p>}
    </>
  );
}

export interface RunDetailPanelProps {
  runId: string;
  onClose: () => void;
  /** Switch the panel to another run (a child, the parent). */
  onOpen: (runId: string, el: HTMLElement) => void;
}

/** B6a: one run's detail beside the lists (above them on a narrow window). Content-free: what /api/agents/run serves. */
export function RunDetailPanel({ runId, onClose, onOpen }: RunDetailPanelProps) {
  const privacy = useSettings((s) => s.privacy);
  const query = useQuery({
    queryKey: [AGENTS_RUN_KEY, privacy, runId],
    queryFn: ({ signal }) => fetchRunDetail(runId, privacy, signal),
    refetchInterval: DETAIL_INTERVAL_MS,
    retry: (failures, error) => !(error instanceof ApiError && error.error === "not found") && failures < 2,
  });
  // (fix round) a run the store no longer has (wiped, pruned) shows none of its last answer: no names, no tools
  const gone = query.error instanceof ApiError && query.error.error === "not found";
  const data = gone ? undefined : query.data;
  return (
    <Card
      id={DETAIL_PANEL_ID}
      aria-label="Run details"
      className={styles["detail"] ?? ""}
      header={{
        title: (
          <span tabIndex={-1} {...{ [DETAIL_HEADING_ATTR]: "" }}>
            Run details
          </span>
        ),
        meta: (
          <IconButton aria-label="Close details" className={styles["openIcon"] ?? ""} onClick={onClose}>
            <CloseIcon />
          </IconButton>
        ),
      }}
    >
      <PrivacyProvider level={privacy}>
        {data !== undefined ? (
          <Body detail={data} privacy={privacy} receivedAt={query.dataUpdatedAt} onOpen={onOpen} />
        ) : query.error !== null ? (
          <p role="alert" className={styles["muted"]}>
            {errorText(query.error)}
          </p>
        ) : (
          <p role="status" aria-busy="true" className={styles["muted"]}>
            Loading…
          </p>
        )}
        {data !== undefined && query.error !== null && (
          <p role="status" className={styles["muted"]}>
            {errorText(query.error)} Showing the last answer.
          </p>
        )}
      </PrivacyProvider>
    </Card>
  );
}
