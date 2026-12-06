import * as Dialog from "@radix-ui/react-dialog";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import {
  changeAgentsSettings,
  changeAutostart,
  fetchAutostart,
  PartialChangeError,
  UNVERIFIED,
  wipeAgents,
  type AgentsHealth,
  type AgentsProjects,
  type AutostartAction,
  type AutostartStatus,
} from "@/api/agents";
import { ApiError } from "@/api/client";
import { invalidateAgentsQueries, useSource } from "@/api/useSource";
import { compact } from "@/lib/format";
import { useSettings } from "@/settings";
import { Button, Card, Row, StatusPill, Toggle, type StatusTone } from "@/ui";
import { SETTINGS_UNREADABLE } from "@/widgets/agents-status/naming";
import { approveWithHello, HELLO_GATE_NOTE, helloGateProblem } from "@/security/helloGate";
import { ProjectsList } from "./AgentsProjects";
import dialogStyles from "@/layout/edit/edit.module.css";
import styles from "./shell.module.css";

const COLLECTOR_TEXT: Record<"running" | "not_running" | "unverified", { tone: StatusTone; text: string }> = {
  running: { tone: "ok", text: "Running" },
  not_running: { tone: "muted", text: "Not running" },
  unverified: { tone: "bad", text: "Unverified" },
};

/** `0 B`, `12.4 KB`, `3.1 MB`, `1.2 GB` (1024-based, as Explorer shows a file). */
export function storeSize(bytes: number): string {
  if (bytes < 1024) return `${String(bytes)} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(1)} ${units[unit] ?? "TB"}`;
}

/** The wipe's failure as one fixed sentence (nothing from the answer is shown raw). */
export function wipeProblem(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.error === "collector down")
      return "The collector is not running, so nothing was wiped. Start it and try again.";
    if (error.error === "collector unverified" || error.error === "unverified answer")
      return "The answer could not be verified, so the wipe may not have happened. Nothing was changed here.";
    if (error.error === "no signer" || error.error === "agents unavailable")
      return "Agents data needs the app secret: start the collector once, then restart the app.";
    if (error.error === "timeout")
      return "The collector did not answer in time. Check the event count and try again.";
    // 5.2 DF-A final round: the collector's CARRY_REFUSED sentence (core/agents/collector.py), word for word
    if (error.error === "carry failed")
      return "The salt reset was refused: the loop history could not be carried over. Nothing was changed.";
  }
  return "The wipe failed. Nothing was changed here.";
}

const WIPE_TEXT =
  "Every stored agent event, run, status and usage total is deleted from this computer, and so are the ended " +
  "launches in the Launched list (a running launch stays, with its pipeline and the launches it continues). The " +
  "collector starts again from what the agents write next. This can't be undone.";
const SALT_NOTE_ID = "agents-wipe-salt-note";
/** 5.2 AS: a Hello "no" (or a cancelled Hello dialog) leaves the store as it was. */
export const WIPE_HELLO_REFUSED_TEXT = "Windows Hello did not approve the wipe. Nothing was wiped.";

