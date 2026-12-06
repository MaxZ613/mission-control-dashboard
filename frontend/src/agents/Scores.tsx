import { scoresSummary, type CheckCommand, type RunDetail, type Score } from "@/api/agents";
import { Chip } from "@/ui";
import { duration } from "@/widgets/agents-status/common";
import styles from "./agents.module.css";
import { Fold, FOLDS_KEY } from "./Fold";

/*
 * B8b: Run details' Scores and Checks folds, and the checks chip of the summary card. Numbers and names only: a score's
 * metrics, split, slice and checks, each row labelled with who ran it; a checks run's commands with their symbolic argv,
 * exit code, duration and counts (parsed from the run's own output, never a byte of the output itself).
 */

/** Who ran a score: the collector itself, or a script reporting through the ingest channel (its own claim). */
export const SOURCE_LABEL: Record<Score["source"], string> = {
  dashboard: "dashboard",
  client: "script (self-reported)",
};

/** A metric's value as the fold shows it: an integer as is, else up to 4 decimals (no trailing zeros). */
export function metricText(value: number): string {
  if (Number.isInteger(value)) return String(value);
  return value.toFixed(4).replace(/\.?0+$/, "");
}

/** "3/3 checks pass" from a checks run's commands (setup commands are not checks). */
export function checksText(commands: readonly CheckCommand[]): string {
  const checks = commands.filter((c) => c.check);
  const passed = checks.filter((c) => c.exit_code === 0 && !c.timed_out && !c.skipped).length;
  return `${String(passed)}/${String(checks.length)} checks pass`;
}

function commandState(c: CheckCommand): string {
  if (c.skipped) return "skipped";
  if (c.timed_out) return "timed out";
  if (c.exit_code === null) return "did not start";
  return `exit ${String(c.exit_code)}`;
}

/** The pass/fail chip of a stage-end checks run (the summary card's; null until the run ended). */
export function ChecksChip({ passed }: { passed: boolean | null }) {
  if (passed === null) return null;
  return (
    <Chip
      data-chip="checks"
      tone={passed ? "green" : "red"}
      title="Every check exited 0 (counts parsed from the run's own output)"
    >
      {passed ? "checks pass" : "checks fail"}
    </Chip>
  );
}

function CheckChips({ checks }: { checks: Record<string, boolean> }) {
  const entries = Object.entries(checks);
  if (entries.length === 0) return null;
  return (
    <span className={styles["chips"]}>
      {entries.map(([name, ok]) => (
        <Chip key={name} data-check={name} tone={ok ? "green" : "red"}>
          {`${name} ${ok ? "pass" : "fail"}`}
        </Chip>
      ))}
    </span>
  );
}

/** Scores (fold key `scores`, closed by default): the run's scores, newest first, each with its source. */
export function ScoresFold({ detail }: { detail: RunDetail }) {
  if (detail.scores_total === 0 && detail.scores.length === 0) return null;
  const rows = [...detail.scores].reverse();
  const more = detail.scores_total - detail.scores.length;
  return (
    <Fold
      id="scores"
      storeKey={FOLDS_KEY}
      title="Scores"
      summary={scoresSummary(detail.scores)}
      defaultOpen={false}
    >
      <ul className={styles["scoreList"]} aria-label="Scores, newest first">
        {rows.map((s, i) => (
          <li key={`${s.ts ?? ""}-${String(i)}`} data-score-source={s.source} className={styles["scoreRow"]}>
            <p className={styles["scoreHead"]}>
              <Chip data-chip="source" {...(s.source === "dashboard" ? { tone: "green" as const } : {})}>
                {SOURCE_LABEL[s.source]}
              </Chip>
              <span>{s.dataset_id ?? "dataset hidden"}</span>
              {s.dataset_version !== null && <span className={styles["muted"]}> · {s.dataset_version}</span>}
              {s.split !== null && <span className={styles["muted"]}> · {s.split}</span>}
              {s.slice !== null && <span className={styles["muted"]}> · slice {s.slice}</span>}
              {s.parsed_from === "run_output" && (
                <span className={styles["muted"]}> · parsed from the run&apos;s own output</span>
              )}
            </p>
            <dl className={styles["figures"]}>
              {Object.entries(s.metrics).map(([name, value]) => (
                <div key={name} {...(name === s.primary ? { "data-primary": "" } : {})}>
                  <dt>
                    {name}
                    {name === s.primary && s.direction !== null ? ` (${s.direction} is better)` : ""}
                  </dt>
                  <dd className="mono">{metricText(value)}</dd>
                </div>
              ))}
            </dl>
            <CheckChips checks={s.checks} />
          </li>
        ))}
      </ul>
      {more > 0 && (
        <p className={styles["muted"]}>
          The last {String(detail.scores.length)} of {String(detail.scores_total)} scores.
        </p>
      )}
      {detail.holdout_counts.some((h) => h.holdout > 0) && (
        <p className={styles["muted"]}>
          Holdout uses:{" "}
          {detail.holdout_counts
            .filter((h) => h.holdout > 0)
            .map(
              (h) =>
                `${h.dataset_id ?? "a dataset"}${h.dataset_version === null ? "" : ` ${h.dataset_version}`} ×${String(h.holdout)}`,
            )
            .join(", ")}
        </p>
      )}
    </Fold>
  );
}

/** Checks (fold key `checks`, open by default): a stage-end checks run's commands. */
export function ChecksFold({ commands }: { commands: readonly CheckCommand[] | null | undefined }) {
  if (commands === null || commands === undefined || commands.length === 0) return null;
  return (
    <Fold id="checks" storeKey={FOLDS_KEY} title="Checks" summary={checksText(commands)} defaultOpen>
      <div className={styles["tableScroll"]}>
        <table className={styles["table"]}>
          <thead>
            <tr>
              <th scope="col">Command</th>
              <th scope="col">Result</th>
              <th scope="col" className={styles["num"]}>
                Took
              </th>
              <th scope="col">Counts</th>
            </tr>
          </thead>
          <tbody>
            {commands.map((c) => (
              <tr key={c.index} data-command={c.name}>
                <td>
                  {c.name}
                  {!c.check && <span className={styles["muted"]}> (setup)</span>}
                  {c.argv.length > 0 && (
                    <>
                      <br />
                      <span className={`mono ${styles["muted"] ?? ""}`}>{c.argv.join(" ")}</span>
                    </>
                  )}
                </td>
                <td>
                  {c.check && !c.skipped ? (
                    <Chip tone={c.exit_code === 0 && !c.timed_out ? "green" : "red"}>{commandState(c)}</Chip>
                  ) : (
                    commandState(c)
                  )}
                </td>
                <td className={`mono ${styles["num"] ?? ""}`}>
                  {c.duration_ms === null || c.skipped ? "—" : duration(c.duration_ms / 1000)}
                </td>
                <td className="mono">
                  {Object.keys(c.counts).length === 0
                    ? "—"
                    : Object.entries(c.counts)
                        .map(([k, n]) => `${k.replace(/^(pytest|vitest|e2e)_/, "")} ${String(n)}`)
                        .join(" · ")}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className={styles["muted"]}>
        Counts are parsed from the run&apos;s own output; the code under test is agent-written.
      </p>
    </Fold>
  );
}
