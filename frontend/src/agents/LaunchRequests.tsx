import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import {
  dismissRequests,
  LAUNCHES_KEY,
  prepareFromRequest,
  type AgentRun,
  type AgentsLive,
  type LaunchRequestItem,
  type Prepared,
} from "@/api/agents";
import { useSource } from "@/api/useSource";
import { REQUEST_POLL_MS } from "@/alerts/requestToasts";
import { useSettings } from "@/settings";
import { Button } from "@/ui";
import { duration } from "@/widgets/agents-status/common";
import { ProjectName } from "@/widgets/agents-status/naming";
import { useNow } from "@/widgets/clock";
import { Private, usePrivacy } from "@/widgets/privacy";
import shellStyles from "@/shell/shell.module.css";
import styles from "./agents.module.css";
import own from "./LaunchRequests.module.css";
import { useLaunches } from "./launch";
import { LaunchDialog, launchProblem } from "./LaunchDialog";
import { JobRequestValues } from "./jobs/JobRequestValues";
import { JobsDialog } from "./jobs/JobsDialog";
import { JOB_REQUEST_UNREADABLE_TEXT } from "./jobs/model";
import { useJobRequest } from "./jobs/useJobs";
import { shortRunId } from "./selection";

/*
 * B8c: the Agents page's "Launch requests" group, under Needs you. An agent asked the collector for a launch (its ingest
 * token: any agent of this user has it, so WHO asked is only a claim). Each request holds only what the launch dialog
 * could have picked; Review prepares the normal launch from the request's stored fields and shows the same summary Hello
 * signs (it leads with "Requested by an agent"); Dismiss takes it away. Nothing runs before the Hello approval.
 */

export const REQUESTS_NOTE =
  "An agent asked for these launches. Nothing runs until you review one and approve it with Windows Hello.";
export const UNKNOWN_SESSION_TEXT = "Claims to be an unknown session";
export const NO_SESSION_TEXT = "Names no session";

/** The board's run with that id (live groups, their children, the older runs), or null. */
export function findRun(live: AgentsLive | null, runId: string | null): AgentRun | null {
  if (live === null || runId === null) return null;
  const stack: AgentRun[] = [...live.groups.flatMap((g) => g.runs), ...live.older];
  while (stack.length > 0) {
    const run = stack.pop();
    if (run === undefined) break;
    if (run.run_id === runId) return run;
    stack.push(...run.children);
  }
  return null;
}

/** Who the request says asked: never more than a claim (Draft 2 H8), named under the board's own privacy rules. */
export function Claim({ item, live }: { item: LaunchRequestItem; live: AgentsLive | null }) {
  if (item.claimed_session === null) return <span data-request-claim="none">{NO_SESSION_TEXT}</span>;
  const run = findRun(live, item.claimed_run_id);
  if (run === null) return <span data-request-claim="unknown">{UNKNOWN_SESSION_TEXT}</span>;
  return (
    <span data-request-claim="run">
      Claims to be{" "}
      {run.title !== null ? (
        <Private level="names">{run.title}</Private>
      ) : (
        <ProjectName project={run.project} masked={run.project_masked} projectHash={run.project_hash} />
      )}{" "}
      <span className="mono">({shortRunId(run.run_id)})</span>
    </span>
  );
}

function requestProblem(error: unknown, fallback: string): string {
  return launchProblem(error, fallback);
}