function WipeDialog({ onDone, onCancel }: { onDone: (text: string) => void; onCancel: () => void }) {
  const client = useQueryClient();
  const [salt, setSalt] = useState(false);
  const [phase, setPhase] = useState<"hello" | "wiping" | null>(null);
  const busy = phase !== null;
  const [problem, setProblem] = useState<string | null>(null);
  const confirm = async () => {
    setPhase("hello");
    setProblem(null);
    try {
      const hello = await approveWithHello(salt ? "wipe_salt" : "wipe"); // 5.2 AS: Hello first; nothing changes before
      setPhase("wiping");
      const result = await wipeAgents(salt, hello);
      await invalidateAgentsQueries(client);
      onDone(result.salt_reset ? "Agents data wiped and the salt reset." : "Agents data wiped.");
    } catch (error: unknown) {
      setProblem(helloGateProblem(error, WIPE_HELLO_REFUSED_TEXT) ?? wipeProblem(error));
      setPhase(null);
    }
  };
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open && !busy) onCancel();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={dialogStyles["overlay"]} />
        <Dialog.Content className={dialogStyles["dialog"]}>
          <Dialog.Title className={dialogStyles["dialogTitle"]}>Wipe all agents data?</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>{WIPE_TEXT}</Dialog.Description>
          <Row>
            <div>
              <label htmlFor="agents-wipe-salt">Also reset the salt</label>
              <div id={SALT_NOTE_ID} className={styles["row-note"]}>
                New project hashes: the project names you typed are deleted too
              </div>
            </div>
            <Toggle
              id="agents-wipe-salt"
              aria-describedby={SALT_NOTE_ID}
              label="Also reset the salt"
              externalLabel
              checked={salt}
              disabled={busy}
              onCheckedChange={setSalt}
            />
          </Row>
          <p className={styles["row-note"]}>{HELLO_GATE_NOTE}</p>
          {problem !== null && (
            <p role="alert" className={styles["agents-problem"]}>
              {problem}
            </p>
          )}
          <div className={dialogStyles["dialogButtons"]}>
            <Button onClick={onCancel} disabled={busy}>
              Cancel
            </Button>
            <Button variant="primary" onClick={() => void confirm()} disabled={busy}>
              {phase === "hello"
                ? "Waiting for Windows Hello…"
                : phase === "wiping"
                  ? "Wiping…"
                  : "Wipe with Windows Hello"}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

const TITLES_OFF_TEXT =
  "Stored session titles are deleted from this computer, and no new ones are kept. Turning titles on again shows " +
  "titles from then on (a transcript rename made while they were off is not read again).";

/** Turning titles off deletes the stored ones: asked first, like the wipe. */
function TitlesOffDialog({ onConfirm, onCancel }: { onConfirm: () => Promise<void>; onCancel: () => void }) {
  const [busy, setBusy] = useState(false);
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open && !busy) onCancel();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={dialogStyles["overlay"]} />
        <Dialog.Content className={dialogStyles["dialog"]}>
          <Dialog.Title className={dialogStyles["dialogTitle"]}>Turn titles off?</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>{TITLES_OFF_TEXT}</Dialog.Description>
          <div className={dialogStyles["dialogButtons"]}>
            <Button onClick={onCancel} disabled={busy}>
              Cancel
            </Button>
            <Button
              variant="primary"
              disabled={busy}
              onClick={() => {
                setBusy(true);
                void onConfirm();
              }}
            >
              {busy ? "Deleting…" : "Turn off and delete titles"}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/** What went wrong with a settings change, as one fixed sentence. */
function changeProblem(error: unknown): string {
  if (error instanceof ApiError && error.error === "collector down")
    return "The collector is not running, so nothing was changed.";
  if (error instanceof ApiError && error.error === "settings unreadable") return SETTINGS_UNREADABLE;
  if (
    error instanceof ApiError &&
    (error.error === "collector unverified" || error.error === "unverified answer")
  )
    return "The answer could not be verified, so the change may not have happened.";
  return "The change was not saved.";
}

