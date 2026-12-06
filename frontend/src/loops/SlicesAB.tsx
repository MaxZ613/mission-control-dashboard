import * as Dialog from "@radix-ui/react-dialog";
import { useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { launchProblem, useCloseFocus } from "@/agents/LaunchDialog";
import { Button } from "@/ui";
import type { PrivacyLevel } from "@/widgets/privacy";
import dialogStyles from "@/layout/edit/edit.module.css";
import launchStyles from "@/shell/launch.module.css";
import {
  afterLoopChange,
  AB_SPLITS,
  commitAB,
  prepareAB,
  stopAB,
  type ABSplit,
  type ABView,
  type LoopDetail,
  type PreparedAB,
} from "./api";
import { HelloStep } from "./HelloStep";
import styles from "./loops.module.css";
import {
  costDecimals,
  GENERIC_LABELS,
  runCostText,
  splitLabel,
  weakSliceText,
  type SplitLabels,
} from "./trust";
import { agoText, scoreText } from "./words";

/*
 * 5.2 D5 (plan §8), kept minimal (the full design is U1-U3). Detail level: the weakness groups ("Weakest: 2 of 12
 * slices"), the cost/score trade-off as a small table (the chart's points are served; this is the minimal display), and
 * A/B: two versions from the loop's history scored on the same check or unseen items, under its own Windows Hello
 * purpose (mc-ab-v1) and a cost cap. Every scoring counts as a look. The answer is the loop's own better / worse /
 * within-the-noise rule, in the collector's words. Slice names show at privacy off only (the collector sends none at
 * semi and full: "slice 2 of 12").
 */

export const SLICE_WORDS = {
  ignored: (n: number) =>
    `${String(n)} undeclared spot${n === 1 ? "" : "s"} ignored: only the spots the loop's settings list are watched.`,
  tradeoff: "Cost per run against the check score",
  tradeoffTable: "The cost and scores as a table",
  // D9 P-4: the loop's own noun ("check days"), as the rest of the page
  weakList: (version: number, check: string) =>
    `The weak spots of version ${String(version)}, with their scores on the ${check}:`,
  noneWeak: (version: number, check: string) =>
    `No watched spot of version ${String(version)} is weak on the ${check}.`,
  rule: (margin: number, mean: number | null) =>
    `A spot counts as weak when it scores worse than the version's own average${mean === null ? "" : ` (${scoreText(mean)})`} by more than ${scoreText(margin)}.`,
  share: (share: number) =>
    `A version that costs over ${String(Math.round(share * 100))}% more per run than the one it is judged against needs a larger gain.`,
} as const;

export const AB_WORDS = {
  heading: "Compare two versions (A/B)",
  // D9 P-4: the loop's own noun ("unseen days"), as the rest of the page
  intro: (labels: SplitLabels) =>
    `Both versions are scored on the same ${labels.check.replace(/^check /, "")}. Every scoring counts as a look, so use it sparingly on the ${labels.unseen}.`,
  start: "Prepare the A/B",
  preparing: "Preparing…",
  hello: "Start with Windows Hello",
  running: (r: NonNullable<ABView["running"]>, labels: SplitLabels) =>
    `A/B running on ${String(r.items)} ${splitLabel(r.split, labels)}, ${String(r.looks)} look${r.looks === 1 ? "" : "s"} so far. Spent $${r.spent_usd.toFixed(2)} of its $${r.cost_cap_usd.toFixed(2)} cap.`,
  leftover: "An A/B is still recorded as running, but nothing is scoring it any more. End it to go on.",
  endEarly: "End the A/B early",
  ending: "Ending…",
  tooFew: "Two versions in the loop's history are needed for an A/B.",
} as const;

/** the split pickers' option values: the user's words, never the internal split names (the scan in tests checks) */
const SPLIT_VALUE = { dev: "check", holdout: "unseen" } as const satisfies Record<ABSplit, string>;

function versionLabel(n: number | null): string {
  return n === null ? "a version with no number" : `version ${String(n)}`;
}

type ABOption = ABView["options"][number];
export interface ABGroup {
  /** the run's ordinal (1 = oldest), null for versions whose run is not recorded (or a collector from before LX) */
  run: number | null;
  label: string;
  options: ABOption[];
}

/** 5.2 LX: a run's group label ("Run 3 · 4 d ago"; "Run 3" with no recorded start). */
export function abRunLabel(run: number | null, started: number | null | undefined, nowS: number): string {
  if (run === null) return "Run not recorded";
  const head = `Run ${String(run)}`;
  return started === null || started === undefined
    ? head
    : `${head} · ${agoText(Math.max(0, nowS - started))}`;
}

/**
 * 5.2 LX: one option's words: "version 6 · 0.777 check · rejected by the rules" (the best known check score and the fixed outcome
 * word; a part the collector did not send is left out). With versions from more than one run the run is named too, so
 * the closed picker (which shows only the option) and two versions with the same number never read the same.
 */
export function abOptionText(o: ABOption, manyRuns: boolean): string {
  const parts = [versionLabel(o.number)];
  if (o.check !== undefined) parts.push(o.check === null ? "not scored" : `${scoreText(o.check)} check`);
  // (a version only tried and not scored yet says "not scored" alone, never "not scored · scored")
  if (o.outcome !== undefined && !(o.outcome === "scored" && o.check === null))
    parts.push(o.outcome === "rejected" ? "rejected by the rules" : o.outcome);
  if (manyRuns && o.run !== undefined)
    parts.push(o.run === null ? "run not recorded" : `run ${String(o.run)}`);
  return parts.join(" · ");
}

/**
 * 5.2 LX: the options grouped by run, the newest run first and the newest version first in each (by number). With no
 * run sent at all (a collector from before LX) there is one group, in the served order, and no group label is drawn.
 */
export function abGroups(options: readonly ABOption[], nowS: number): ABGroup[] {
  if (options.every((o) => o.run === undefined)) return [{ run: null, label: "", options: [...options] }];
  const byRun = new Map<number | null, ABOption[]>();
  for (const o of options) {
    const key = o.run ?? null;
    byRun.set(key, [...(byRun.get(key) ?? []), o]);
  }
  return [...byRun.entries()]
    .sort(([x], [y]) => (y ?? 0) - (x ?? 0)) // newest run first; versions with no recorded run last
    .map(([run, list]) => ({
      run,
      label: abRunLabel(run, list.find((o) => o.run_started != null)?.run_started, nowS),
      options: [...list].sort((p, q) => (q.number ?? -1) - (p.number ?? -1)),
    }));
}

/** 5.2 LX: the default pair, A = the second newest and B = the newest, taken within the newest run when it has two. */
export function abDefaultPair(groups: readonly ABGroup[]): { a: string; b: string } {
  const first = groups[0]?.options ?? [];
  const pool = first.length >= 2 ? first : groups.flatMap((g) => g.options);
  return { a: pool[1]?.id ?? "", b: pool[0]?.id ?? "" };
}

function ABOptions({ groups, manyRuns }: { groups: readonly ABGroup[]; manyRuns: boolean }) {
  const items = (list: readonly ABOption[]) =>
    list.map((o) => (
      <option key={o.id} value={o.id}>
        {abOptionText(o, manyRuns)}
      </option>
    ));
  if (groups.length === 1 && groups[0]?.label === "") return <>{items(groups[0].options)}</>;
  return (
    <>
      {groups.map((g) => (
        <optgroup key={String(g.run)} label={g.label} data-ab-run={g.run ?? "none"}>
          {items(g.options)}
        </optgroup>
      ))}
    </>
  );
}

/**
 * 5.2 UV: the weak spots' detail (the summary line, "2 of 12 slices weak", is the trust fold's): the newest scored
 * version's weak slices with their scores on the check items (by name at privacy off; "slice 3 of 12" at semi and full,
 * where the collector sends no names), the rule that makes a slice weak, and the undeclared slices dropped.
 */
export function SliceLines({ detail }: { detail: LoopDetail }) {
  const newest = detail.weakness.at(-1);
  const names = detail.slices?.names ?? null;
  if (detail.slices === null && detail.slices_ignored === 0) return null;
  const margin = detail.slices?.margin ?? 0;
  const weak = newest === undefined ? [] : newest.rows.filter((r) => r.gap > margin);
  return (
    <section aria-label="Weak spots" data-slices="">
      <ul className={styles["list"]}>
        {newest !== undefined && (
          <li data-weakness={newest.weak}>
            {newest.weak === 0
              ? SLICE_WORDS.noneWeak(newest.version, detail.labels.check)
              : SLICE_WORDS.weakList(newest.version, detail.labels.check)}
            {weak.length > 0 && (
              <ul
                className={styles["sliceList"]}
                aria-label={`Weak spots of version ${String(newest.version)}`}
              >
                {weak.map((r) => (
                  <li key={r.slice} data-weak-slice={r.slice}>
                    {weakSliceText(r.slice, newest.of, r.score, names)}
                  </li>
                ))}
              </ul>
            )}
          </li>
        )}
        {detail.slices !== null && (
          <li data-slice-rule="">{SLICE_WORDS.rule(margin, newest?.mean ?? null)}</li>
        )}
        {detail.slices_ignored > 0 && (
          <li data-slices-ignored="">{SLICE_WORDS.ignored(detail.slices_ignored)}</li>
        )}
      </ul>
    </section>
  );
}

/** 5.2 UV: the trade-off's table (the chart's accessible detail), in its own fold under the chart. */
export function TradeoffTable({ detail }: { detail: LoopDetail }) {
  const t = detail.tradeoff;
  if (t === null || t.points.length === 0) return null;
  const decimals = costDecimals(t.points.map((p) => p.cost_per_run));
  return (
    <details className={styles["details"]} data-fold="tradeoff">
      <summary>{SLICE_WORDS.tradeoffTable}</summary>
      <table className={styles["table"]} aria-label={SLICE_WORDS.tradeoff}>
        <thead>
          <tr>
            <th scope="col">Version</th>
            <th scope="col">Cost per run</th>
            <th scope="col">{`On ${detail.labels.check}`}</th>
          </tr>
        </thead>
        <tbody>
          {t.points.map((p) => (
            <tr key={p.version} data-tradeoff={p.version}>
              <td>{p.version}</td>
              <td className="mono">{runCostText(p.cost_per_run, decimals)}</td>
              <td className="mono">{p.check === null ? "—" : scoreText(p.check)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </details>
  );
}

export function ABPanel({
  ab,
  repo,
  runId,
  privacy,
  labelledBy,
  labels = GENERIC_LABELS,
}: {
  ab: ABView;
  repo: string;
  runId: string;
  privacy: PrivacyLevel;
  /** 5.2 UV: inside the trust fold, named by the fold's own name (no heading or card frame of its own) */
  labelledBy?: string;
  /** D9 P-4: the loop's split words ("check days", "unseen days") */
  labels?: SplitLabels;
}) {
  const client = useQueryClient();
  const headingId = useId();
  const aId = useId();
  const bId = useId();
  const splitId = useId();
  const [nowS] = useState(() => Date.now() / 1000);
  const groups = abGroups(ab.options, nowS);
  const manyRuns = groups.length > 1;
  const [pickedA, setA] = useState(() => abDefaultPair(groups).a);
  const [pickedB, setB] = useState(() => abDefaultPair(groups).b);
  // a picked version no longer offered (a poll moved the newest 50 on) falls back to the default pair, so the picker
  // never shows one version while another would be sent
  const offered = new Set(ab.options.map((o) => o.id));
  const a = offered.has(pickedA) ? pickedA : abDefaultPair(groups).a;
  const b = offered.has(pickedB) ? pickedB : abDefaultPair(groups).b;
  const [split, setSplit] = useState<ABSplit>("dev");
  const [busy, setBusy] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [prepared, setPrepared] = useState<PreparedAB | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const refresh = () => client.invalidateQueries({ predicate: afterLoopChange(runId) });
  const optionOf = (id: string) => ab.options.find((o) => o.id === id);
  const named = (id: string, withRun: boolean) => {
    const o = optionOf(id);
    const words = versionLabel(o?.number ?? null);
    if (!withRun || o?.run === undefined) return words;
    return o.run === null ? `${words} (run not recorded)` : `${words} (run ${String(o.run)})`;
  };
  const crossRun = (x: string, y: string) => {
    const rx = optionOf(x)?.run;
    const ry = optionOf(y)?.run;
    return rx !== undefined && ry !== undefined && rx !== ry;
  };
  const recordedOnly = ab.running === null && ab.recorded_running !== null;

  const start = async () => {
    setBusy("start");
    setProblem(null);
    setDone(null);
    try {
      setPrepared(await prepareAB(repo, a, b, split, privacy));
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The A/B could not be prepared. Nothing was started."));
    } finally {
      setBusy(null);
    }
  };
  const endEarly = async () => {
    setBusy("end");
    setProblem(null);
    try {
      await stopAB(repo);
      setDone("The A/B was ended early. Nothing in the loop changed.");
      void refresh();
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The A/B could not be ended. Try again."));
    } finally {
      setBusy(null);
    }
  };

  return (
    <section
      className={labelledBy === undefined ? styles["card"] : styles["partBody"]}
      aria-labelledby={labelledBy ?? headingId}
      data-ab=""
    >
      {labelledBy === undefined && (
        <h3 id={headingId} className={styles["question"]}>
          {AB_WORDS.heading}
        </h3>
      )}
      <p className={styles["muted"]}>{AB_WORDS.intro(labels)}</p>
      {(ab.running !== null || recordedOnly) && (
        <div data-ab-running="">
          <p role="status">
            {ab.running !== null ? AB_WORDS.running(ab.running, labels) : AB_WORDS.leftover}
          </p>
          <Button disabled={busy !== null} onClick={() => void endEarly()}>
            {busy === "end" ? AB_WORDS.ending : AB_WORDS.endEarly}
          </Button>
        </div>
      )}
      {ab.running === null && !recordedOnly && ab.options.length < 2 && (
        <p className={styles["muted"]}>{AB_WORDS.tooFew}</p>
      )}
      {ab.running === null && !recordedOnly && ab.options.length >= 2 && (
        <div className={styles["abForm"]} role="group" aria-label={AB_WORDS.heading}>
          <label htmlFor={aId}>Version A</label>
          <select
            id={aId}
            value={a}
            disabled={busy !== null}
            onChange={(e) => {
              setA(e.target.value);
            }}
          >
            <ABOptions groups={groups} manyRuns={manyRuns} />
          </select>
          <label htmlFor={bId}>Version B</label>
          <select
            id={bId}
            value={b}
            disabled={busy !== null}
            onChange={(e) => {
              setB(e.target.value);
            }}
          >
            <ABOptions groups={groups} manyRuns={manyRuns} />
          </select>
          <label htmlFor={splitId}>Items</label>
          <select
            id={splitId}
            value={SPLIT_VALUE[split]}
            disabled={busy !== null}
            onChange={(e) => {
              setSplit(e.target.value === SPLIT_VALUE.holdout ? "holdout" : "dev");
            }}
          >
            {AB_SPLITS.filter((s) => ab.splits.includes(s)).map((s) => (
              <option key={s} value={SPLIT_VALUE[s]}>
                {splitLabel(s, labels)}
              </option>
            ))}
          </select>
          <Button disabled={busy !== null || a === "" || b === "" || a === b} onClick={() => void start()}>
            {busy === "start" ? AB_WORDS.preparing : AB_WORDS.start}
          </Button>
        </div>
      )}
      {ab.results.length > 0 && (
        <ul className={styles["list"]} aria-label="A/B answers">
          {ab.results.map((r) => (
            <li key={r.ab_id} data-ab-result={r.verdict}>
              {`${r.words} (${String(r.items)} ${splitLabel(r.split, labels)}, ${String(r.looks)} look${r.looks === 1 ? "" : "s"}, $${r.spent_usd.toFixed(2)})`}
            </li>
          ))}
        </ul>
      )}
      {done !== null && (
        <p role="status" className={styles["muted"]}>
          {done}
        </p>
      )}
      {problem !== null && (
        <p role="alert" className={styles["problem"]}>
          {problem}
        </p>
      )}
      {prepared !== null && (
        <ABDialog
          prepared={prepared}
          title={`Compare ${named(b, crossRun(a, b))} against ${named(a, crossRun(a, b))}?`}
          onClose={() => {
            setPrepared(null);
          }}
          onDone={() => {
            setDone("The A/B started.");
            setPrepared(null);
            void refresh();
          }}
        />
      )}
    </section>
  );
}

function ABDialog({
  prepared,
  title,
  onClose,
  onDone,
}: {
  prepared: PreparedAB;
  title: string;
  onClose: () => void;
  onDone: () => void;
}) {
  const closeFocus = useCloseFocus();
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={dialogStyles["overlay"]} />
        <Dialog.Content
          className={`${dialogStyles["dialog"] ?? ""} ${launchStyles["wideDialog"] ?? ""}`}
          onCloseAutoFocus={closeFocus.onCloseAutoFocus}
        >
          <Dialog.Title className={dialogStyles["dialogTitle"]}>{title}</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>
            This is exactly what Windows Hello is asked to approve. Nothing has started yet.
          </Dialog.Description>
          <HelloStep
            id={prepared.prepare_id}
            nonce={prepared.nonce}
            summary={prepared.summary}
            presence={prepared.presence}
            purpose={prepared.purpose}
            summaryLabel="Summary"
            approveText={AB_WORDS.hello}
            subject="the A/B"
            refusedText="Nothing was started."
            failedText="Nothing was started."
            commit={commitAB}
            onDone={() => {
              closeFocus.acted();
              onDone();
            }}
            onCancel={onClose}
          />
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
