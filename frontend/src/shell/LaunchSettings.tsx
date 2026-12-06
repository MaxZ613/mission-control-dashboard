import { useQueryClient } from "@tanstack/react-query";
import { useId, useState, type ReactNode, type SyntheticEvent } from "react";
import {
  changeLaunchSettings,
  cleanLabel,
  LAUNCH_OPTIONS_KEY,
  LAUNCHES_KEY,
  prepareLaunch,
  prepareSettingsChange,
  type LaunchSettings as Settings,
  type LaunchSettingsChange,
  type Prepared,
  type PreparedSettings,
} from "@/api/agents";
import { ApiError } from "@/api/client";
import { LAUNCHES_INTERVAL_MS, useLaunches } from "@/agents/launch";
import { LaunchDialog, launchProblem } from "@/agents/LaunchDialog";
import { SettingsHelloDialog } from "@/agents/SettingsHelloDialog";
import { useSettings } from "@/settings";
import { Button, Card, Toggle } from "@/ui";
import launchStyles from "./launch.module.css";
import styles from "./shell.module.css";

/*
 * B7: Settings → Launch. The limits (runs at once, the wall-clock limit per run, the cost-rate alert threshold), the ref
 * templates are read from, the launch repos, and a plain "Launch smoke test" button (B8 replaces it with the launch
 * dialog): prepare → the summary → Windows Hello (B1) → commit. Every change goes through the collector, which checks it
 * again; nothing here reaches a prompt (the smoke template takes no params).
 */

/** The collector runs inside a job that launched runs can't leave (the autostart task's, say): they end with it. */
export const NESTED_TEXT =
  "The collector runs inside a Windows job that launched runs can't leave, so ending the collector's task may end " +
  "them too.";

type Message = { text: string; problem: boolean } | null;

function Line({ message }: { message: Message }) {
  if (message === null) return null;
  return (
    <p
      role={message.problem ? "alert" : "status"}
      className={styles[message.problem ? "agents-problem" : "row-note"]}
    >
      {message.text}
    </p>
  );
}

export const HELLO_SAVED_TEXT = "Saved with Windows Hello.";

/** One settings change: sends it, refreshes the launches answer, says how it went. B8a H2: a change the collector says
 * needs Windows Hello (403 "hello required") is prepared instead and approved in a dialog (`dialog`, rendered by the
 * caller); it is saved only by that dialog's commit. */
function useChange() {
  const client = useQueryClient();
  const privacy = useSettings((s) => s.privacy);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<Message>(null);
  const [hello, setHello] = useState<{ prepared: PreparedSettings; done: string } | null>(null);
  const finish = async (result: { text: string; problem: boolean }) => {
    // the outcome shows once the list is read again (and the buttons work again at the same moment)
    await client.invalidateQueries({ queryKey: [LAUNCHES_KEY] });
    // b9b F4 (planner code review): the launch dialog's templates and briefs depend on the ref and the repos
    void client.invalidateQueries({ queryKey: [LAUNCH_OPTIONS_KEY] });
    setMessage(result);
    setBusy(false);
  };
  const send = async (change: LaunchSettingsChange, done: string): Promise<boolean> => {
    setBusy(true);
    setMessage(null);
    let result: { text: string; problem: boolean };
    try {
      await changeLaunchSettings(change);
      result = { text: done, problem: false };
    } catch (error: unknown) {
      if (error instanceof ApiError && error.status === 403 && error.error === "hello required") {
        try {
          setHello({ prepared: await prepareSettingsChange(change, privacy), done });
          return false; // (busy until the dialog closes)
        } catch (prepareError: unknown) {
          result = { text: launchProblem(prepareError, "The change was not saved."), problem: true };
        }
      } else result = { text: launchProblem(error, "The change was not saved."), problem: true };
    }
    await finish(result);
    return !result.problem;
  };
  const dialog: ReactNode =
    hello === null ? null : (
      <SettingsHelloDialog
        prepared={hello.prepared}
        onClose={() => {
          setHello(null);
          void finish({ text: "Not saved.", problem: false });
        }}
        onSaved={() => {
          const text = `${hello.done} ${HELLO_SAVED_TEXT}`;
          setHello(null);
          void finish({ text, problem: false });
        }}
      />
    );
  return { busy, message, send, dialog };
}