/** A3b, Settings → Agents data: the titles opt-in (off by default) and the project names (privacy off only). */
function NamingRows({ projects }: { projects: AgentsProjects | null }) {
  const client = useQueryClient();
  const privacy = useSettings((state) => state.privacy);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ text: string; problem: boolean } | null>(null);
  const refetch = () => invalidateAgentsQueries(client);
  const setTitles = async (on: boolean) => {
    setBusy(true);
    setMessage(null);
    try {
      const result = await changeAgentsSettings({ titles: on });
      await refetch();
      const purged = result.purged ?? 0;
      setMessage({
        text: on
          ? "Titles are on."
          : `Titles are off; ${String(purged)} stored ${purged === 1 ? "entry" : "entries"} cleared.`,
        problem: false,
      });
    } catch (error: unknown) {
      setMessage({ text: changeProblem(error), problem: true });
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  };
  const titles = projects?.titles ?? false;
  const list = projects?.projects ?? [];
  const hidden = privacy !== "off" || projects?.masked === true;
  return (
    <>
      <Row>
        <div>
          <label htmlFor="agents-titles">Session titles</label>
          <div id="agents-titles-note" className={styles["row-note"]}>
            Show each run&apos;s title; kept on this computer, hidden from privacy semi up
          </div>
        </div>
        <Toggle
          id="agents-titles"
          aria-describedby="agents-titles-note"
          label="Session titles"
          externalLabel
          checked={titles}
          disabled={busy || projects === null}
          onCheckedChange={(on) => {
            if (on) void setTitles(true);
            else setConfirming(true);
          }}
        />
      </Row>
      <div className={styles["projects"]}>
        {hidden ? (
          <>
            <span>Projects</span>
            <p className={styles["row-note"]}>Turn privacy off to see and edit project names.</p>
          </>
        ) : projects === null || list.length === 0 ? (
          <>
            <span>Projects</span>
            <p className={styles["row-note"]}>{projects === null ? "—" : "No projects yet."}</p>
          </>
        ) : (
          <ProjectsList
            projects={projects}
            onProblem={(text) => {
              setMessage(text === null ? null : { text, problem: true });
            }}
          />
        )}
        {!hidden && projects !== null && projects.total > list.length && (
          <p className={styles["row-note"]}>
            The {String(list.length)} most recent of {String(projects.total)}.
          </p>
        )}
      </div>
      {message !== null && (
        <p
          role={message.problem ? "alert" : "status"}
          className={styles[message.problem ? "agents-problem" : "row-note"]}
        >
          {message.text}
        </p>
      )}
      {confirming && (
        <TitlesOffDialog
          onConfirm={() => setTitles(false)}
          onCancel={() => {
            setConfirming(false);
          }}
        />
      )}
    </>
  );
}

/* --- CS (stage 5.1): side sessions in Your turn ------------------------------------------------------------------ */

const SIDE_NOTE_ID = "agents-side-sessions-note";
export const SIDE_SESSIONS_NOTE =
  "Sessions another Claude session started report back to it, so they stay out of Your turn unless that session had already closed. Approvals and failures still show.";

/** Settings → Agents data → "Show side sessions in Your turn" (off by default). Off, a session another session started is
 * left out of Your turn and its "finished" toasts when that parent session was open as it finished; on, it is listed like
 * any other. The needs-you count and the badge never held Your turn rows, so they do not change either way. A boolean,
 * so it is shown and changed at every privacy level. */
function SideSessionsRow({ projects }: { projects: AgentsProjects | null }) {
  const client = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ text: string; problem: boolean } | null>(null);
  const change = async (on: boolean) => {
    setBusy(true);
    setMessage(null);
    try {
      await changeAgentsSettings({ side_sessions: on });
      await invalidateAgentsQueries(client);
      setMessage({
        text: on ? "Side sessions are listed in Your turn." : "Side sessions are left out of Your turn.",
        problem: false,
      });
    } catch (error: unknown) {
      setMessage({ text: changeProblem(error), problem: true });
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <Row>
        <div>
          <label htmlFor="agents-side-sessions">Show side sessions in Your turn</label>
          <div id={SIDE_NOTE_ID} className={styles["row-note"]}>
            {SIDE_SESSIONS_NOTE}
          </div>
        </div>
        <Toggle
          id="agents-side-sessions"
          aria-describedby={SIDE_NOTE_ID}
          label="Show side sessions in Your turn"
          externalLabel
          checked={projects?.side_sessions ?? false}
          disabled={busy || projects === null}
          onCheckedChange={(on) => void change(on)}
        />
      </Row>
      {message !== null && (
        <p
          role={message.problem ? "alert" : "status"}
          className={styles[message.problem ? "agents-problem" : "row-note"]}
        >
          {message.text}
        </p>
      )}
    </>
  );
}

