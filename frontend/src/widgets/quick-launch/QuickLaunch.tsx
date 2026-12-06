import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState } from "react";
import { LAUNCHES_KEY } from "@/api/agents";
import { JobsDialog, useJobs } from "@/agents/jobs";
import { launchesQuery } from "@/agents/jobs/api";
import { jobBlurb, jobTitle } from "@/agents/jobs/model";
import { launchProblem } from "@/agents/LaunchDialog";
import { useCardSettings } from "../card";
import type { WidgetProps } from "../types";
import { JobIcon, jobIconKind } from "./icons";
import { pickedJobs, quickLaunchSettingsSchema, setOfferedJobs } from "./settings";
import styles from "./QuickLaunch.module.css";

/*
 * C8: the quick launch pad. One tile per saved job picked in the card's settings; a tile opens C1b's saved-jobs dialog on
 * that job (its typed values, then Review, then the Hello summary). Nothing here prepares or starts anything: every start
 * goes through the dialog's Review and the Windows Hello approval.
 *
 * wi-h2: each button is a tile (an icon by the job's kind, its name, a line of what it does clamped to two lines; the
 * button's `title` holds the full name and line, its accessible description the line). The tile's button stretches over the whole tile, so a
 * click anywhere on it opens the dialog while the button's own text stays the job's name. Job names and lines are the
 * committed templates' fixed labels, shown at every privacy level as before.
 */

export const EMPTY_TEXT = "No buttons yet";
export const EMPTY_HINT =
  "Add saved jobs in this card's settings (the gear at its top right): choose up to 6.";
/** A picked job the pad can't find once the list is read: a fixed label (never its id). */
export const GONE_LABEL = "Saved job not found";
/** A picked job before the list is read (or when it can't be): neutral, never its id. */
export const WAITING_LABEL = "Saved job";
export const GONE_TEXT = "No longer offered: pick another job in this card's settings.";
export const READING_TEXT = "Reading the saved jobs…";
export const NO_REPO_TEXT = "No launch repo is set up on the Agents page, so no saved job can run.";

export function QuickLaunchBody({ privacy }: WidgetProps<"agents-health">) {
  const client = useQueryClient();
  const settings = useCardSettings("quick-launch", quickLaunchSettingsSchema);
  const picked = pickedJobs(settings.value);
  const launches = useQuery({ ...launchesQuery(privacy), retry: false, staleTime: 30_000 });
  const repos = launches.data?.settings.repos.map((r) => r.id) ?? [];
  const jobs = useJobs(repos, privacy);
  const [open, setOpen] = useState<string | null>(null);
  const buttons = useRef(new Map<string, HTMLButtonElement>());
  const uid = useId();

  // the settings dialog offers what was last read, an empty list included (no stale jobs); kept through a failed read
  const jobsRead = launches.isSuccess && !jobs.pending && (jobs.error === null || jobs.error === undefined);
  useEffect(() => {
    if (jobsRead) setOfferedJobs(jobs.jobs);
  }, [jobsRead, jobs.jobs]);

  if (settings.status === "loading") return <p className={styles["note"]}>Loading…</p>;
  if (picked.length === 0)
    return (
      <div className={styles["empty"]}>
        <p className={styles["emptyTitle"]}>{EMPTY_TEXT}</p>
        <p className={styles["note"]}>{EMPTY_HINT}</p>
      </div>
    );

  const reading = launches.isPending || jobs.pending;
  const failure = launches.isError ? launches.error : jobs.error;
  const noRepo = launches.isSuccess && repos.length === 0;
  // a picked job is "no longer offered" only once the list was really read (not while reading, failing or unset)
  const listRead =
    launches.isSuccess && !jobs.pending && (failure === null || failure === undefined) && !noRepo;

  return (
    <div className={styles["body"]}>
      <ul
        className={styles["grid"]}
        aria-label="Saved jobs to start"
        // more than 4 tiles: one-line descriptions, so 6 still fit a default card where they can
        data-dense={picked.length > 4 ? "" : undefined}
      >
        {noRepo ? (
          <li className={`${styles["tile"] ?? ""} ${styles["placeholder"] ?? ""} ${styles["wide"] ?? ""}`}>
            <p className={styles["placeholderText"]}>{NO_REPO_TEXT}</p>
          </li>
        ) : (
          picked.map((id) => {
            const job = jobs.jobs.find((j) => j.id === id);
            if (job !== undefined) {
              const kind = jobIconKind(job);
              const blurb = jobBlurb(job);
              return (
                <li key={id} className={styles["tile"]} data-tone={kind}>
                  <span className={styles["icon"]}>
                    <JobIcon kind={kind} />
                  </span>
                  <button
                    type="button"
                    className={styles["name"]}
                    title={`${jobTitle(job)}: ${blurb}`}
                    aria-describedby={`${uid}-${id}`}
                    ref={(element: HTMLButtonElement | null) => {
                      if (element === null) buttons.current.delete(id);
                      else buttons.current.set(id, element);
                    }}
                    onClick={() => {
                      setOpen(id);
                    }}
                  >
                    {jobTitle(job)}
                  </button>
                  <span id={`${uid}-${id}`} className={styles["blurb"]}>
                    {blurb}
                  </span>
                </li>
              );
            }
            return (
              <li
                key={id}
                className={`${styles["tile"] ?? ""} ${styles["placeholder"] ?? ""}`}
                data-gone={listRead ? "" : undefined}
                title={listRead ? `${GONE_LABEL}: ${GONE_TEXT}` : undefined}
              >
                <button
                  type="button"
                  className={styles["name"]}
                  disabled
                  {...(listRead ? { "aria-describedby": `${uid}-gone-${id}` } : {})}
                >
                  {listRead ? GONE_LABEL : WAITING_LABEL}
                </button>
                {listRead && (
                  <span id={`${uid}-gone-${id}`} className={styles["blurb"]}>
                    {GONE_TEXT}
                  </span>
                )}
              </li>
            );
          })
        )}
      </ul>
      {reading && (
        <p role="status" className={styles["note"]}>
          {READING_TEXT}
        </p>
      )}
      {!reading && failure !== null && failure !== undefined && (
        <p role="alert" className={styles["problem"]}>
          {launchProblem(failure, "The saved jobs could not be read.")}
        </p>
      )}
      {open !== null && launches.data !== undefined && (
        <JobsDialog
          repos={repos}
          presence={launches.data.presence}
          initialJob={open}
          onClose={() => {
            setOpen(null);
          }}
          onStarted={() => {
            setOpen(null);
            void client.invalidateQueries({ queryKey: [LAUNCHES_KEY] });
          }}
          fallbackFocus={() => buttons.current.get(open) ?? null}
        />
      )}
    </div>
  );
}