/** Stage 4 A1 (the user's decision, 2026-11-22): a tighter limit or a removed repo needs Windows Hello too, so each
 * save re-signs the approval and a program editing the settings file can't widen them back without it. */
export const LIMITS_HELLO_TEXT = "Saving new limits, tighter or looser, needs Windows Hello.";
export const REPOS_HELLO_TEXT = "Adding, renaming or removing a repo needs Windows Hello.";

function Limits({ settings }: { settings: Settings }) {
  const id = useId();
  const { busy, message, send, dialog } = useChange();
  const [runs, setRuns] = useState(String(settings.max_runs));
  const [minutes, setMinutes] = useState(String(Math.round(settings.wall_s / 60)));
  const [cost, setCost] = useState(String(settings.cost_per_hour));
  // B9a (B8a's found-not-fixed item): a change saved here or elsewhere resets the fields to what is stored. Done while
  // rendering when the saved values change, not by a key: a remount would also drop "Limits saved." (B7 keyed it by a
  // constant, so the fields never reset at all)
  const saved = `${String(settings.max_runs)}/${String(settings.wall_s)}/${String(settings.cost_per_hour)}`;
  const [shown, setShown] = useState(saved);
  if (shown !== saved) {
    setShown(saved);
    setRuns(String(settings.max_runs));
    setMinutes(String(Math.round(settings.wall_s / 60)));
    setCost(String(settings.cost_per_hour));
  }
  const [runsMin, runsMax] = settings.bounds.max_runs;
  const [wallMin, wallMax] = settings.bounds.wall_s;
  const [costMin, costMax] = settings.bounds.cost_per_hour;
  const runsN = Number(runs);
  const wallN = Number(minutes) * 60;
  const costN = Number(cost);
  const runsOk = Number.isInteger(runsN) && runsN >= runsMin && runsN <= runsMax;
  const wallOk =
    Number.isInteger(Number(minutes)) && minutes.trim() !== "" && wallN >= wallMin && wallN <= wallMax;
  const costOk = cost.trim() !== "" && Number.isFinite(costN) && costN >= costMin && costN <= costMax;
  // A1: every limits save needs Windows Hello, so the same values again would ask for Hello over nothing
  const unchanged =
    runsN === settings.max_runs && wallN === settings.wall_s && costN === settings.cost_per_hour;
  const submit = (event: SyntheticEvent) => {
    event.preventDefault();
    if (!runsOk || !wallOk || !costOk || unchanged) return;
    void send({ limits: { max_runs: runsN, wall_s: wallN, cost_per_hour: costN } }, "Limits saved.");
  };
  return (
    <form className={launchStyles["block"]} onSubmit={submit} noValidate aria-labelledby={`${id}-h`}>
      <h3 id={`${id}-h`}>Limits</h3>
      <div className={launchStyles["fields"]}>
        <label className={launchStyles["field"]}>
          Runs at once ({runsMin}–{runsMax})
          <input
            className={launchStyles["input"]}
            inputMode="numeric"
            value={runs}
            aria-invalid={!runsOk}
            onChange={(e) => {
              setRuns(e.target.value);
            }}
          />
        </label>
        <label className={launchStyles["field"]}>
          Minutes per run ({Math.ceil(wallMin / 60)}–{Math.floor(wallMax / 60)})
          <input
            className={launchStyles["input"]}
            inputMode="numeric"
            value={minutes}
            aria-invalid={!wallOk}
            onChange={(e) => {
              setMinutes(e.target.value);
            }}
          />
        </label>
        <label className={launchStyles["field"]}>
          Cost alert above $/hour
          <input
            className={launchStyles["input"]}
            inputMode="decimal"
            value={cost}
            aria-invalid={!costOk}
            onChange={(e) => {
              setCost(e.target.value);
            }}
          />
        </label>
      </div>
      <p className={styles["row-note"]}>
        A launch past the runs limit is refused, never queued. A run is stopped at its time limit. The cost
        alert never stops a run. {LIMITS_HELLO_TEXT}
      </p>
      <div className={launchStyles["actions"]}>
        <Line message={message} />
        <Button type="submit" disabled={busy || !runsOk || !wallOk || !costOk || unchanged}>
          Save limits
        </Button>
      </div>
      {dialog}
    </form>
  );
}