/* --- A7: start the collector at logon ---------------------------------------------------------------------------- */

export const AUTOSTART_KEY = ["agents-autostart"] as const;
const AUTOSTART_NOTE_ID = "agents-autostart-note";
const AUTOSTART_NOTE = "Runs in the background at logon; uses under 1 % CPU";

const PROBLEM_TEXT: Record<AutostartStatus["problems"][number], string> = {
  disabled: "it is disabled in the Task Scheduler",
  "settings changed": "its settings were changed outside the dashboard",
  "interpreter missing": "its Python was moved or removed",
  "interpreter changed": "it uses a different Python",
  "module missing": "the app's folder has moved",
  "working folder changed": "it points at another folder",
  "arguments changed": "it uses an older command",
  "no logon trigger": "it has no logon trigger",
  "runs elevated": "it runs elevated",
  "other user": "it belongs to another user",
  "restart task missing": "its restart task is missing",
  "restart task changed": "its restart task is out of date",
  "task not ours": "it was not made by the dashboard",
  "watchdog interval old": "it uses the older 10-minute restart check (Repair updates it)",
};

/** The switch's state as one sentence (fixed text; problems by their labels only). */
export function autostartLine(status: AutostartStatus): { text: string; problem: boolean } {
  if (status.state === "error")
    return { text: "The Task Scheduler could not be read, so the state is unknown.", problem: true };
  if (status.problems.length > 0)
    return {
      text: `The logon task is out of date: ${status.problems.map((p) => PROBLEM_TEXT[p]).join(", ")}.`,
      problem: true,
    };
  if (status.others_stale > 0) {
    const n = status.others_stale;
    return {
      text: `${n === 1 ? "An older copy" : `${String(n)} older copies`} of the app left a logon task that can no longer run.`,
      problem: true,
    };
  }
  if (status.state === "on")
    return {
      text: `On: the collector starts at each logon.${ON_COLLECTOR_TEXT[status.collector]}`,
      problem: false,
    };
  return { text: "Off.", problem: false };
}

const ON_COLLECTOR_TEXT: Record<AutostartStatus["collector"], string> = {
  running: "",
  not_running: " It is not running now.",
  unverified: " Whether it is running now could not be checked.",
};

const RESULT_TEXT: Record<string, { text: string; problem: boolean }> = {
  on: { text: "On. The collector starts at your next logon.", problem: false },
  "already on": { text: "On. The collector starts at your next logon.", problem: false },
  off: { text: "Off. The logon task was removed.", problem: false },
  "already off": { text: "Off.", problem: false },
  stopped: { text: "Off. The logon task was removed and the collector stopped.", problem: false },
  "stop not confirmed": {
    text: "The logon task was removed, but the collector did not confirm it stopped.",
    problem: true,
  },
  "unverified collector left running": {
    text: "The logon task was removed. Something answers on the collector's port but could not be verified, so it was left alone.",
    problem: true,
  },
  "on, unverified": {
    text: "The logon task was registered again, but it does not read back as expected. Try Repair.",
    problem: true,
  },
  repaired: { text: "Repaired.", problem: false },
  "nothing to repair": { text: "Nothing needed repair.", problem: false },
  started: { text: "The collector is running.", problem: false },
  "start requested": { text: "Start requested; the collector has not answered yet.", problem: true },
  "already running": { text: "The collector is already running.", problem: false },
};

/** Why an action failed, as a short fixed clause (for a partly done change). */
const PARTIAL_REASON: Record<string, string> = {
  "autostart denied": "Windows refused (access denied)",
  "autostart mismatch": "the task did not read back as expected",
  "autostart failed": "the Task Scheduler failed",
};

