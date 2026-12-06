import * as Dialog from "@radix-ui/react-dialog";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useMemo, useRef, useState } from "react";
import {
  deniedText,
  LAUNCHES_KEY,
  prepareLaunch,
  stopLaunch,
  type AgentRun,
  type AgentsLive,
  type LaunchItem,
  type Launches,
  type Prepared,
  type RunLaunch,
} from "@/api/agents";
import { ApiError } from "@/api/client";
import { useSource } from "@/api/useSource";
import { useSettings } from "@/settings";
import { settingsPath, useOpenSettings, type SettingsTab } from "@/shell/settingsLink";
import { Button, Card, Chip, StatusPill, type StatusTone } from "@/ui";
import { duration, ProjectLabel } from "@/widgets/agents-status/common";
import { useNow } from "@/widgets/clock";
import { Private, PrivacyProvider, type PrivacyLevel } from "@/widgets/privacy";
import dialogStyles from "@/layout/edit/edit.module.css";
import styles from "./agents.module.css";
import { Fold, FOLDS_KEY, LAUNCHED_KEY } from "./Fold";
import { launchesQuery } from "./jobs/api";
import { SavedJobsButton } from "./jobs/SavedJobsButton";
import jobStyles from "./jobs/jobs.module.css";
import { LaunchDialog, launchProblem, useCloseFocus } from "./LaunchDialog";
import { NEXT_TITLES, PipelineDialog } from "./PipelineDialog";
import { DETAILS_ATTR, shortRunId, useForcedRuns, useRunSelection } from "./selection";

/*
 * B7: the launched runs (owned `claude -p` runs the collector started; core/agents/launcher.py). The Agents page's
 * Launched section (status, template, elapsed against the limit, cost, denied calls, Stop with a confirm) and the run
 * detail's launch facts. Everything shown is what /api/agents/launches and /api/agents/run serve: ids, enums, numbers.
 */

/** How often the Launched section is read again while it is on screen (a run's elapsed time ticks locally between). */
export const LAUNCHES_INTERVAL_MS = 5_000;

export function useLaunches(
  privacy: PrivacyLevel,
  enabled = true,
  intervalMs: number | false = LAUNCHES_INTERVAL_MS,
) {
  return useQuery({
    ...launchesQuery(privacy), // C1b: the same answer, also parsed for the job facts (no second poll)
    refetchInterval: intervalMs, // (B8c: the attention widget's requests read it every 30 s, as the request toast does)
    retry: false,
    enabled,
  });
}

const END_TEXT: Record<NonNullable<LaunchItem["end_reason"]>, string> = {
  completed: "Finished",
  stopped: "Stopped by you",
  limit: "Stopped at the time limit",
  lost: "Lost",
  error: "Could not start",
};

/** The status cell: "Running", "Stopping", "Finished", "Failed", "Stopped by you", ... with a tone. */
export function launchStatus(item: Pick<LaunchItem, "status" | "end_reason" | "outcome">): {
  text: string;
  tone: StatusTone;
} {
  if (item.status === "starting") return { text: "Starting", tone: "muted" };
  if (item.status === "running") return { text: "Running", tone: "ok" };
  if (item.status === "stopping") return { text: "Stopping", tone: "warn" };
  const reason = item.end_reason ?? "completed";
  if (reason === "completed")
    return item.outcome === "success"
      ? { text: "Finished", tone: "ok" }
      : {
          text: item.outcome === "fail" ? "Failed" : "Ended",
          tone: item.outcome === "fail" ? "bad" : "muted",
        };
  return { text: END_TEXT[reason], tone: reason === "stopped" ? "muted" : "bad" };
}

export function usd(value: number | null): string {
  if (value === null) return "—";
  return value > 0 && value < 0.01 ? "<$0.01" : `$${value.toFixed(2)}`;
}

/** "12m of 2h" while it runs; the time it ran once it ended. 5.3 E2b item 4: a saved job's "of" is its own limit (its
 * commands' computed timeouts: a 60-minute soak reads "of 1h 5m"), the launch cap (wall_s) only for a launch without one. */