function TemplateRef({ settings }: { settings: Settings }) {
  const id = useId();
  const { busy, message, send, dialog } = useChange();
  const [ref, setRef] = useState(settings.template_ref ?? "");
  // b9b F3 (planner code review): a saved ref resets the field while rendering, like Limits. A key on the ref remounted
  // the form at the save, which dropped "Template ref saved."
  const [shown, setShown] = useState(settings.template_ref);
  if (shown !== settings.template_ref) {
    setShown(settings.template_ref);
    setRef(settings.template_ref ?? "");
  }
  const submit = (event: SyntheticEvent) => {
    event.preventDefault();
    const value = ref.trim();
    void send({ template_ref: value === "" ? null : value }, "Template ref saved.");
  };
  return (
    <form className={launchStyles["block"]} onSubmit={submit} noValidate aria-labelledby={`${id}-h`}>
      <h3 id={`${id}-h`}>Templates</h3>
      <p className={styles["row-note"]}>
        Launch templates and job templates are files in Mission Control&apos;s own repository
        (pipeline-templates/ and pipeline-templates/jobs/). To add one, commit a file there; this setting only
        picks which commit they are read from.
      </p>
      <label className={launchStyles["field"]} htmlFor={`${id}-ref`}>
        Read templates at this git ref (empty: HEAD)
      </label>
      <input
        id={`${id}-ref`}
        className={launchStyles["input"]}
        value={ref}
        placeholder="main"
        autoComplete="off"
        spellCheck={false}
        onChange={(e) => {
          setRef(e.target.value);
        }}
      />
      <div className={launchStyles["actions"]}>
        <Line message={message} />
        <Button type="submit" disabled={busy}>
          Save ref
        </Button>
      </div>
      {dialog}
    </form>
  );
}

function RepoRow({
  repo,
  change,
}: {
  repo: Settings["repos"][number];
  change: ReturnType<typeof useChange>;
}) {
  const [name, setName] = useState(repo.name ?? "");
  const [removing, setRemoving] = useState(false);
  const clean = cleanLabel(name);
  const label = repo.name ?? repo.id;
  return (
    <li className={launchStyles["repo"]}>
      <div>
        <input
          className={launchStyles["input"]}
          aria-label={`Name of ${label}`}
          value={name}
          aria-invalid={clean === null}
          onChange={(e) => {
            setName(e.target.value);
          }}
        />
        <div className={launchStyles["path"]} title={repo.path ?? undefined}>
          {repo.path}
        </div>
      </div>
      <div className={launchStyles["actions"]}>
        <Button
          disabled={change.busy || clean === null || clean === repo.name}
          onClick={() => {
            if (clean !== null) void change.send({ repo_rename: { id: repo.id, name: clean } }, "Renamed.");
          }}
        >
          Rename
        </Button>
        {removing ? (
          <Button
            variant="primary"
            disabled={change.busy}
            onClick={() => {
              void change.send({ repo_remove: { id: repo.id } }, "Removed from the launch repos.");
            }}
          >
            Confirm remove
          </Button>
        ) : (
          <Button
            disabled={change.busy}
            aria-label={`Remove ${label}`}
            onClick={() => {
              setRemoving(true);
            }}
          >
            Remove
          </Button>
        )}
      </div>
    </li>
  );
}

function Repos({ settings }: { settings: Settings }) {
  const id = useId();
  const change = useChange();
  const [path, setPath] = useState("");
  const [name, setName] = useState("");
  const clean = cleanLabel(name);
  const full = settings.repos.length >= settings.bounds.repos;
  const add = async (event: SyntheticEvent) => {
    event.preventDefault();
    if (clean === null || path.trim() === "") return;
    if (await change.send({ repo_add: { path: path.trim(), name: clean } }, "Added to the launch repos.")) {
      setPath("");
      setName("");
    }
  };
  return (
    <div className={launchStyles["block"]}>
      <h3 id={`${id}-h`}>Launch repos</h3>
      <p className={styles["row-note"]}>
        The repositories a launch may start in (at most {settings.bounds.repos}). Each launch gets a new
        worktree and branch there; nothing is removed automatically. {REPOS_HELLO_TEXT}
      </p>
      {settings.repos.length === 0 ? (
        <p className={styles["row-note"]}>None yet.</p>
      ) : (
        <ul className={launchStyles["repos"]} aria-labelledby={`${id}-h`}>
          {settings.repos.map((repo) => (
            <RepoRow key={repo.id} repo={repo} change={change} />
          ))}
        </ul>
      )}
      <form className={launchStyles["fields"]} onSubmit={(e) => void add(e)} noValidate>
        <label className={launchStyles["field"]}>
          Folder (a git repository&apos;s top level)
          <input
            className={launchStyles["input"]}
            value={path}
            placeholder={"C:\\code\\my-project"}
            autoComplete="off"
            spellCheck={false}
            onChange={(e) => {
              setPath(e.target.value);
            }}
          />
        </label>
        <label className={launchStyles["field"]}>
          Name
          <input
            className={launchStyles["input"]}
            value={name}
            aria-invalid={name !== "" && clean === null}
            autoComplete="off"
            onChange={(e) => {
              setName(e.target.value);
            }}
          />
        </label>
        <div className={launchStyles["actions"]}>
          <Button type="submit" disabled={change.busy || full || clean === null || path.trim() === ""}>
            Add repo
          </Button>
        </div>
      </form>
      <Line message={change.message} />
      {change.dialog}
    </div>
  );
}