const PARTIAL_TEXT: Record<AutostartAction, string> = {
  disable: "The collector was stopped, but the logon task could not be removed",
  repair: "Some of the repair was done, but not all of it",
  enable: "A logon task was registered but could not be removed again; turn the switch off to remove it",
  start: "The collector was started, but not confirmed",
};

/** A failed switch action as one fixed sentence; a partly done one says what did happen. */
export function autostartProblem(error: unknown, action?: AutostartAction): string {
  if (error instanceof PartialChangeError && action !== undefined) {
    const reason = PARTIAL_REASON[error.error ?? ""] ?? "the Task Scheduler failed";
    return `${PARTIAL_TEXT[action]}: ${reason}.`;
  }
  if (error instanceof ApiError) {
    switch (error.error) {
      case "autostart denied":
        return "Windows refused the change (access denied). Nothing was changed.";
      case "autostart not ours":
        return "A logon task with this name was not made by the dashboard. Nothing was changed.";
      case "autostart off":
        return "Turn the switch on first.";
      case "autostart stale":
        return "The logon task is out of date. Repair it first.";
      case "autostart mismatch":
        return "The new logon task did not read back as expected, so it was removed again. Nothing was changed.";
      case "autostart unavailable":
        return "The switch is not available here.";
      case "collector unverified":
      case UNVERIFIED:
        return "The answer could not be verified, so the change may not have happened.";
      case "no signer":
      case "agents unavailable":
        return "Agents data needs the app secret: start the collector once, then restart the app.";
      case "timeout":
        return "The backend did not answer in time. Check the switch again.";
      default:
        break;
    }
  }
  return "The Task Scheduler could not be reached. Nothing was changed.";
}

const CONFIRM_TEXT = {
  enable: {
    title: "Start the collector at logon?",
    text:
      "Adds a scheduled task for your Windows account only (no admin rights) that starts the collector in the " +
      "background each time you log on, with no window. It reads your agents' files and keeps a privacy-reduced record " +
      "on this computer. You can turn it off here at any time.",
    button: "Turn on",
    busy: "Turning on…",
  },
  disable: {
    title: "Stop starting the collector at logon?",
    text:
      "The logon task is removed and the running collector is stopped. Agents data stops updating until the " +
      "collector is started again.",
    button: "Turn off with Windows Hello", // 5.2 AS: off needs Hello (on does not: it starts watching, never stops it)
    busy: "Waiting for Windows Hello…",
  },
} as const;

/** 5.2 AS: a Hello "no" leaves the logon task as it was. */
export const AUTOSTART_HELLO_REFUSED_TEXT = "Windows Hello did not approve turning this off. It is still on.";
/** The collector checks the Hello answer, so it must be running to turn the switch off. */
export const AUTOSTART_OFF_COLLECTOR_DOWN_TEXT =
  "The collector is not running, so Windows Hello can't confirm turning this off. Start it now, then turn it off (or, if it won't start, delete the task whose name starts with MissionControl-AgentsCollector- in Task Scheduler).";

