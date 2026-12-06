import { useId } from "react";
import { Toggle } from "@/ui";
import launchStyles from "@/shell/launch.module.css";
import type { Job, JobParam, JobValue } from "./api";
import {
  APP_PORT_PENDING_TEXT,
  choiceLabel,
  commitLabel,
  paramLabel,
  REAL_PROFILE_TEXT,
  valueText,
} from "./model";
import { Stepper } from "./Stepper";
import styles from "./jobs.module.css";

/*
 * C1b: a saved job's typed fields, and nothing else: a stepper for a whole number, a select of the job's labels for a
 * choice, a switch for true/false, a select of the commits the launcher offers for a commit, and the filled-in values
 * read-only. There is no text entry anywhere (plan 3.1: no free text, ever). Reused by the quick launch pad (C8).
 */

export interface JobFormProps {
  job: Job;
  values: Record<string, JobValue>;
  onChange: (values: Record<string, JobValue>) => void;
  /** a launch request's values: shown, not changed (Hello approves what the request stored) */
  locked?: boolean;
  /** the API's sentence when prepare found no app port (shown in the app port's place) */
  appPortProblem?: string | null;
  /** a launch request's own values: shown as read-only text instead of the controls (Hello approves what it stored) */
  readOnlyValues?: Record<string, JobValue>;
}

function Field({
  param,
  value,
  locked,
  appPortProblem,
  set,
}: {
  param: JobParam;
  value: JobValue | undefined;
  locked: boolean;
  appPortProblem: string | null;
  set: (value: JobValue) => void;
}) {
  const id = useId();
  const label = paramLabel(param);
  if (param.type === "app_port")
    return (
      <div className={launchStyles["field"]} data-job-field={param.name}>
        <span>{label}</span>
        {/* the refusal is a new alert element (not a role added to the old one), so screen readers announce it */}
        {appPortProblem === null ? (
          <p key="pending" className={styles["filled"]}>
            {APP_PORT_PENDING_TEXT}
          </p>
        ) : (
          <p key="problem" role="alert" className={styles["filledProblem"]}>
            {appPortProblem}
          </p>
        )}
      </div>
    );
  if (param.type === "int")
    return (
      <div className={launchStyles["field"]} data-job-field={param.name}>
        <span id={`${id}-label`}>
          {label}{" "}
          <span className={styles["hint"]}>
            ({param.min}–{param.max})
          </span>
        </span>
        <Stepper
          value={typeof value === "number" ? value : param.default}
          min={param.min}
          max={param.max}
          labelId={`${id}-label`}
          label={label}
          disabled={locked}
          onChange={set}
        />
      </div>
    );
  if (param.type === "bool")
    return (
      <div className={launchStyles["field"]} data-job-field={param.name}>
        <Toggle
          label={label}
          checked={typeof value === "boolean" ? value : param.default}
          disabled={locked}
          onCheckedChange={(checked) => {
            set(checked);
          }}
        />
      </div>
    );
  const commit = param.type === "commit";
  const options = param.choices;
  return (
    <label className={launchStyles["field"]} data-job-field={param.name}>
      {label}
      <select
        className={launchStyles["input"]}
        value={typeof value === "string" ? value : ""}
        disabled={locked || options.length === 0}
        onChange={(event) => {
          set(event.target.value);
        }}
      >
        {options.map((option, i) => (
          <option key={option} value={option}>
            {commit ? commitLabel(option, i) : choiceLabel(option)}
          </option>
        ))}
      </select>
      {commit && options.length === 0 && <span className={styles["hint"]}>No commits to pick from.</span>}
    </label>
  );
}

/** A request's values as read-only text: each label and the value the agent gave ("not given" when it gave none), so
 * keyboard and screen-reader users read every value they approve (disabled controls are skipped by both). */
function ReadOnlyValues({
  job,
  given,
  appPortProblem,
}: {
  job: Job;
  given: Record<string, JobValue>;
  appPortProblem: string | null;
}) {
  return (
    <dl className={styles["readOnly"]} data-job-readonly="">
      {job.params.map((param) => {
        const value = given[param.name];
        return (
          <div key={param.name} data-job-field={param.name}>
            <dt>{paramLabel(param)}</dt>
            {param.type === "app_port" && appPortProblem !== null && (
              <dd key="problem" role="alert" className={styles["filledProblem"]}>
                {appPortProblem}
              </dd>
            )}
            {param.type === "app_port" && appPortProblem === null && (
              <dd key="pending">found automatically when you review the job</dd>
            )}
            {param.type !== "app_port" && (
              <dd className={param.type === "commit" ? "mono" : undefined}>
                {value === undefined ? "not given" : valueText(value)}
              </dd>
            )}
          </div>
        );
      })}
    </dl>
  );
}

export function JobForm({
  job,
  values,
  onChange,
  locked = false,
  appPortProblem = null,
  readOnlyValues,
}: JobFormProps) {
  return (
    <div className={styles["form"]} data-job-form={job.id}>
      {job.params.length === 0 ? (
        <p className={styles["hint"]}>This job has nothing to choose.</p>
      ) : readOnlyValues !== undefined ? (
        <ReadOnlyValues job={job} given={readOnlyValues} appPortProblem={appPortProblem} />
      ) : (
        <div className={launchStyles["fields"]}>
          {job.params.map((param) => (
            <Field
              key={param.name}
              param={param}
              value={values[param.name]}
              locked={locked}
              appPortProblem={appPortProblem}
              set={(value) => {
                onChange({ ...values, [param.name]: value });
              }}
            />
          ))}
        </div>
      )}
      {job.env === "real" && <p className={launchStyles["warn"]}>{REAL_PROFILE_TEXT}</p>}
    </div>
  );
}