/** B8a H1: settings that carry no valid Hello approval (edited outside the app, or saved before B8a) launch nothing. */
export const UNAPPROVED_TEXT =
  "These launch settings are not approved with Windows Hello (edited outside the app, or saved by an older version). " +
  "Nothing launches until you approve them.";

function Approval() {
  const change = useChange();
  return (
    <div className={launchStyles["block"]} data-settings-unapproved="">
      <p role="alert" className={styles["agents-problem"]}>
        {UNAPPROVED_TEXT}
      </p>
      <div className={launchStyles["actions"]}>
        <Line message={change.message} />
        <Button
          variant="primary"
          disabled={change.busy}
          onClick={() => void change.send({ approve: "current" }, "Approved.")}
        >
          Review and approve
        </Button>
      </div>
      {change.dialog}
    </div>
  );
}

function SmokeTest({ settings, presence }: { settings: Settings; presence: boolean }) {
  const client = useQueryClient();
  const privacy = useSettings((s) => s.privacy);
  const id = useId();
  const [repo, setRepo] = useState(settings.repos[0]?.id ?? "");
  const [busy, setBusy] = useState(false);
  const [prepared, setPrepared] = useState<Prepared | null>(null);
  const [message, setMessage] = useState<Message>(null);
  const chosen = settings.repos.some((r) => r.id === repo) ? repo : (settings.repos[0]?.id ?? "");
  const prepare = async () => {
    setBusy(true);
    setMessage(null);
    try {
      setPrepared(
        await prepareLaunch({ template_id: "smoke", repo: chosen, model: "haiku", params: {}, privacy }),
      );
    } catch (error: unknown) {
      setMessage({ text: launchProblem(error, "The smoke test could not be prepared."), problem: true });
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className={launchStyles["block"]}>
      <h3>Smoke test</h3>
      <p className={styles["row-note"]}>
        Starts the committed smoke template (pipeline-templates/smoke.json) in the chosen repo (haiku, a few
        turns, no command tools): it writes one small file in its own worktree. Every launch needs Windows
        Hello.
      </p>
      {settings.repos.length > 1 && (
        <label className={launchStyles["field"]} htmlFor={`${id}-repo`}>
          Repo
          <select
            id={`${id}-repo`}
            className={launchStyles["input"]}
            value={chosen}
            onChange={(e) => {
              setRepo(e.target.value);
            }}
          >
            {settings.repos.map((r) => (
              <option key={r.id} value={r.id}>
                {r.name ?? r.id}
              </option>
            ))}
          </select>
        </label>
      )}
      <div className={launchStyles["actions"]}>
        <Line message={message} />
        <Button disabled={busy || chosen === ""} onClick={() => void prepare()}>
          {busy ? "Preparing…" : "Launch smoke test"}
        </Button>
      </div>
      {prepared !== null && (
        <LaunchDialog
          title="Launch the smoke test?"
          prepared={prepared}
          presence={presence && prepared.presence}
          onClose={() => {
            setPrepared(null);
          }}
          onStarted={() => {
            setPrepared(null);
            setMessage({ text: "Started. It shows on the Agents page under Launched.", problem: false });
            void client.invalidateQueries({ queryKey: [LAUNCHES_KEY] });
          }}
        />
      )}
    </div>
  );
}

/** B8c: the "allow launch requests" switch. On needs Windows Hello (an agent may then ASK for a launch; each one still
 * needs its own Hello approval); off never does, and ends the open requests. */
export const REQUESTS_NOTE_TEXT =
  "An agent can ask for a launch (tools/request_launch.py). It shows on the Agents page under Launch requests; " +
  "nothing runs until you review it and approve it with Windows Hello. Turning this on needs Windows Hello too.";
export const REQUESTS_UNAPPROVED_TEXT =
  "Requests are on in the settings file, but that is not approved with Windows Hello, so agents can't ask yet.";
/** (second review L5) A signed approval can't be lowered without Hello, so "off" is not locked until the next one. */
export const REQUESTS_OFF_UNLOCKED_TEXT =
  "Off now, but not locked: your last Windows Hello approval still allows requests, so a program that can edit the " +
  "settings file could turn them back on. Your next settings change approved with Windows Hello locks this off.";

function Requests({ settings, on }: { settings: Settings; on: boolean }) {
  const id = useId();
  const { busy, message, send, dialog } = useChange();
  return (
    <div className={launchStyles["block"]} data-launch-requests-setting="">
      <div className={launchStyles["actions"]}>
        <div>
          <label htmlFor={`${id}-requests`}>Allow launch requests</label>
          <div id={`${id}-note`} className={styles["row-note"]}>
            {REQUESTS_NOTE_TEXT}
          </div>
        </div>
        <Toggle
          id={`${id}-requests`}
          aria-describedby={`${id}-note`}
          label="Allow launch requests"
          externalLabel
          disabled={busy}
          checked={settings.requests}
          onCheckedChange={(checked) => {
            void send(
              { requests: checked },
              checked ? "Launch requests are on." : "Launch requests are off; open requests were ended.",
            );
          }}
        />
      </div>
      {settings.requests && !on && <p className={styles["row-note"]}>{REQUESTS_UNAPPROVED_TEXT}</p>}
      {!settings.requests && settings.requests_in_approval && (
        <div className={launchStyles["actions"]}>
          <p className={styles["row-note"]} data-requests-off-unlocked="">
            {REQUESTS_OFF_UNLOCKED_TEXT}
          </p>
          {/* stage 4 A1 review R2: lock it now (re-approve the current state) instead of waiting for a change */}
          <Button
            disabled={busy}
            onClick={() => void send({ approve: "current" }, "Launch requests are locked off.")}
          >
            Lock with Windows Hello
          </Button>
        </div>
      )}
      <Line message={message} />
      {dialog}
    </div>
  );
}

/** Settings → Launch. `active` (b9b F5): the tab is the one shown; a hidden tab reads the list once, never every 5 s. */
export function LaunchSettings({ active = true }: { active?: boolean }) {
  const privacy = useSettings((s) => s.privacy);
  const query = useLaunches(privacy, true, active ? LAUNCHES_INTERVAL_MS : false);
  const data = query.data;
  return (
    <Card header={{ title: "Launch" }} className={styles["settings-card"] ?? ""}>
      {data === undefined ? (
        query.isError ? (
          <p role="alert" className={styles["agents-problem"]}>
            {launchProblem(query.error, "The launch settings could not be read.")}
          </p>
        ) : (
          <p className={styles["row-note"]}>Reading the launch settings…</p>
        )
      ) : (
        <>
          {data.collector === "down" && (
            <p className={styles["row-note"]}>The collector is not running: changes need it.</p>
          )}
          {data.breakaway === "not allowed" && <p className={styles["row-note"]}>{NESTED_TEXT}</p>}
          {data.settings.status === "invalid" && (
            <p className={styles["agents-problem"]}>
              The launch settings file could not be read: the defaults apply.
            </p>
          )}
          {data.settings_approved === false && <Approval />}
          <Limits settings={data.settings} />
          <TemplateRef settings={data.settings} />
          <Requests settings={data.settings} on={data.requests_on} />
          {privacy === "off" ? (
            <>
              <Repos settings={data.settings} />
              <SmokeTest settings={data.settings} presence={data.presence} />
            </>
          ) : (
            <p className={styles["row-note"]}>
              Turn privacy off to see and edit the launch repos and to launch.
            </p>
          )}
        </>
      )}
    </Card>
  );
}