function AutostartDialog({
  action,
  onConfirm,
  onCancel,
}: {
  action: "enable" | "disable";
  onConfirm: () => Promise<void>;
  onCancel: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const words = CONFIRM_TEXT[action];
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open && !busy) onCancel();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={dialogStyles["overlay"]} />
        <Dialog.Content className={dialogStyles["dialog"]}>
          <Dialog.Title className={dialogStyles["dialogTitle"]}>{words.title}</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>{words.text}</Dialog.Description>
          {action === "disable" && <p className={styles["row-note"]}>{HELLO_GATE_NOTE}</p>}
          <div className={dialogStyles["dialogButtons"]}>
            <Button onClick={onCancel} disabled={busy}>
              Cancel
            </Button>
            <Button
              variant="primary"
              disabled={busy}
              onClick={() => {
                setBusy(true);
                void onConfirm();
              }}
            >
              {busy ? words.busy : words.button}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/** Settings → Agents data → "Start the collector at logon" (A7). Off until the user turns it on; asks first both ways;
 * offers "Start it now" when on and the collector is not running, and "Repair" when the logon task is out of date. */
function AutostartRow() {
  const client = useQueryClient();
  const query = useQuery({
    queryKey: AUTOSTART_KEY,
    queryFn: ({ signal }) => fetchAutostart(signal),
    retry: false,
    refetchOnWindowFocus: false,
  });
  const [confirming, setConfirming] = useState<"enable" | "disable" | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ text: string; problem: boolean } | null>(null);
  const status = query.data;
  const run = async (action: AutostartAction) => {
    setBusy(true);
    setMessage(null);
    try {
      // 5.2 AS: turning it off asks Windows Hello first (nothing changes before the collector checks the answer)
      const hello = action === "disable" ? await approveWithHello("autostart_off") : undefined;
      const result = await changeAutostart(action, hello);
      if (result.status !== null) client.setQueryData(AUTOSTART_KEY, result.status);
      else await client.invalidateQueries({ queryKey: AUTOSTART_KEY });
      await client.invalidateQueries({ queryKey: ["agents-health"] });
      setMessage(RESULT_TEXT[result.note] ?? { text: "Done.", problem: false });
    } catch (error: unknown) {
      const hello =
        action !== "disable"
          ? null
          : error instanceof ApiError && error.error === "collector down"
            ? AUTOSTART_OFF_COLLECTOR_DOWN_TEXT
            : helloGateProblem(error, AUTOSTART_HELLO_REFUSED_TEXT);
      setMessage({ text: hello ?? autostartProblem(error, action), problem: true });
      await client.invalidateQueries({ queryKey: AUTOSTART_KEY });
    } finally {
      setBusy(false);
      setConfirming(null);
    }
  };
  const line = status === undefined ? null : autostartLine(status);
  const notOurs = status?.problems.includes("task not ours") ?? false;
  const canRepair =
    status !== undefined &&
    !notOurs &&
    status.state !== "error" &&
    (status.problems.length > 0 || status.others_stale > 0);
  // this checkout's own task, registered and current (not merely "on" overall), and nothing answering now
  const canStart = status?.current === true && status.collector === "not_running";
  return (
    <>
      <Row>
        <div>
          <label htmlFor="agents-autostart">Start the collector at logon</label>
          <div id={AUTOSTART_NOTE_ID} className={styles["row-note"]}>
            {AUTOSTART_NOTE}
          </div>
        </div>
        <Toggle
          id="agents-autostart"
          aria-describedby={AUTOSTART_NOTE_ID}
          label="Start the collector at logon"
          externalLabel
          checked={status?.registered === true}
          disabled={busy || status === undefined || status.state === "error" || notOurs}
          onCheckedChange={(on) => {
            setMessage(null);
            setConfirming(on ? "enable" : "disable");
          }}
        />
      </Row>
      <div>
        {query.isPending ? (
          <p className={styles["row-note"]}>Checking the logon task…</p>
        ) : query.isError ? (
          <p role="alert" className={styles["agents-problem"]}>
            {autostartProblem(query.error)}
          </p>
        ) : (
          line !== null && <p className={styles[line.problem ? "agents-problem" : "row-note"]}>{line.text}</p>
        )}
        {status?.in_worktree === true && (
          <p className={styles["row-note"]}>
            This is a development copy (a git worktree): its logon task would run this copy&apos;s code.
          </p>
        )}
        {(canStart || canRepair) && (
          <span className={styles["project-actions"]}>
            {canStart && (
              <Button onClick={() => void run("start")} disabled={busy}>
                Start it now
              </Button>
            )}
            {canRepair && (
              <Button onClick={() => void run("repair")} disabled={busy}>
                Repair
              </Button>
            )}
          </span>
        )}
        {message !== null && (
          <p
            role={message.problem ? "alert" : "status"}
            className={styles[message.problem ? "agents-problem" : "row-note"]}
          >
            {message.text}
          </p>
        )}
      </div>
      {confirming !== null && (
        <AutostartDialog
          action={confirming}
          onConfirm={() => run(confirming)}
          onCancel={() => {
            setConfirming(null);
          }}
        />
      )}
    </>
  );
}