function RequestRow({
  item,
  extraS,
  live,
  presence,
}: {
  item: LaunchRequestItem;
  extraS: number;
  live: AgentsLive | null;
  presence: boolean;
}) {
  const client = useQueryClient();
  const privacy = usePrivacy();
  const [prepared, setPrepared] = useState<Prepared | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const refresh = () => client.invalidateQueries({ queryKey: [LAUNCHES_KEY] });
  // C1b: a job request opens the job form, pre-filled; Review waits for the job facts, and an unreadable one says so
  const jobRead = useJobRequest(item.request_id);
  const jobRequest = jobRead.request;
  const [jobOpen, setJobOpen] = useState(false);
  const review = async () => {
    if (jobRead.state === "reading") return;
    if (jobRead.state === "unreadable") {
      setProblem(JOB_REQUEST_UNREADABLE_TEXT);
      return;
    }
    if (jobRequest !== null) {
      setJobOpen(true);
      return;
    }
    setBusy(true);
    setProblem(null);
    try {
      setPrepared(await prepareFromRequest(item.request_id, privacy));
    } catch (error: unknown) {
      setProblem(requestProblem(error, "The request could not be prepared."));
      void refresh(); // a request refused for good at approval is gone now
    } finally {
      setBusy(false);
    }
  };
  const dismiss = async () => {
    setBusy(true);
    setProblem(null);
    try {
      await dismissRequests({ request_id: item.request_id });
      await refresh();
    } catch (error: unknown) {
      setProblem(requestProblem(error, "The request could not be dismissed. Try again."));
      setBusy(false);
    }
  };
  const label = item.template_id;
  const where = item.repo_name ?? `#${item.repo.slice(2, 8)}`;
  return (
    <li className={own["item"]} data-request={item.request_id}>
      <div className={own["what"]}>
        {label}
        {item.brief !== null && <span className="mono"> · {item.brief}</span>}
        {item.slot !== null && <span className={styles["muted"]}> · slot {item.slot}</span>}
        {jobRequest !== null && <JobRequestValues request={jobRequest} />}
        {item.parent_launch !== null && (
          <span className={styles["muted"]}>
            {" "}
            · after launch <span className="mono">{shortRunId(item.parent_launch)}</span>
          </span>
        )}
        <span className={styles["muted"]}> · {where}</span>
      </div>
      <div className={` ${styles["muted"] ?? ""}`}>
        <Claim item={item} live={live} />
      </div>
      <div className={`mono ${own["age"] ?? ""} ${styles["muted"] ?? ""}`}>
        asked {duration(item.age_s + Math.max(0, extraS))} ago
      </div>
      <div className={own["actions"]}>
        <Button
          variant="primary"
          disabled={busy || jobRead.state === "reading"}
          aria-label={`Review the request for ${label}`}
          onClick={() => void review()}
        >
          Review
        </Button>
        <Button
          disabled={busy}
          aria-label={`Dismiss the request for ${label}`}
          onClick={() => void dismiss()}
        >
          Dismiss
        </Button>
        {jobOpen && jobRequest !== null && (
          <JobsDialog
            repos={[item.repo]}
            presence={presence}
            request={jobRequest}
            note={
              <p className={shellStyles["row-note"]} data-request-note="">
                <Claim item={item} live={live} /> (the agent&apos;s own claim, not part of what Hello signs).
              </p>
            }
            onClose={() => {
              setJobOpen(false);
            }}
            onStarted={() => {
              setJobOpen(false);
              void refresh();
            }}
          />
        )}
        {prepared !== null && (
          <LaunchDialog
            title="Approve this launch request?"
            prepared={prepared}
            presence={presence && prepared.presence}
            note={
              <p className={shellStyles["row-note"]} data-request-note="">
                <Claim item={item} live={live} /> (the agent&apos;s own claim, not part of what Hello signs).
              </p>
            }
            onClose={() => {
              setPrepared(null);
            }}
            onStarted={() => {
              setPrepared(null);
              void refresh();
            }}
          />
        )}
      </div>
      {problem !== null && (
        <p role="alert" className={` ${styles["muted"] ?? ""}`}>
          {problem}
        </p>
      )}
    </li>
  );
}

export function LaunchRequestList({
  requests,
  presence,
  receivedAt,
  compact = false,
}: {
  requests: LaunchRequestItem[];
  presence: boolean;
  receivedAt: number;
  /** a narrow card: no note line (Review's dialog says what Hello approves) */
  compact?: boolean;
}) {
  const client = useQueryClient();
  const now = useNow();
  const live = useSource("agents-live").data;
  const [problem, setProblem] = useState<string | null>(null);
  const extraS = (now - receivedAt) / 1000;
  const dismissAll = async () => {
    setProblem(null);
    try {
      await dismissRequests({ all: true });
      await client.invalidateQueries({ queryKey: [LAUNCHES_KEY] });
    } catch (error: unknown) {
      setProblem(requestProblem(error, "The requests could not be dismissed. Try again."));
    }
  };
  return (
    <>
      {(!compact || requests.length > 1) && (
        <div className={styles["launchHead"]}>
          {!compact && <p className={styles["muted"]}>{REQUESTS_NOTE}</p>}
          {requests.length > 1 && <Button onClick={() => void dismissAll()}>Dismiss all</Button>}
        </div>
      )}
      {problem !== null && (
        <p role="alert" className={styles["muted"]}>
          {problem}
        </p>
      )}
      <ul className={own["list"]} aria-label="Open launch requests">
        {requests.map((item) => (
          <RequestRow key={item.request_id} item={item} extraS={extraS} live={live} presence={presence} />
        ))}
      </ul>
    </>
  );
}

/** b9b F8: how many launch requests wait on the user's Hello (the count does not change with privacy). The sidebar
 * badge, the attention card's header and the Agents page's Needs you card all add it to the attention answer's count:
 * "needs you" is approval, input, failed, may be stuck, and an agent's launch request. Read every 30 s, the request
 * toast's own query (the same key: one poll). */
export function useOpenRequestCount(): number {
  const privacy = useSettings((s) => s.privacy);
  return useLaunches(privacy, true, REQUEST_POLL_MS).data?.requests.length ?? 0;
}

/** (second review M2) The open requests for the agents-attention widget, which shows them as its own Launch requests
 * group on the Grid layout and on the Agents page alike (the same widget). The launches answer at the panel's privacy. */
export function useOpenRequests(): { requests: LaunchRequestItem[]; presence: boolean; receivedAt: number } {
  // every 30 s on the Grid (as the request toast); the Agents page's Launched section reads the same query every 5 s
  const query = useLaunches(usePrivacy(), true, REQUEST_POLL_MS);
  return {
    requests: query.data?.requests ?? [],
    presence: query.data?.presence ?? false,
    receivedAt: query.dataUpdatedAt,
  };
}
