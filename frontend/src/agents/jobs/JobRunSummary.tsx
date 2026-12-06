import type { RunLaunch } from "@/api/agents";
import { StatusPill } from "@/ui";
import agentStyles from "../agents.module.css";
import { Fold, FOLDS_KEY } from "../Fold";
import type { JobLaunch } from "./api";
import { jobSentence, jobTone, rawRows } from "./model";
import { useJobLaunch } from "./useJobs";
import styles from "./jobs.module.css";

/*
 * C1b: Run details for a saved job: its result in one plain sentence, built only from the numbers and fixed labels the
 * launch's job facts carry ("Soak, 60 min: passed. Memory 52 MB of 80; 1,124 of 1,124 answers ok"), and the raw numbers
 * in a fold. A job keeps no output, so none is shown. The facts come from the launches answer (the run detail's own
 * launch block has no job facts yet).
 */

const TONE_TEXT = { ok: "Passed", bad: "Did not pass", muted: "Not finished" } as const;
/** C2u: a restart's pill (it passes or fails nothing: it worked, didn't, or is still going) */
const RESTART_TONE_TEXT = { ok: "Done", bad: "Did not work", muted: "In progress" } as const;

export function JobResult({ launch }: { launch: JobLaunch }) {
  const sentence = jobSentence(launch);
  if (sentence === null) return null;
  const tone = jobTone(launch);
  const rows = rawRows(launch);
  const restart = launch.restart !== null;
  return (
    <section
      className={styles["result"]}
      aria-label={restart ? "Restart result" : "Job result"}
      data-job-result={restart ? "restart" : launch.job?.id}
    >
      {/* a restart's line changes in place from "Restarting…" to its result: announced politely when it does */}
      <p className={styles["resultLine"]} {...(restart ? { "aria-live": "polite" as const } : {})}>
        <StatusPill tone={tone}>{(restart ? RESTART_TONE_TEXT : TONE_TEXT)[tone]}</StatusPill>{" "}
        <span data-job-sentence="">{sentence}</span>
      </p>
      {rows.length > 0 && (
        <Fold
          id="job-numbers"
          storeKey={FOLDS_KEY}
          title={restart ? "The restart's numbers" : "The job's numbers"}
          defaultOpen={false}
          as="div"
        >
          <dl className={`${agentStyles["figures"] ?? ""} ${styles["numbers"] ?? ""}`}>
            {rows.map((row, i) => (
              <div key={i}>
                <dt>{row.label}</dt>
                <dd className="mono">{row.value}</dd>
              </div>
            ))}
          </dl>
        </Fold>
      )}
    </section>
  );
}

/** A restart's facts from the run detail feed (C2u: it has them once job.result is in, so an old restart beyond the
 * launches list still shows its result), over the launches list's (which also has them while the restart goes). */
function fromFeed(launch: NonNullable<RunLaunch>, listed: JobLaunch | null): JobLaunch | null {
  const restart = launch.restart;
  if (restart === null || restart === undefined) return listed;
  return {
    launch_id: launch.launch_id,
    status: launch.status,
    outcome: launch.outcome,
    end_reason: launch.end_reason,
    elapsed_s: launch.duration_ms === null ? 0 : launch.duration_ms / 1000,
    commands: null,
    job: null,
    restart,
  };
}

/** The run detail's hook: a script launch whose launch is a saved job (or a restart) shows its result; else nothing. */
export function JobRunSummary({ launch }: { launch: RunLaunch | undefined }) {
  const script = launch !== undefined && launch !== null && launch.kind === "script";
  const listed = useJobLaunch(script ? launch.launch_id : null);
  const job = script ? fromFeed(launch, listed) : null;
  if (job === null) return null;
  return <JobResult launch={job} />;
}