/** A3d: the enterprise Claude install as a source: watching N sessions, not found, or unknown (collector not running). */
export function enterpriseText(health: AgentsHealth | null): { tone: StatusTone; text: string } {
  const entry = health?.collector_detail?.instances?.["claude-code-3p"];
  if (entry === undefined) return { tone: "muted", text: "Unknown" };
  if (entry.state === "off") return { tone: "muted", text: "Off" }; // no LOCALAPPDATA: nothing to watch
  if (entry.state !== "watching") return { tone: "muted", text: "Not found" };
  const sessions = entry.sessions ?? 0;
  const skipped = entry.skipped ?? 0;
  const text = `Watching ${String(sessions)} ${sessions === 1 ? "session" : "sessions"}`;
  return { tone: "ok", text: skipped > 0 ? `${text} (${String(skipped)} older skipped)` : text };
}

function EnterpriseRow({ health }: { health: AgentsHealth | null }) {
  const status = enterpriseText(health);
  return (
    <Row>
      <div>
        <span>Claude (enterprise)</span>
        <div className={styles["row-note"]}>The Claude-3p install: agent-mode sessions, API-billed</div>
      </div>
      <StatusPill tone={status.tone}>{status.text}</StatusPill>
    </Row>
  );
}

/** Settings → Agents data: the collector's status, the store's size and event count, titles and project names (A3b),
 * the wipe, the cost note. */
export function AgentsData() {
  const health = useSource("agents-health");
  const projects = useSource("agents-projects");
  const [confirming, setConfirming] = useState(false);
  const [done, setDone] = useState<string | null>(null);
  const data = health.data;
  const collector = data === null ? null : COLLECTOR_TEXT[data.collector];
  return (
    <Card header={{ title: "Agents data" }} className={styles["settings-card"] ?? ""}>
      <Row>
        <span>Collector</span>
        {collector === null ? (
          <StatusPill tone="muted">{health.status === "unavailable" ? "Unavailable" : "Waiting"}</StatusPill>
        ) : (
          <StatusPill tone={collector.tone}>{collector.text}</StatusPill>
        )}
      </Row>
      <AutostartRow />
      <EnterpriseRow health={data} />
      <Row>
        <span>Stored events</span>
        <span className="mono">
          {data === null ? "—" : data.store.present ? compact(data.store.events) : "none yet"}
        </span>
      </Row>
      <Row>
        <span>Store size</span>
        <span className="mono">
          {data === null || !data.store.present ? "—" : storeSize(data.store.bytes)}
        </span>
      </Row>
      <NamingRows projects={projects.data} />
      <SideSessionsRow projects={projects.data} />
      <Row>
        <div>
          <span>Wipe agents data</span>
          <div className={styles["row-note"]}>
            Deletes the stored events, totals and ended launches; can&apos;t be undone
          </div>
        </div>
        <Button
          onClick={() => {
            setDone(null);
            setConfirming(true);
          }}
        >
          Wipe…
        </Button>
      </Row>
      {done !== null && (
        <p role="status" className={styles["row-note"]}>
          {done}
        </p>
      )}
      <p className={styles["row-note"]}>
        {data?.cost_note ?? "Costs are estimates from list prices, not bills."}
      </p>
      {confirming && (
        <WipeDialog
          onDone={(text) => {
            setConfirming(false);
            setDone(text);
          }}
          onCancel={() => {
            setConfirming(false);
          }}
        />
      )}
    </Card>
  );
}
