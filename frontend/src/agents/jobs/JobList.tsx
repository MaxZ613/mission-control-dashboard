import { useId } from "react";
import type { Job } from "./api";
import { jobBlurb, jobTitle } from "./model";
import styles from "./jobs.module.css";

/*
 * C1b: the saved jobs to pick from, each with its title and one plain line of what it does (a radio group: arrow keys
 * move between them). Reused by the quick launch pad (C8).
 */

export function JobList({
  jobs,
  value,
  onChange,
  disabled = false,
  label = "Saved jobs",
}: {
  jobs: readonly Job[];
  value: string | null;
  onChange: (jobId: string) => void;
  disabled?: boolean;
  label?: string;
}) {
  const name = useId();
  return (
    <fieldset className={styles["list"]} disabled={disabled}>
      <legend className={styles["legend"]}>{label}</legend>
      {jobs.map((job) => {
        const id = `${name}-${job.id}`;
        return (
          // the whole card is the radio's label (a click anywhere picks the job); its name is the title alone and the
          // plain line is its description
          <label key={job.id} htmlFor={id} className={styles["option"]} data-job={job.id}>
            <input
              id={id}
              type="radio"
              name={name}
              value={job.id}
              checked={value === job.id}
              aria-labelledby={`${id}-title`}
              aria-describedby={`${id}-what`}
              onChange={() => {
                onChange(job.id);
              }}
            />
            <span className={styles["optionText"]}>
              <span id={`${id}-title`} className={styles["optionTitle"]}>
                {jobTitle(job)}
              </span>
              <span id={`${id}-what`} className={styles["hint"]}>
                {jobBlurb(job)}
              </span>
            </span>
          </label>
        );
      })}
    </fieldset>
  );
}
