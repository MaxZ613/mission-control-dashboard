import { useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { launchProblem } from "@/agents/LaunchDialog";
import { Button } from "@/ui";
import {
  afterLoopChange,
  NEXT_ACTIONS,
  recordNextAction,
  type Advice,
  type LoopDetail,
  type NextAction,
} from "./api";
import styles from "./loops.module.css";
import {
  ceilingText,
  freeCheckText,
  mentionsFreeCheck,
  movesText,
  NEXT_ACTION_WORDS,
  scoreText,
} from "./words";

/*
 * 5.2 D4 (plan §7): the outer loop on the loop page, kept minimal (the full design is U1-U3). Levels: each advice
 * sentence is summary level; its suggested moves and the "what I did next" picker are detail level (in a fold); the free
 * checks' lines are detail level (next to the chart). Advice only suggests: nothing here changes the loop's data, grader
 * or task. What the user did next is one word from a fixed list (never free text), sent as a signed window request.
 */

export function AdviceList({ detail }: { detail: LoopDetail }) {
  const advice = detail.story.advice;
  if (advice.length === 0) return null;
  return (
    <section aria-label="Advice" data-advice-list="">
      <ul className={styles["list"]}>
        {advice.map((a) => (
          <li key={a.id} data-advice={a.sentence}>
            <AdviceItem detail={detail} advice={a} />
          </li>
        ))}
      </ul>
    </section>
  );
}

function AdviceItem({ detail, advice }: { detail: LoopDetail; advice: Advice }) {
  const client = useQueryClient();
  const pickId = useId();
  const recorded = detail.outer?.advice.find((r) => r.advice_id === advice.id);
  const [choice, setChoice] = useState<NextAction | "">(""); // nothing picked yet: Record waits for a choice
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [sent, setSent] = useState<NextAction | null>(null);
  const done = sent ?? recorded?.action ?? null;
  const save = async () => {
    if (choice === "") return;
    setBusy(true);
    setProblem(null);
    try {
      await recordNextAction(detail.run_id, advice.id, choice);
      setSent(choice);
      await client.invalidateQueries({ predicate: afterLoopChange(detail.run_id) });
    } catch (error: unknown) {
      setProblem(launchProblem(error, "It could not be recorded. Try again."));
    } finally {
      setBusy(false);
    }
  };
  return (
    // 5.2 LX: a block stack with a gap. The pill used to be an inline <span> whose vertical padding takes no room in
    // the line, so its padded bottom edge was drawn over the fold below it (user friction, 2026-11-30)
    <div className={styles["adviceItem"]}>
      <p className={styles["notice"]} data-advice-text="">
        {advice.text}
      </p>
      {/* D9 P-17: "free check" is defined where it first shows (the collector's warning names it) */}
      {mentionsFreeCheck(advice.text) && (
        <p className={styles["muted"]} data-free-check-defined="">
          {freeCheckText(detail.labels.check)}
        </p>
      )}
      <details className={styles["details"]} data-fold="advice-moves">
        <summary>Suggested next moves</summary>
        <p data-advice-moves="">{movesText(advice)}</p>
        {done !== null ? (
          <p role="status" className={styles["muted"]} data-next-action={done}>
            {`Recorded: ${NEXT_ACTION_WORDS[done]}.`}
          </p>
        ) : recorded === undefined ? (
          <p className={styles["muted"]}>This advice is not in the loop's history yet.</p>
        ) : (
          <div className={styles["confirm"]}>
            <label htmlFor={pickId}>What did you do next?</label>
            <select
              id={pickId}
              value={choice}
              disabled={busy}
              onChange={(e) => {
                setChoice(e.target.value as NextAction | "");
              }}
            >
              <option value="">Choose…</option>
              {NEXT_ACTIONS.map((a) => (
                <option key={a} value={a}>
                  {NEXT_ACTION_WORDS[a]}
                </option>
              ))}
            </select>
            <Button disabled={busy || choice === ""} onClick={() => void save()}>
              {busy ? "Recording…" : "Record"}
            </Button>
          </div>
        )}
        {problem !== null && (
          <p role="alert" className={styles["problem"]}>
            {problem}
          </p>
        )}
      </details>
    </div>
  );
}

/** The free checks' lines next to the starting version (detail level). */
export function CeilingLines({ detail }: { detail: LoopDetail }) {
  const rows = detail.chart.ceilings;
  if (rows.length === 0) return null;
  const start = detail.chart.points.find((p) => p.status === "start");
  // D9 P-17: defined here unless an advice line above already did (said once per page)
  const defined = detail.story.advice.some((a) => mentionsFreeCheck(a.text));
  return (
    <section aria-label="Free checks" data-ceilings="">
      {!defined && (
        <p className={styles["muted"]} data-free-check-defined="">
          {freeCheckText(detail.labels.check)}
        </p>
      )}
      <ul className={styles["list"]}>
        <li data-ceiling="start">
          {start === undefined || start.check === null
            ? `The starting version: not scored on the ${detail.labels.check} yet.`
            : `Starting version ${String(start.version)}: ${scoreText(start.check)} on the ${detail.labels.check}.`}
        </li>
        {rows.map((row) => (
          <li key={row.check} data-ceiling={row.check}>
            {ceilingText(row, rows.length, detail.labels.check)}
          </li>
        ))}
      </ul>
    </section>
  );
}