export function elapsedText(item: LaunchItem, extraS: number): string {
  const live = item.status !== "ended";
  const elapsed = item.elapsed_s + (live ? Math.max(0, extraS) : 0);
  const limit = item.job?.limit_s ?? item.wall_s;
  if (!live || limit === null) return duration(elapsed);
  return `${duration(elapsed)} of ${duration(limit)}`;
}

export const DOWN_TEXT =
  "The collector is not running: launched runs keep going, but the time limit and Stop work again only once it is back.";

function stopProblem(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.error === "collector down") return "The collector is not running, so nothing was stopped.";
    if (error.error === "unknown launch") return "This launch has already ended.";
    if (error.error === "timeout")
      return "The collector did not answer in time. Check the list and try again.";
  }
  return "The run could not be stopped. Try again.";
}

/** Stop with a confirm (the Launched rows; s4-ui: the Run details summary card too). `fallbackFocus` (b9b F7): where
 * the focus goes when it closes and the control that opened it is gone (a stopped run has no Stop button), not <body>. */
export function StopDialog({
  item,
  onClose,
  fallbackFocus,
}: {
  item: LaunchItem;
  onClose: () => void;
  fallbackFocus?: () => HTMLElement | null;
}) {
  const client = useQueryClient();
  const closeFocus = useCloseFocus(fallbackFocus);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const confirm = async () => {
    setBusy(true);
    setProblem(null);
    try {
      await stopLaunch(item.launch_id);
      closeFocus.acted();
      await client.invalidateQueries({ queryKey: [LAUNCHES_KEY] });
      onClose();
    } catch (error: unknown) {
      setProblem(stopProblem(error));
      setBusy(false);
    }
  };
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={dialogStyles["overlay"]} />
        <Dialog.Content className={dialogStyles["dialog"]} onCloseAutoFocus={closeFocus.onCloseAutoFocus}>
          <Dialog.Title className={dialogStyles["dialogTitle"]}>Stop this run?</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>
            The run and every process it started end now. What it already wrote stays in its worktree and
            branch.
          </Dialog.Description>
          {problem !== null && (
            <p role="alert" className={styles["muted"]}>
              {problem}
            </p>
          )}
          <div className={dialogStyles["dialogButtons"]}>
            <Button onClick={onClose} disabled={busy}>
              Keep running
            </Button>
            <Button variant="primary" onClick={() => void confirm()} disabled={busy}>
              {busy ? "Stopping…" : "Stop the run"}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/** An ended launch that can be continued (`--resume` in its worktree): it ended on its own or was stopped. */
export function canResume(item: LaunchItem): boolean {
  return (
    item.status === "ended" &&
    item.end_reason !== null &&
    ["completed", "stopped", "limit"].includes(item.end_reason) &&
    item.template_id !== null &&
    item.repo !== null &&
    item.model !== null &&
    item.kind !== "script" // B8b (M9): a script launch is never resumed
  );
}

/* --- B8a: pipeline chips (L3: a flat list; a pipeline's runs share its chip) and the next step ----------------------- */

export const STEP_TEXT: Record<string, string> = {
  implementer: "Implementer",
  "second-reviewer": "Review",
  "fix-round": "Fix",
  "stage-end-checks": "Checks",
};

export interface LaunchChip {
  id: "pipeline" | "step" | "verdict" | "fix";
  text: string;
  tone?: "green" | "red";
  title?: string;
}

/** The chips a launch row shows: its pipeline (the first 8 of the id: the same on every run of one pipeline), its step
 * and round, the reviewer's verdict with its counts and a fix round's counts (both the agent's own claims). */
export function launchChips(item: LaunchItem): LaunchChip[] {
  const out: LaunchChip[] = [];
  if (item.pipeline_id !== null)
    out.push({ id: "pipeline", text: `pipeline ${item.pipeline_id.slice(0, 8)}`, title: item.pipeline_id });
  if (item.step !== null) {
    const name = STEP_TEXT[item.step] ?? item.step;
    out.push({ id: "step", text: item.fix_round > 0 ? `${name} · round ${String(item.fix_round)}` : name });
  }
  if (item.verdict !== null) {
    const f = item.findings;
    const counts = f === null ? "" : ` ${String(f.high)}/${String(f.medium)}/${String(f.low)}`;
    out.push({
      id: "verdict",
      text: `${item.verdict}${counts}`,
      title: "The reviewer agent's verdict (its own claim): findings high/medium/low",
      ...(item.verdict === "pass"
        ? { tone: "green" as const }
        : item.verdict === "changes"
          ? {}
          : { tone: "red" as const }),
    });
  }
  if (item.fix_status !== null)
    out.push({
      id: "fix",
      text:
        item.fix_status === "reported" && item.fixed !== null && item.skipped !== null
          ? `fixed ${String(item.fixed)} · skipped ${String(item.skipped)}`
          : `fix result ${item.fix_status}`,
      title: "The fix round's own claim",
      ...(item.fix_status === "reported" ? {} : { tone: "red" as const }),
    });
  return out;
}

function Row({ item, extraS }: { item: LaunchItem; extraS: number }) {
  const selection = useRunSelection();
  const openDialog = useContext(RowDialogContext);
  const privacy = useSettings((s) => s.privacy);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const resume = async () => {
    if (item.template_id === null || item.repo === null || item.model === null) return;
    setBusy(true);
    setProblem(null);
    try {
      const prepared = await prepareLaunch({
        template_id: item.template_id,
        repo: item.repo,
        model: item.model,
        params: {},
        resume_from: item.launch_id,
        privacy,
      });
      openDialog({ kind: "resume", item, prepared });
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The resume could not be prepared."));
    } finally {
      setBusy(false);
    }
  };
  const status = launchStatus(item);
  const denied = deniedText(item.denied);
  // C2u: a collector restart can't be stopped (the helper has it), so it offers no Stop
  const live = (item.status === "running" || item.status === "starting") && !isRestart(item);
  const label = item.template_id ?? "launch";
  return (
    <tr data-launch={item.launch_id}>
      <td>
        <StatusPill tone={status.tone}>{status.text}</StatusPill>
      </td>
      <td>
        {label}
        {item.repo_name !== null && <span className={styles["muted"]}> · {item.repo_name}</span>}
        {item.may_run_commands && <span className={styles["muted"]}> · may run commands</span>}
        {launchChips(item).length > 0 && (
          <span className={styles["chips"]}>
            {launchChips(item).map((chip) => (
              <Chip
                key={chip.id}
                data-chip={chip.id}
                title={chip.title}
                {...(chip.tone ? { tone: chip.tone } : {})}
              >
                {chip.text}
              </Chip>
            ))}
          </span>
        )}
      </td>
      <td className={`mono ${styles["num"] ?? ""}`}>{elapsedText(item, extraS)}</td>
      <td className={`mono ${styles["num"] ?? ""}`}>
        <Private level="amounts">{usd(item.cost_usd)}</Private>
      </td>
      <td>
        {item.kind === "script" ? (
          <span className={styles["muted"]}>a script: no tools</span>
        ) : denied === "" ? (
          <span className={styles["muted"]}>none denied</span>
        ) : (
          denied
        )}
      </td>
      <td className={styles["launchActions"]}>
        {live && (
          <Button
            onClick={() => {
              openDialog({ kind: "stop", item });
            }}
            aria-label={`Stop ${label}`}
          >
            Stop
          </Button>
        )}
        {item.next !== null && item.repo !== null && (
          <Button
            aria-label={`Next step after ${label}: ${NEXT_TITLES[item.next.template_id]}`}
            onClick={() => {
              openDialog({ kind: "next", item });
            }}
          >
            Next step
          </Button>
        )}
        {canResume(item) && item.step === null && (
          <Button disabled={busy} aria-label={`Resume ${label}`} onClick={() => void resume()}>
            Resume
          </Button>
        )}
        {selection !== null && (
          <Button
            {...{ [DETAILS_ATTR]: item.run_id }}
            aria-label={`Details of ${label}`}
            onClick={(event) => {
              selection.open(item.run_id, event.currentTarget);
            }}
          >
            Details
          </Button>
        )}
        {problem !== null && (
          <p role="alert" className={styles["muted"]}>
            {problem}
          </p>
        )}
      </td>
    </tr>
  );
}

export const UNAPPROVED_LAUNCH_LEAD =
  "The launch settings are not approved with Windows Hello, so nothing launches: approve them in ";
/** The whole line as it reads (s4-ui: its "Settings → Launch & approvals" opens that tab). */
export const UNAPPROVED_LAUNCH_TEXT = `${UNAPPROVED_LAUNCH_LEAD}${settingsPath("launch")}.`;
/** The empty Launched card's line. */
export const NO_LAUNCHES_TEXT = `No launched runs yet. ${settingsPath("launch")} has a smoke test.`;

/** A row's open dialog (b9b F6): held by the list, keyed by its launch, with the row as it was when it opened. A poll
 * that moves the row to another group, or drops it, never unmounts a dialog mid-Hello. */
type RowDialog =
  | { kind: "stop"; item: LaunchItem }
  | { kind: "next"; item: LaunchItem }
  | { kind: "resume"; item: LaunchItem; prepared: Prepared };

const RowDialogContext = createContext<(dialog: RowDialog) => void>(() => undefined);

/** Where the focus goes when a row's dialog closes and its button is gone (b9b F7): the row's Details button wherever
 * the row is now, else its first control. */
function rowFocus(launchId: string): HTMLElement | null {
  const row = document.querySelector(`[data-launch="${CSS.escape(launchId)}"]`);
  return (
    row?.querySelector<HTMLElement>(`[${DETAILS_ATTR}]`) ?? row?.querySelector<HTMLElement>("button") ?? null
  );
}

function RowDialogView({
  dialog,
  data,
  onClose,
}: {
  dialog: RowDialog;
  data: Launches;
  onClose: () => void;
}) {
  const client = useQueryClient();
  // b9b review R10: the list is fetched again BEFORE the dialog closes (like Stop), so at close the dialog sees whether its
  // opener is still there; closing first put the focus back on a button the next answer then removed
  const started = () => {
    void client.invalidateQueries({ queryKey: [LAUNCHES_KEY] }).finally(onClose);
  };
  const { item } = dialog;
  const fallbackFocus = () => rowFocus(item.launch_id); // b9b F7, review R10: all three row dialogs
  if (dialog.kind === "stop")
    return <StopDialog item={item} onClose={onClose} fallbackFocus={fallbackFocus} />;
  if (dialog.kind === "resume")
    return (
      <LaunchDialog
        title="Resume this run?"
        prepared={dialog.prepared}
        presence={data.presence && dialog.prepared.presence}
        onClose={onClose}
        onStarted={started}
        fallbackFocus={fallbackFocus}
      />
    );
  if (item.next === null || item.repo === null) return null;
  return (
    <PipelineDialog
      settings={data.settings}
      presence={data.presence}
      next={item.next}
      repo={item.repo}
      onClose={onClose}
      onStarted={started}
      fallbackFocus={fallbackFocus}
    />
  );
}

export function LaunchedList({ data, receivedAt }: { data: Launches; receivedAt: number }) {
  const now = useNow();
  const client = useQueryClient();
  const [launching, setLaunching] = useState(false);
  const [rowDialog, setRowDialog] = useState<RowDialog | null>(null);
  const extraS = (now - receivedAt) / 1000;
  return (
    <RowDialogContext.Provider value={setRowDialog}>
      <div className={styles["launchHead"]}>
        <p className={styles["muted"]}>
          {data.running} of {data.settings.max_runs} running · each up to {duration(data.settings.wall_s)}
        </p>
        {data.settings.repos.length > 0 && (
          <span className={jobStyles["headButtons"]}>
            {/* C1b: the saved jobs (soak, full tests), each one Hello approval */}
            <SavedJobsButton repos={data.settings.repos.map((r) => r.id)} presence={data.presence} />
            <Button
              onClick={() => {
                setLaunching(true);
              }}
            >
              New launch
            </Button>
          </span>
        )}
      </div>
      {launching && (
        <PipelineDialog
          settings={data.settings}
          presence={data.presence}
          onClose={() => {
            setLaunching(false);
          }}
          onStarted={() => {
            setLaunching(false);
            void client.invalidateQueries({ queryKey: [LAUNCHES_KEY] });
          }}
        />
      )}
      {data.settings_approved === false && (
        <p role="alert" className={styles["muted"]} data-settings-unapproved="">
          {UNAPPROVED_LAUNCH_LEAD}
          <SettingsLink tab="launch" />.
        </p>
      )}
      {data.collector !== "ok" && (
        <p role="status" className={styles["muted"]}>
          {data.collector === "down"
            ? DOWN_TEXT
            : "The collector's launcher is not answering: nothing can be stopped."}
        </p>
      )}
      {data.launches.length === 0 ? (
        <p className={styles["muted"]}>
          No launched runs yet. <SettingsLink tab="launch" /> has a smoke test.
        </p>
      ) : (
        <LaunchGroupsView data={data} extraS={extraS} />
      )}
      {rowDialog !== null && (
        <RowDialogView
          key={`${rowDialog.kind}:${rowDialog.item.launch_id}`}
          dialog={rowDialog}
          data={data}
          onClose={() => {
            setRowDialog(null);
          }}
        />
      )}
    </RowDialogContext.Provider>
  );
}

/* --- s4-ui: the Launched groups (live first, then pipelines, then the earlier one-off runs by template) ------------- */

/** The launches one answer holds at most (the server's MAX_LAUNCHES_SERVED): the groups cover those. */
export const LAUNCHES_SERVED = 50;
/** A pipeline whose last step ended less than this long ago is shown open by default. */
export const PIPELINE_RECENT_MS = 24 * 3600 * 1000;
/** An earlier launches group shows this many rows before its Show more. */
export const EARLIER_SHOWN = 5;

/** C2u: a collector restart (its `restart` facts are served; null or absent for every other launch). */
export const isRestart = (item: { restart?: unknown }): boolean =>
  item.restart !== null && item.restart !== undefined;

/** Live: starting, running or stopping (a request waiting on Hello is not a launch yet: it stays in Needs you). */
export const isLiveLaunch = (item: Pick<LaunchItem, "status">): boolean => item.status !== "ended";

export interface PipelineGroup {
  id: string;
  /** Newest first. */
  items: LaunchItem[];
  live: boolean;
  /** When its last step ended (ms), or null. */
  endedAt: number | null;
}

export interface LaunchGroups {
  live: LaunchItem[];
  /** The live pipelines first, then the newest. */
  pipelines: PipelineGroup[];
  /** The ended one-off runs by template, the newest group first. */
  earlier: { template: string; items: LaunchItem[] }[];
  earlierCount: number;
}

const startedMs = (item: LaunchItem): number => {
  const ms = item.started_at === null ? Number.NaN : Date.parse(item.started_at);
  return Number.isNaN(ms) ? -Infinity : ms;
};

/** One pass over an answer's launches (memoized per answer by the caller); every launch lands in exactly one group. */
export function groupLaunches(launches: readonly LaunchItem[]): LaunchGroups {
  const sorted = [...launches].sort((a, b) => startedMs(b) - startedMs(a));
  const live: LaunchItem[] = [];
  const pipelines = new Map<string, PipelineGroup>();
  const earlier = new Map<string, LaunchItem[]>();
  for (const item of sorted) {
    if (item.pipeline_id !== null) {
      let group = pipelines.get(item.pipeline_id);
      if (group === undefined) {
        group = { id: item.pipeline_id, items: [], live: false, endedAt: null };
        pipelines.set(item.pipeline_id, group);
      }
      group.items.push(item);
      if (isLiveLaunch(item)) group.live = true;
      const ended = item.ended_at === null ? Number.NaN : Date.parse(item.ended_at);
      if (!Number.isNaN(ended)) group.endedAt = Math.max(group.endedAt ?? ended, ended);
    } else if (isLiveLaunch(item)) live.push(item);
    else {
      const template = item.template_id ?? "launch";
      const list = earlier.get(template);
      if (list === undefined) earlier.set(template, [item]);
      else list.push(item);
    }
  }
  const all = [...pipelines.values()];
  const groups = [...earlier].map(([template, items]) => ({ template, items }));
  return {
    live,
    pipelines: [...all.filter((g) => g.live), ...all.filter((g) => !g.live)],
    earlier: groups,
    earlierCount: groups.reduce((sum, g) => sum + g.items.length, 0),
  };
}

/** Open by default: a step is live, or the last one ended less than 24 h ago. */
export function pipelineRecent(group: PipelineGroup, nowMs: number): boolean {
  return group.live || (group.endedAt !== null && nowMs - group.endedAt < PIPELINE_RECENT_MS);
}

/** A remembered group id: the id's characters only (CHOICE_KEY in lib/remembered). */
const groupId = (prefix: string, value: string): string =>
  `${prefix}:${value.replaceAll(/[^\w.-]/g, "_")}`.slice(0, 80);

/** "3 steps · last verdict pass (agent's claim)". */
export function pipelineSummary(group: PipelineGroup): string {
  const steps = `${String(group.items.length)} step${group.items.length === 1 ? "" : "s"}`;
  const verdict = group.items.find((i) => i.verdict !== null)?.verdict ?? null;
  return verdict === null ? steps : `${steps} · last verdict ${verdict} (agent's claim)`;
}

type Named = Pick<AgentRun, "title" | "project" | "project_masked">;

/** The names agents-live serves, by run id (the tree's nodes, else the board's rows), and each pipeline's root run. */
function liveNames(live: AgentsLive | null): { runs: Map<string, Named>; roots: Map<string, string> } {
  const runs = new Map<string, Named>();
  const roots = new Map<string, string>();
  if (live === null) return { runs, roots };
  const visit = (run: AgentRun) => {
    runs.set(run.run_id, run);
    run.children.forEach(visit);
  };
  live.groups.forEach((g) => {
    g.runs.forEach(visit);
  });
  live.older.forEach(visit);
  live.tree?.nodes.forEach((node) => runs.set(node.run_id, node));
  live.tree?.pipelines.forEach((p) => {
    if (p.root !== null) roots.set(p.pipeline_id, p.root);
  });
  return { runs, roots };
}

/** A folded pipeline's name: its implementer's title or project (masked per privacy), else its template and short id. */
function PipelineTitle({ group, names }: { group: PipelineGroup; names: ReturnType<typeof liveNames> }) {
  const implementer =
    group.items.find((i) => i.step === "implementer") ?? group.items[group.items.length - 1];
  const root = names.roots.get(group.id) ?? implementer?.run_id;
  const run = root === undefined ? undefined : names.runs.get(root);
  if (run !== undefined && run.title !== null) return <Private level="names">{run.title}</Private>;
  if (run !== undefined && (run.project !== null || run.project_masked))
    return <ProjectLabel project={run.project} masked={run.project_masked} />;
  return <>{`${implementer?.template_id ?? "pipeline"} · ${group.id.slice(0, 8)}`}</>;
}

interface TableProps {
  items: LaunchItem[];
  extraS: number;
}

/** One group's table: today's columns and rows, so a row's DOM and selectors are the same in every group. On a phone
 * the table scrolls sideways inside its own box, never the page (its rows' buttons are its tab stops). */
function LaunchTable({ items, extraS }: TableProps) {
  return (
    <div className={styles["tableScroll"]}>
      <table className={styles["table"]}>
        <thead>
          <tr>
            <th scope="col">Status</th>
            <th scope="col">Template</th>
            <th scope="col" className={styles["num"]}>
              Elapsed
            </th>
            <th scope="col" className={styles["num"]}>
              Cost
            </th>
            <th scope="col">Denied</th>
            <th scope="col">
              <span className={styles["srOnly"]}>Actions</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {items.map((item) => (
            <Row key={item.launch_id} item={item} extraS={extraS} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** An earlier launches group: its 5 newest, then Show more for the rest (the focus moves to the first row shown). */
function TemplateGroup({
  template,
  items,
  force,
  table,
}: {
  template: string;
  items: LaunchItem[];
  force: boolean;
  table: Omit<TableProps, "items">;
}) {
  const [all, setAll] = useState(false);
  const body = useRef<HTMLDivElement>(null);
  const more = items.length - EARLIER_SHOWN;
  const shown = all || force ? items : items.slice(0, EARLIER_SHOWN);
  return (
    <Fold
      id={groupId("template", template)}
      storeKey={LAUNCHED_KEY}
      as="div"
      level={4}
      title={`${template} (${String(items.length)})`}
      defaultOpen
      force={force}
    >
      <div ref={body} className={styles["foldBody"]}>
        <LaunchTable items={shown} {...table} />
        {more > 0 && shown.length < items.length && (
          <Button
            className={styles["showMore"] ?? ""}
            onClick={() => {
              setAll(true);
              // after the rows render: the first newly shown row's Details button (or its first control)
              requestAnimationFrame(() => {
                const row = body.current?.querySelectorAll("tbody tr")[EARLIER_SHOWN];
                row?.querySelector<HTMLElement>(`[${DETAILS_ATTR}], button`)?.focus();
              });
            }}
          >
            Show {more} more
          </Button>
        )}
      </div>
    </Fold>
  );
}

function LaunchGroupsView({ data, extraS }: { data: Launches; extraS: number }) {
  const now = useNow();
  const live = useSource("agents-live");
  const highlighted = useForcedRuns();
  const groups = useMemo(() => groupLaunches(data.launches), [data.launches]);
  const names = useMemo(() => liveNames(live.data), [live.data]);
  const holds = (items: readonly LaunchItem[]) =>
    highlighted.length > 0 && items.some((i) => highlighted.includes(i.run_id));
  const table = { extraS };
  const earlierAll = groups.earlier.flatMap((g) => g.items);
  return (
    <div className={styles["launchGroups"]}>
      {groups.live.length > 0 && (
        <div className={styles["fold"]} data-group="live">
          <h3 className={styles["groupHeading"]}>Live now ({groups.live.length})</h3>
          <LaunchTable items={groups.live} {...table} />
        </div>
      )}
      {groups.pipelines.map((group) => (
        <Fold
          key={group.id}
          id={groupId("pipeline", group.id)}
          storeKey={LAUNCHED_KEY}
          as="div"
          title={<PipelineTitle group={group} names={names} />}
          summary={pipelineSummary(group)}
          defaultOpen={pipelineRecent(group, now)}
          force={group.live || holds(group.items)}
        >
          <LaunchTable items={group.items} {...table} />
        </Fold>
      ))}
      {groups.earlier.length > 0 && (
        <Fold
          id="earlier"
          storeKey={LAUNCHED_KEY}
          as="div"
          title={
            data.launches.length >= LAUNCHES_SERVED
              ? `Earlier launches (${String(groups.earlierCount)} of the newest ${String(LAUNCHES_SERVED)})`
              : `Earlier launches (${String(groups.earlierCount)})`
          }
          summary={groups.earlier.map((g) => `${g.template} (${String(g.items.length)})`).join(" · ")}
          defaultOpen={false}
          force={holds(earlierAll)}
        >
          {groups.earlier.map((g) => (
            <TemplateGroup
              key={g.template}
              template={g.template}
              items={g.items}
              force={holds(g.items)}
              table={table}
            />
          ))}
        </Fold>
      )}
    </div>
  );
}

/** "Settings → Launch & approvals": a button that opens that tab where the shell offers it, else the words. */
export function SettingsLink({ tab }: { tab: SettingsTab }) {
  const open = useOpenSettings();
  const text = settingsPath(tab);
  if (open === null) return <>{text}</>;
  return (
    <button
      type="button"
      className={styles["linkButton"]}
      onClick={() => {
        open(tab);
      }}
    >
      {text}
    </button>
  );
}

/** Whether the Launched card shows at all: once the backend answers with at least one launch or a repo set up. */
export const launchedShown = (data: Launches | undefined): data is Launches =>
  data !== undefined && (data.launches.length > 0 || data.settings.repos.length > 0);

/** The Agents page's Launched card (s4-ui: the page wraps it in its collapsible card). Hidden until `launchedShown`. */
export function LaunchedSection() {
  const privacy = useSettings((s) => s.privacy);
  const query = useLaunches(privacy);
  const data = query.data;
  if (!launchedShown(data)) return null;
  return (
    <Card header={{ title: "Launched" }}>
      <PrivacyProvider level={privacy}>
        <LaunchedList data={data} receivedAt={query.dataUpdatedAt} />
      </PrivacyProvider>
    </Card>
  );
}

/** The run detail's launch facts and outcome numbers (an owned run only). */
export function LaunchFacts({
  launch,
  listedRestart = false,
}: {
  launch: RunLaunch | undefined;
  /** C2u: the launches list marks this launch a restart (the feed has its facts only once it is done) */
  listedRestart?: boolean;
}) {
  if (launch === undefined || launch === null) return null;
  // C2u: a restart runs no code from a worktree, so it has no script line
  const restart = listedRestart || isRestart(launch);
  const status = launchStatus({
    status: launch.status,
    end_reason: launch.end_reason,
    outcome: launch.outcome,
  });
  const denied = deniedText(launch.denied);
  const script = launch.kind === "script"; // B8b (M9): no turns, tools, mode or resume for a script
  return (
    <Fold
      id="launch"
      storeKey={FOLDS_KEY}
      title="Launched by Mission Control"
      summary={`${launch.template_id ?? "launch"} · ${status.text}`}
      defaultOpen
    >
      <dl className={styles["figures"]}>
        <div>
          <dt>Launch</dt>
          <dd className="mono" title={launch.launch_id}>
            {shortRunId(launch.launch_id)}
          </dd>
        </div>
        <div>
          <dt>Template</dt>
          <dd>{launch.template_id ?? "—"}</dd>
        </div>
        <div>
          <dt>Status</dt>
          <dd>{status.text}</dd>
        </div>
        {!script && (
          <div>
            <dt>Turns</dt>
            <dd className="mono">{launch.num_turns ?? "—"}</dd>
          </div>
        )}
        <div>
          <dt>Reported cost</dt>
          <dd className="mono">
            <Private level="amounts">{usd(launch.total_cost_usd)}</Private>
          </dd>
        </div>
        <div>
          <dt>Took</dt>
          <dd className="mono">{launch.duration_ms === null ? "—" : duration(launch.duration_ms / 1000)}</dd>
        </div>
        {!script && (
          <div>
            <dt>Mode</dt>
            <dd>{launch.permission_mode ?? "—"}</dd>
          </div>
        )}
      </dl>
      {script ? (
        !restart && (
          <p className={styles["muted"]}>
            A script: it runs code from the worktree (the any-command class); the allowlists cover only its
            top-level programs
          </p>
        )
      ) : (
        <p className={styles["muted"]}>
          {denied === "" ? "No tool calls denied" : denied}
          {launch.may_run_commands ? " · may run commands" : " · no command tools"}
          {launch.fix_round > 0 ? ` · fix round ${String(launch.fix_round)}` : ""}
          {launch.resumed_from_launch !== null
            ? ` · resumed launch ${shortRunId(launch.resumed_from_launch)}`
            : ""}
        </p>
      )}
      {launch.pipeline_id !== null && (
        <dl className={styles["figures"]} aria-label="Pipeline">
          <div>
            <dt>Step</dt>
            <dd>{launch.step === null ? "—" : (STEP_TEXT[launch.step] ?? launch.step)}</dd>
          </div>
          <div>
            <dt>Round</dt>
            <dd className="mono">{launch.fix_round}</dd>
          </div>
          <div>
            <dt>Pipeline</dt>
            <dd className="mono">{launch.pipeline_id.slice(0, 8)}</dd>
          </div>
          {launch.verdict !== null && (
            <div>
              <dt>Verdict (agent&apos;s claim)</dt>
              <dd>
                {launch.verdict}
                {launch.findings !== null &&
                  ` · ${String(launch.findings.high)} high, ${String(launch.findings.medium)} medium, ${String(launch.findings.low)} low`}
              </dd>
            </div>
          )}
          {launch.fix_status !== null && (
            <div>
              <dt>Fix result (agent&apos;s claim)</dt>
              <dd>
                {launch.fix_status === "reported" && launch.fixed !== null && launch.skipped !== null
                  ? `${String(launch.fixed)} fixed, ${String(launch.skipped)} skipped`
                  : launch.fix_status}
              </dd>
            </div>
          )}
          {launch.snapshot_commit !== null && (
            <div>
              <dt>Snapshot</dt>
              <dd className="mono">{launch.snapshot_commit.slice(0, 12)}</dd>
            </div>
          )}
        </dl>
      )}
      {launch.base_commit !== null && (
        <p className={styles["muted"]}>
          From commit <span className="mono">{launch.base_commit.slice(0, 12)}</span>
        </p>
      )}
      {launch.report_path !== null && (
        <p className={styles["muted"]}>
          Report <span className="mono">{launch.report_path}</span>
          {launch.report_exists === false
            ? " (not written)"
            : launch.report_exists === true
              ? " (written)"
              : ""}
        </p>
      )}
    </Fold>
  );
}
