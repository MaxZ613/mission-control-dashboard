import * as Dialog from "@radix-ui/react-dialog";
import { useQueryClient } from "@tanstack/react-query";
import { useRef, useState, type ReactNode, type SyntheticEvent } from "react";
import { LAUNCHES_KEY, prepareFromRequest, type Prepared } from "@/api/agents";
import { ApiError } from "@/api/client";
import { useSettings } from "@/settings";
import { Button } from "@/ui";
import dialogStyles from "@/layout/edit/edit.module.css";
import launchStyles from "@/shell/launch.module.css";
import shellStyles from "@/shell/shell.module.css";
import { LaunchDialog, launchProblem, useCloseFocus } from "../LaunchDialog";
import { isRestartJob, prepareJob, type JobRequest, type JobValue } from "./api";
import { JobForm } from "./JobForm";
import { JobList } from "./JobList";
import {
  appPortFrom,
  appPortText,
  chosenParams,
  initialValues,
  jobBlurb,
  jobTitle,
  hasMismatch,
  mismatchText,
  REAL_PROFILE_TEXT,
  requestMismatch,
  requestValues,
  valuesReady,
} from "./model";
import { useJobs } from "./useJobs";
import styles from "./jobs.module.css";

/*
 * C1b: Agents page → Launched → Saved jobs. Pick a job, set its typed values, and Review prepares it: the next screen is
 * the same Hello summary every launch shows (LaunchDialog), with the job's summary lines exactly as the collector built
 * them. A launch request for a job opens here too, with the agent's values shown and locked: its Review prepares the
 * request itself (the request's section leads the summary Hello signs). Nothing starts before the Hello approval.
 */

export const LOCKED_TEXT =
  "These are the values the agent asked for. To run other values, dismiss the request and start the job yourself.";
export const NO_JOBS_TEXT = "No saved jobs are set up yet.";
export const GONE_JOB_TEXT =
  "That job is no longer offered. The summary on the next screen still shows exactly what the request would run.";

export interface JobsDialogProps {
  /** the launch repos to look in (the jobs are listed for the dashboard's own repo only) */
  repos: readonly string[];
  presence: boolean;
  onClose: () => void;
  onStarted: () => void;
  /** the job picked first (the quick launch pad's button) */
  initialJob?: string;
  /** a launch request for a job: its values are shown locked, and Review prepares the request */
  request?: JobRequest;
  /** said beside the summary in the Hello step (a request's claimed asker; never part of what Hello signs) */
  note?: ReactNode;
  fallbackFocus?: () => HTMLElement | null;
}

export function JobsDialog({
  repos,
  presence,
  onClose,
  onStarted,
  initialJob,
  request,
  note,
  fallbackFocus,
}: JobsDialogProps) {
  const client = useQueryClient();
  const closeFocus = useCloseFocus(fallbackFocus);
  const started = useRef(false);
  const privacy = useSettings((s) => s.privacy);
  const state = useJobs(request === undefined ? repos : [request.repo], privacy);
  const [jobId, setJobId] = useState<string | null>(request?.template_id ?? initialJob ?? null);
  const job = state.jobs.find((j) => j.id === jobId) ?? (request === undefined ? state.jobs[0] : undefined);
  const [edits, setEdits] = useState<{ jobId: string; values: Record<string, JobValue> } | null>(null);
  const values =
    job === undefined
      ? {}
      : edits !== null && edits.jobId === job.id
        ? edits.values
        : request !== undefined && request.params !== null
          ? requestValues(job, request.params)
          : initialValues(job);
  // a request value the job doesn't offer now, or a chosen param it gives no value for: a line names each
  const mismatch =
    request !== undefined && request.params !== null && job !== undefined
      ? requestMismatch(job, request.params)
      : null;
  const mismatchLine =
    mismatch !== null && job !== undefined && hasMismatch(mismatch) ? mismatchText(job, mismatch) : null;
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [portProblem, setPortProblem] = useState<string | null>(null);
  const [prepared, setPrepared] = useState<Prepared | null>(null);
  const ready =
    request !== undefined || (job !== undefined && state.repo !== null && valuesReady(job, values));
  /** C2u: the collector restart has no fields: Review goes straight to the Hello summary */
  const restart = job !== undefined && isRestartJob(job);

  const prepare = async (event: SyntheticEvent) => {
    event.preventDefault();
    if (!ready) return;
    setBusy(true);
    setProblem(null);
    setPortProblem(null);
    try {
      if (request !== undefined) setPrepared(await prepareFromRequest(request.request_id, privacy));
      else if (job !== undefined && state.repo !== null)
        setPrepared(
          await prepareJob({
            job_id: job.id,
            repo: state.repo,
            params: chosenParams(job, values),
            template_version: job.version,
            ...(state.templateCommit === null ? {} : { template_commit: state.templateCommit }),
            privacy,
          }),
        );
    } catch (error: unknown) {
      const text = launchProblem(error, "The job could not be prepared.");
      const port = job?.params.some((p) => p.type === "app_port") === true;
      if (port && error instanceof ApiError && error.error === "no app port") setPortProblem(text);
      else setProblem(text);
      if (request !== undefined) void client.invalidateQueries({ queryKey: [LAUNCHES_KEY] }); // a request refused for good is gone
    } finally {
      setBusy(false);
    }
  };

  if (prepared !== null) {
    const portParam = job?.params.find((p) => p.type === "app_port");
    const port = portParam === undefined ? null : appPortFrom(prepared.summary, portParam.name);
    // C2u: the restart runs no job code with the real profile (its summary says what runs): no real-profile line
    const real =
      !restart && (job?.env === "real" || prepared.summary.includes(REAL_PROFILE_TEXT.slice(0, -1)));
    return (
      <LaunchDialog
        title={
          request !== undefined
            ? "Approve this job request?"
            : restart
              ? "Restart the collector?"
              : `Start ${job === undefined ? "this job" : jobTitle(job)}?`
        }
        prepared={prepared}
        presence={presence && prepared.presence}
        note={
          (port !== null || real || note !== undefined) && (
            <div className={styles["notes"]} data-job-note="">
              {note}
              {port !== null && <p className={shellStyles["row-note"]}>{appPortText(port)}</p>}
              {real && <p className={launchStyles["warn"]}>{REAL_PROFILE_TEXT}</p>}
            </div>
          )
        }
        onClose={() => {
          setPrepared(null); // back to the job (nothing was started)
        }}
        onStarted={() => {
          started.current = true;
          onStarted();
        }}
        fallbackFocus={() => (started.current ? (fallbackFocus?.() ?? null) : null)}
      />
    );
  }

  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={dialogStyles["overlay"]} />
        <Dialog.Content
          className={`${dialogStyles["dialog"] ?? ""} ${launchStyles["wideDialog"] ?? ""}`}
          onCloseAutoFocus={closeFocus.onCloseAutoFocus}
        >
          <Dialog.Title className={dialogStyles["dialogTitle"]}>
            {request === undefined ? "Saved jobs" : "Review the job request"}
          </Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>
            {request === undefined
              ? "Pick a saved job and its values. The next screen shows exactly what Windows Hello is asked to approve."
              : "An agent asked for this saved job. The next screen shows exactly what Windows Hello is asked to approve."}
          </Dialog.Description>
          <form className={launchStyles["block"]} onSubmit={(e) => void prepare(e)} noValidate>
            {state.pending && (
              <p role="status" className={shellStyles["row-note"]}>
                Reading the saved jobs…
              </p>
            )}
            {state.error !== null && state.error !== undefined && (
              <p role="alert" className={shellStyles["agents-problem"]}>
                {launchProblem(state.error, "The saved jobs could not be read.")}
              </p>
            )}
            {!state.pending && state.error === null && state.jobs.length === 0 && request === undefined && (
              <p className={shellStyles["row-note"]}>{NO_JOBS_TEXT}</p>
            )}
            {request === undefined && state.jobs.length > 0 && (
              <JobList
                jobs={state.jobs}
                value={job?.id ?? null}
                disabled={busy}
                onChange={(id) => {
                  setJobId(id);
                  setProblem(null);
                  setPortProblem(null);
                }}
              />
            )}
            {request !== undefined && job !== undefined && (
              <div className={styles["picked"]}>
                <h3 className={styles["optionTitle"]}>{jobTitle(job)}</h3>
                <p className={styles["hint"]}>{jobBlurb(job)}</p>
              </div>
            )}
            {request !== undefined && job === undefined && !state.pending && (
              <p className={shellStyles["row-note"]}>{GONE_JOB_TEXT}</p>
            )}
            {job !== undefined && !restart && (
              <JobForm
                job={job}
                values={values}
                locked={busy}
                appPortProblem={portProblem}
                {...(request === undefined ? {} : { readOnlyValues: request.params ?? {} })}
                onChange={(next) => {
                  setEdits({ jobId: job.id, values: next });
                  setPortProblem(null);
                }}
              />
            )}
            {request !== undefined && <p className={shellStyles["row-note"]}>{LOCKED_TEXT}</p>}
            {mismatchLine !== null && (
              <p className={launchStyles["warn"]} data-job-not-offered="">
                {mismatchLine}
              </p>
            )}
            {problem !== null && (
              <p role="alert" className={shellStyles["agents-problem"]}>
                {problem}
              </p>
            )}
            <div className={dialogStyles["dialogButtons"]}>
              <Button onClick={onClose} disabled={busy}>
                Cancel
              </Button>
              <Button type="submit" variant="primary" disabled={busy || !ready}>
                {busy ? "Preparing…" : "Review the job"}
              </Button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
