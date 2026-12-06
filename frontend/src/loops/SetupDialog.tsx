import * as Dialog from "@radix-ui/react-dialog";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { launchProblem } from "@/agents/LaunchDialog";
import { LAUNCH_PURPOSE } from "@/agents/launchMessage";
import type { Prepared } from "@/api/agents";
import { Button } from "@/ui";
import type { PrivacyLevel } from "@/widgets/privacy";
import dialogStyles from "@/layout/edit/edit.module.css";
import launchStyles from "@/shell/launch.module.css";
import {
  commitLoop,
  fetchLoopPin,
  LOOP_OPTIONS_KEY,
  LOOPS_KEY,
  prepareLoop,
  useLoopOptions,
  type LoopOptions,
  type LoopPin,
  type StartChoice,
} from "./api";
import { HelloStep } from "./HelloStep";
import styles from "./loops.module.css";
import {
  agoText,
  headroomWarning,
  moneyText,
  pairedName,
  pairedWarning,
  scoreText,
  setupCostText,
  singularOf,
} from "./words";

/*
 * Plan §8.3: guided setup, four steps with safe defaults. (1) The loop repo, from the launch repos; one without a valid
 * loop.json says what is missing and can't be picked. (2) Pin the grader: a commit from the list (never typed), its
 * grader files, and "grader changed since the last approved pin: N files" with their names; each commit's label says what
 * its rules and grader are, and "Start from" picks the approved version's rules on the pin (S5, the default when they
 * differ) or the pinned commit as is. (3) Budgets, each with a
 * one-line explanation. (4) The Hello summary the collector prepared (its first line says the setup runs the baseline and
 * the K noise re-runs (K comes from the pin), which cost model calls). Every field is typed: radios, selects and number fields; no JSON and no
 * free text anywhere.
 */

export const STEP_NAMES = ["Loop repo", "Grader pin", "Budgets", "Approve"] as const;

export interface Budgets {
  iterations: number;
  best_of: number;
  cost_cap_usd: number;
  plateau: number;
  /** RG: runs per candidate on the unseen items (1 to 3) */
  repeats: number;
  proposer: string;
  eval: string;
}

/** A number field's value kept inside its bounds (an empty or non-number entry falls back to the default). */
export function clampTo(
  value: number,
  [lo, hi]: readonly [number, number],
  fallback: number,
  step = 1,
): number {
  if (!Number.isFinite(value)) return fallback;
  const snapped = Math.round(value / step) * step;
  return Math.min(hi, Math.max(lo, Number(snapped.toFixed(2))));
}

/** About how long one version takes to write and score: plan Q3's "10 tries at best of 1 fit the 4 h limit". */
export const VERSION_S = 1_440;

/**
 * The plan's note for best of N against the loop's time limit (Q3: best of 3 at 10 tries may pass 4 h). The suggestion
 * comes from the time limit alone (never from the tries just typed, review M3), and the note goes once the tries fit.
 */
export function wallNote(b: Pick<Budgets, "iterations" | "best_of">, wallS: number): string | null {
  if (b.best_of <= 1) return null;
  const fits = Math.max(1, Math.floor(wallS / (b.best_of * VERSION_S)));
  if (b.iterations <= fits) return null;
  const hours = Math.round((wallS / 3600) * 10) / 10;
  return `Best of ${String(b.best_of)} tries ${String(b.best_of)} versions each time, so a loop takes about ${String(b.best_of)} times as long: with the ${String(hours)} h time limit, about ${String(fits)} tries fit; more may be cut short by the limit.`;
}

export function SetupDialog({
  privacy,
  onClose,
  initialRepo = null,
  initialStart = null,
}: {
  privacy: PrivacyLevel;
  onClose: () => void;
  /** s5-loops-list: the repo to start on (a task card's New loop); used only when the options list it with no problem */
  initialRepo?: string | null;
  /** 5.2 U1: the start the loop page's history asked for ("approved": the live version); it stands in for the pin's
   * default until the user picks a start, and is used only where the pin offers that choice (effectiveStart) */
  initialStart?: StartChoice | null;
}) {
  const client = useQueryClient();
  const [step, setStep] = useState(0);
  const [repo, setRepo] = useState<string | null>(null);
  const [pin, setPin] = useState<string | null>(null);
  const [start, setStart] = useState<StartChoice | null>(null); // null: the pin's default
  const [budgets, setBudgets] = useState<Budgets | null>(null);
  const [prepared, setPrepared] = useState<Prepared | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [started, setStarted] = useState(false);
  const stepHeading = useRef<HTMLHeadingElement>(null);

  const options = useLoopOptions(privacy);
  const usable = options.data?.repos.filter((r) => r.problem === null) ?? [];
  const preselected = usable.some((r) => r.id === initialRepo) ? initialRepo : null;
  const chosenRepo = repo ?? preselected ?? usable[0]?.id ?? null;
  const pinQuery = useQuery({
    queryKey: ["agents-loop-pin", chosenRepo, pin, privacy],
    queryFn: () => fetchLoopPin(chosenRepo ?? "", pin, privacy),
    retry: false,
    enabled: chosenRepo !== null && step >= 1,
    // another pin commit keeps the step (and the focused select) on screen while the new answer comes (review M5);
    // a different repo starts clean
    placeholderData: (previous) => (previous?.repo === chosenRepo ? keepPreviousData(previous) : undefined),
  });
  const pinData = pinQuery.data;
  // U1 review 5: the history's asked-for start holds only for the repo it was asked on
  const askedStart = chosenRepo !== null && chosenRepo === initialRepo ? initialStart : null;
  const chosenStart: StartChoice =
    pinData === undefined ? "pin" : effectiveStart(pinData, start ?? askedStart);
  // ...and when the pin offers no live version to start from, one line says the pinned commit is used instead
  const askedButMissing = askedStart === "approved" && pinData !== undefined && pinData.approved === null;
  const chosenBudgets: Budgets | null =
    budgets ??
    (pinData === undefined
      ? null
      : {
          ...pinData.defaults,
          proposer: pinData.loop.models.proposer,
          eval: pinData.loop.models.eval,
        });

  // a new step puts the focus on its heading (the dialog's own opening focus is Radix's: its first control)
  const firstStep = useRef(true);
  useEffect(() => {
    if (firstStep.current) {
      firstStep.current = false;
      return;
    }
    stepHeading.current?.focus();
  }, [step]);

  const go = (next: number) => {
    setProblem(null);
    setStep(next);
  };
  const prepare = async () => {
    if (chosenRepo === null || pinData === undefined || chosenBudgets === null) return;
    setBusy(true);
    setProblem(null);
    try {
      const answer = await prepareLoop({
        repo: chosenRepo,
        pin: pinData.commit,
        iterations: chosenBudgets.iterations,
        best_of: chosenBudgets.best_of,
        cost_cap_usd: chosenBudgets.cost_cap_usd,
        plateau: chosenBudgets.plateau,
        repeats: chosenBudgets.repeats,
        ...(pinData.approved === null ? {} : { start: chosenStart }), // fix round L4: never to an older collector
        models: { proposer: chosenBudgets.proposer, eval: pinData.loop.models.eval }, // the grader model is pinned
        privacy,
      });
      setPrepared(answer);
      go(3);
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The loop could not be prepared. Nothing was started."));
    } finally {
      setBusy(false);
    }
  };

  let body: ReactNode;
  if (started) {
    body = (
      <>
        <p role="status">The loop is starting. It shows in the Loops list in a moment.</p>
        <div className={dialogStyles["dialogButtons"]}>
          <Button variant="primary" onClick={onClose}>
            Close
          </Button>
        </div>
      </>
    );
  } else if (step === 0) {
    body = (
      <RepoStep
        privacy={privacy}
        options={options.data}
        loading={options.isPending}
        failed={options.isError ? launchProblem(options.error, "The loop repos could not be listed.") : null}
        chosen={chosenRepo}
        onChoose={(id) => {
          setRepo(id);
          setPin(null);
          setStart(null);
          setBudgets(null);
        }}
        onCancel={onClose}
        onNext={() => {
          go(1);
        }}
      />
    );
  } else if (step === 1) {
    body = (
      <>
        {askedButMissing && (
          <p className={styles["notice"]} data-start-missing="">
            {START_MISSING}
          </p>
        )}
        <PinStep
          pin={pinData}
          stale={pinQuery.isPlaceholderData}
          loading={pinQuery.isPending}
          failed={pinQuery.isError ? launchProblem(pinQuery.error, "The grader could not be read.") : null}
          onChoose={(commit) => {
            setPin(commit);
            setStart(null); // another pin: its own default
          }}
          start={chosenStart}
          onStart={setStart}
          onBack={() => {
            go(0);
          }}
          onNext={() => {
            go(2);
          }}
        />
      </>
    );
  } else if (step === 2 && options.data !== undefined && chosenBudgets !== null && pinData !== undefined) {
    body = (
      <BudgetStep
        options={options.data}
        pin={pinData}
        start={chosenStart}
        budgets={chosenBudgets}
        onChange={setBudgets}
        busy={busy}
        onBack={() => {
          go(1);
        }}
        onNext={() => void prepare()}
      />
    );
  } else if (step === 3 && prepared !== null) {
    body = (
      <HelloStep
        id={prepared.launch_id}
        nonce={prepared.nonce}
        summary={prepared.summary}
        presence={prepared.presence}
        mayRunCommands={prepared.may_run_commands}
        summaryLabel="Loop launch summary"
        approveText="Approve with Windows Hello"
        subject="the loop"
        refusedText="Nothing was started."
        failedText="The loop did not start."
        commit={commitLoop}
        purpose={LAUNCH_PURPOSE}
        cancelText="Back"
        onCancel={() => {
          setPrepared(null);
          go(2);
        }}
        onDone={() => {
          setStarted(true);
          // the list, and the options (the repo now has a loop running: s5-loops-list fix round M2)
          void client.invalidateQueries({
            predicate: (q) => q.queryKey[0] === LOOPS_KEY || q.queryKey[0] === LOOP_OPTIONS_KEY,
          });
        }}
      />
    );
  } else {
    body = <p className={styles["muted"]}>Loading…</p>;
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
        <Dialog.Content className={`${dialogStyles["dialog"] ?? ""} ${launchStyles["wideDialog"] ?? ""}`}>
          <Dialog.Title className={dialogStyles["dialogTitle"]}>New loop</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>
            Four steps with safe defaults. Nothing starts until you approve the last one with Windows Hello.
          </Dialog.Description>
          <ol className={styles["steps"]} aria-label="Steps">
            {STEP_NAMES.map((name, i) => (
              <li key={name} aria-current={i === step ? "step" : undefined}>
                {`${String(i + 1)}. ${name}`}
              </li>
            ))}
          </ol>
          <h3 ref={stepHeading} tabIndex={-1} className={styles["pageTitle"]}>
            {`Step ${String(step + 1)} of 4: ${STEP_NAMES[step] ?? ""}`}
          </h3>
          {body}
          {problem !== null && (
            <p role="alert" className={styles["problem"]}>
              {problem}
            </p>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function Buttons({
  onBack,
  backText = "Back",
  onNext,
  nextText = "Next",
  nextDisabled = false,
}: {
  onBack: () => void;
  backText?: string;
  onNext: () => void;
  nextText?: string;
  nextDisabled?: boolean;
}) {
  return (
    <div className={dialogStyles["dialogButtons"]}>
      <Button onClick={onBack}>{backText}</Button>
      <Button variant="primary" onClick={onNext} disabled={nextDisabled}>
        {nextText}
      </Button>
    </div>
  );
}

function RepoStep({
  options,
  loading,
  failed,
  chosen,
  onChoose,
  onCancel,
  onNext,
  privacy,
}: {
  /** S-3 (plan §11): the loop's goal is free text, shown at privacy off only (the options answer carries it at every level) */
  privacy: PrivacyLevel;
  options: LoopOptions | undefined;
  loading: boolean;
  failed: string | null;
  chosen: string | null;
  onChoose: (id: string) => void;
  onCancel: () => void;
  onNext: () => void;
}) {
  const name = useId();
  return (
    <>
      {loading && <p className={styles["muted"]}>Listing the loop repos…</p>}
      {failed !== null && (
        <p role="alert" className={styles["problem"]}>
          {failed}
        </p>
      )}
      {options !== undefined && (
        <fieldset className={styles["fieldset"]}>
          <legend>Which loop repo?</legend>
          {options.repos.length === 0 && (
            <p className={styles["muted"]}>
              No launch repos yet: add the loop repo in Settings → Launch first.
            </p>
          )}
          {options.repos.map((r) => {
            const id = `${name}-${r.id.slice(2)}`;
            return (
              <div key={r.id} className={styles["choice"]}>
                <input
                  type="radio"
                  id={id}
                  name={name}
                  checked={chosen === r.id}
                  disabled={r.problem !== null}
                  onChange={() => {
                    onChoose(r.id);
                  }}
                  aria-describedby={`${id}-what`}
                />
                <label htmlFor={id}>{r.name ?? "A launch repo (name hidden)"}</label>
                <span />
                <span id={`${id}-what`} className={styles["muted"]}>
                  {r.problem ?? `${goalOnSetup(r.goal, privacy)} (counts ${r.noun_plural ?? "items"})`}
                </span>
              </div>
            );
          })}
        </fieldset>
      )}
      <Buttons onBack={onCancel} backText="Cancel" onNext={onNext} nextDisabled={chosen === null} />
    </>
  );
}

/** 5.2 U1, S-3 (plan §11): the goal on the setup screens: shown at privacy off, "Goal hidden" at semi and full (the
 * collector's options answer still carries it at every level, so the screen must not print it). */
export const GOAL_HIDDEN = "Goal hidden";
/** 5.2 U1 review 5: the history asked for the live version, but this pin has none to start from */
export const START_MISSING =
  "No live version to start from was found for this grader: the run starts from the pinned commit as is.";
export function goalOnSetup(goal: string | null, privacy: PrivacyLevel): string {
  if (privacy !== "off") return GOAL_HIDDEN;
  return goal ?? "A loop";
}

/** S5: the start a pin takes: the user's choice, else the pin's default; the pin as is without an approved version
 * whose rules differ (both would start the same rules). */
export function effectiveStart(pin: LoopPin, chosen: StartChoice | null): StartChoice {
  const choosable = pin.approved !== null && chosenCommit(pin)?.same_as_approved === false;
  if (!choosable) return "pin";
  return chosen ?? pin.start_default;
}

function capital(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function chosenCommit(pin: LoopPin) {
  return pin.commits.find((c) => c.commit === pin.commit);
}

/** "approved version 3", or "the approved version" when its number is not known. */
export function approvedName(approved: NonNullable<LoopPin["approved"]>): string {
  return approved.version === null ? "the approved version" : `approved version ${String(approved.version)}`;
}

function StartFrom({
  pin,
  start,
  onStart,
}: {
  pin: LoopPin;
  start: StartChoice;
  onStart: (choice: StartChoice) => void;
}) {
  const name = useId();
  const approved = pin.approved;
  const here = chosenCommit(pin);
  if (approved === null) return null;
  if (here?.same_as_approved !== false) {
    return (
      <p data-start-from="" className={styles["muted"]}>
        {here?.same_as_approved === true
          ? `Start from: this pinned commit as is. Its rules are ${approvedName(approved)}'s.`
          : "Start from: this pinned commit as is."}
      </p>
    );
  }
  const mark = (choice: StartChoice) => (pin.start_default === choice ? " (default)" : "");
  const choices: { value: StartChoice; text: string; what: string }[] = [
    {
      value: "approved",
      text: `${capital(approvedName(approved))}${mark("approved")}`,
      what: `Its rules on this grader${approved.unseen === null ? "" : ` (it scored ${approved.unseen.toFixed(3)} on the unseen ${pin.loop.noun_plural})`}.`,
    },
    {
      value: "pin",
      text: `The pinned commit as is${mark("pin")}`,
      what: here.label === null ? "Its own rules." : `Its own rules (${here.label.split("; ")[0] ?? ""}).`,
    },
  ];
  return (
    <fieldset className={styles["fieldset"]} data-start-from="">
      <legend>Start from</legend>
      {choices.map((c) => {
        const id = `${name}-${c.value}`;
        return (
          <div key={c.value} className={styles["choice"]}>
            <input
              type="radio"
              id={id}
              name={name}
              checked={start === c.value}
              onChange={() => {
                onStart(c.value);
              }}
              aria-describedby={`${id}-what`}
            />
            <label htmlFor={id}>{c.text}</label>
            <span />
            <span id={`${id}-what`} className={styles["muted"]}>
              {c.what}
            </span>
          </div>
        );
      })}
    </fieldset>
  );
}

function PinStep({
  pin,
  stale,
  loading,
  failed,
  onChoose,
  start,
  onStart,
  onBack,
  onNext,
}: {
  pin: LoopPin | undefined;
  /** the previous pin's answer, kept on screen while the new one comes: its label and start choice are not shown */
  stale: boolean;
  loading: boolean;
  failed: string | null;
  onChoose: (commit: string) => void;
  start: StartChoice;
  onStart: (choice: StartChoice) => void;
  onBack: () => void;
  onNext: () => void;
}) {
  const selectId = useId();
  const label = pin === undefined || stale ? null : (chosenCommit(pin)?.label ?? null);
  return (
    <>
      {loading && <p className={styles["muted"]}>Reading the grader…</p>}
      {failed !== null && (
        <p role="alert" className={styles["problem"]}>
          {failed}
        </p>
      )}
      {pin !== undefined && (
        <div className={styles["stack"]}>
          <p className={styles["muted"]}>
            The grader is the part of the loop that scores each version. Pinning it means every version is
            scored by exactly these files; changing the pin later needs Windows Hello again.
          </p>
          <div className={styles["field"]}>
            <label htmlFor={selectId}>Pin the grader at</label>
            <select
              id={selectId}
              value={pin.commit}
              onChange={(e) => {
                onChoose(e.target.value);
              }}
            >
              {pin.commits.map((c, i) => (
                <option key={c.commit} value={c.commit}>
                  {pinOptionText(c, i === 0, c.commit === pin.last_pin)}
                </option>
              ))}
            </select>
          </div>
          {label !== null && (
            <p data-pin-label="" className={styles["muted"]}>
              {`This commit: ${label}.`}
            </p>
          )}
          {!stale && <StartFrom pin={pin} start={start} onStart={onStart} />}
          <p
            data-pin-changes=""
            className={pin.changed !== null && pin.changed.length > 0 ? styles["notice"] : ""}
          >
            {pin.changed === null
              ? `First pin of this loop: every grader file is listed below (${String(pin.files.length)} files).`
              : `Grader changed since the last approved pin: ${String(pin.changed.length)} ${pin.changed.length === 1 ? "file" : "files"}${pin.changed.length > 0 ? ` (${pin.changed.join(", ")})` : ""}.`}
          </p>
          <ul className={styles["files"]} aria-label="Grader files">
            {pin.files.map((f) => (
              <li key={f.path}>
                <span className="mono">{f.path}</span>
                {` · ${String(f.size)} bytes · ${f.author_date}`}
              </li>
            ))}
          </ul>
          {pin.loop.runs_candidate_code && (
            <p className={styles["notice"]}>
              This loop runs code written by an agent (its hidden tests run each version), so it can do
              anything you can. The summary at the last step says how many times at most.
            </p>
          )}
        </div>
      )}
      <Buttons onBack={onBack} onNext={onNext} nextDisabled={pin === undefined || stale} />
    </>
  );
}

/** C9 U-15: a pin choice, "Grader as of 1 h ago (newest) · 11111111", then what the commit holds when served. */
export function pinOptionText(
  c: { commit: string; age_s: number; label: string | null },
  newest: boolean,
  lastPin: boolean,
): string {
  const tags = [...(newest ? ["newest"] : []), ...(lastPin ? ["the last approved pin"] : [])];
  const tagText = tags.length === 0 ? "" : ` (${tags.join(", ")})`;
  return `Grader as of ${agoText(c.age_s)}${tagText} · ${c.commit.slice(0, 8)}${c.label === null ? "" : ` · ${c.label}`}`;
}

const BUDGET_TEXT = {
  iterations:
    "How many tries the loop makes at most. Each try writes and scores one new version (or several with best of N).",
  cost_cap_usd: "The loop stops before a step would pass this much spent (list-price estimates, not a bill).",
  plateau:
    "The loop stops after this many versions in a row are rejected by the rules: it has stopped finding better versions.",
  proposer: "The model that writes each new version.",
} as const;

/** C9 U-12: best of N's help in the loop's own unit ("check days"), not "check items". */
function bestOfHelp(checkLabel: string): string {
  return `How many versions each try writes at once; only the best on the ${checkLabel} goes on.`;
}

/** RG review L3: the repeats help in the loop's own words ("unseen days"), not "items". */
function repeatsHelp(nounPlural: string): string {
  return `How many times the starting version and each version that gets that far are scored on the unseen ${nounPlural}; each one's score is their average. More runs make smaller gains visible, cost more, and add ${pairedName(singularOf(nounPlural))}.`;
}

function NumberField({
  label,
  help,
  value,
  bounds,
  step = 1,
  fallback,
  onChange,
  prefix,
}: {
  label: string;
  help: string;
  value: number;
  bounds: readonly [number, number];
  step?: number;
  fallback: number;
  onChange: (value: number) => void;
  prefix?: string;
}) {
  const id = useId();
  const [text, setText] = useState(String(value));
  // a value pulled back into bounds is said, in a polite live region the field also points at (planner review L-g)
  const [clamped, setClamped] = useState<string | null>(null);
  return (
    <div className={styles["field"]}>
      <label htmlFor={id}>{prefix === undefined ? label : `${label} (${prefix})`}</label>
      <input
        id={id}
        type="number"
        inputMode="decimal"
        min={bounds[0]}
        max={bounds[1]}
        step={step}
        value={text}
        aria-describedby={clamped === null ? `${id}-help` : `${id}-help ${id}-clamped`}
        onChange={(e) => {
          setText(e.target.value);
          const n = e.target.valueAsNumber;
          if (Number.isFinite(n) && n >= bounds[0] && n <= bounds[1])
            onChange(clampTo(n, bounds, fallback, step));
        }}
        onBlur={() => {
          const typed = Number(text);
          const n = clampTo(typed, bounds, value, step);
          setClamped(
            text.trim() !== "" && Number.isFinite(typed) && typed !== n
              ? `${label} set to ${String(n)}: ${typed > n ? "the most" : "the least"} allowed.`
              : null,
          );
          setText(String(n));
          onChange(n);
        }}
      />
      <span id={`${id}-help`} className={styles["muted"]}>
        {`${help} From ${String(bounds[0])} to ${String(bounds[1])}.`}
      </span>
      <span
        id={`${id}-clamped`}
        role="status"
        className={clamped === null ? undefined : styles["notice"]}
        data-clamped=""
      >
        {clamped ?? ""}
      </span>
    </div>
  );
}

function SelectField({
  label,
  help,
  value,
  choices,
  onChange,
}: {
  label: string;
  help: string;
  value: string;
  choices: readonly { value: string; text: string }[];
  onChange: (value: string) => void;
}) {
  const id = useId();
  return (
    <div className={styles["field"]}>
      <label htmlFor={id}>{label}</label>
      <select
        id={id}
        value={value}
        aria-describedby={`${id}-help`}
        onChange={(e) => {
          onChange(e.target.value);
        }}
      >
        {choices.map((c) => (
          <option key={c.value} value={c.value}>
            {c.text}
          </option>
        ))}
      </select>
      <span id={`${id}-help`} className={styles["muted"]}>
        {help}
      </span>
    </div>
  );
}

/** S5 fix round M1: the headroom for the chosen start (an older collector sends one, for its only start). */
export function headroomFor(pin: LoopPin, start: StartChoice): LoopPin["headroom"] {
  return pin.headrooms === null ? pin.headroom : pin.headrooms[start];
}

function BudgetStep({
  options,
  pin,
  start,
  budgets,
  onChange,
  busy,
  onBack,
  onNext,
}: {
  options: LoopOptions;
  pin: LoopPin;
  start: StartChoice;
  budgets: Budgets;
  onChange: (b: Budgets) => void;
  busy: boolean;
  onBack: () => void;
  onNext: () => void;
}) {
  const { bounds } = options;
  const set = (patch: Partial<Budgets>) => {
    onChange({ ...budgets, ...patch });
  };
  const bestOf = [];
  for (let n = bounds.best_of[0]; n <= bounds.best_of[1]; n += 1) bestOf.push(n);
  const repeatChoices = [];
  for (let n = bounds.repeats[0]; n <= bounds.repeats[1]; n += 1) repeatChoices.push(n);
  const note = wallNote(budgets, options.loop_wall_s);
  const nounPlural = pin.loop.noun_plural;
  const unseenLabel = `unseen ${nounPlural}`;
  const checkLabel = `check ${nounPlural}`;
  const paired =
    pin.loop.splits === null
      ? null
      : pairedWarning(pin.loop.splits.unseen, budgets.repeats, unseenLabel, singularOf(nounPlural));
  const room = headroomFor(pin, start);
  const roomWarning =
    room === null
      ? null
      : headroomWarning(room.state, room.share, "this version", checkLabel, nounPlural, pin.loop.direction);
  const models = (list: readonly string[], current: string) =>
    [...new Set([current, ...list])].map((m) => ({ value: m, text: m }));
  return (
    <>
      <div className={styles["stack"]}>
        <NumberField
          label="Tries"
          help={BUDGET_TEXT.iterations}
          value={budgets.iterations}
          bounds={bounds.iterations}
          fallback={pin.defaults.iterations}
          onChange={(n) => {
            set({ iterations: n });
          }}
        />
        <SelectField
          label="Best of"
          help={bestOfHelp(checkLabel)}
          value={String(budgets.best_of)}
          choices={bestOf.map((n) => ({
            value: String(n),
            text: n === 1 ? "1 (one version per try)" : `${String(n)} versions per try`,
          }))}
          onChange={(v) => {
            set({ best_of: Number(v) });
          }}
        />
        {note !== null && <p className={styles["notice"]}>{note}</p>}
        {repeatChoices.length > 1 && (
          <SelectField
            label="Runs per version"
            help={repeatsHelp(nounPlural)}
            value={String(budgets.repeats)}
            choices={repeatChoices.map((n) => ({
              value: String(n),
              text: n === 1 ? `1 (one run on the ${unseenLabel})` : `${String(n)} runs, averaged`,
            }))}
            onChange={(v) => {
              set({ repeats: Number(v) });
            }}
          />
        )}
        {paired !== null && (
          <p data-paired-warning="" className={styles["notice"]}>
            {paired}
          </p>
        )}
        {pin.estimates !== null && (
          <p data-cost-estimate="" className={styles["muted"]}>
            {setupCostText(pin.estimates, budgets.best_of, budgets.repeats, unseenLabel, pin.reruns)}
          </p>
        )}
        {room !== null && (
          <p data-headroom="" className={roomWarning === null ? styles["muted"] : styles["notice"]}>
            {roomWarning ??
              (room.share === null
                ? `Room to show a gain: measured at setup. The loop page warns if this version scores under ${scoreText(room.low)} or over ${scoreText(room.high)} on the ${checkLabel}.`
                : `Room to show a gain: this version scored ${scoreText(room.share)} on the ${checkLabel} in an earlier run, inside ${scoreText(room.low)} to ${scoreText(room.high)}.`)}
          </p>
        )}
        <NumberField
          label="Cost cap"
          prefix="dollars"
          help={BUDGET_TEXT.cost_cap_usd}
          value={budgets.cost_cap_usd}
          bounds={bounds.cost_cap_usd}
          step={0.5}
          fallback={pin.defaults.cost_cap_usd}
          onChange={(n) => {
            set({ cost_cap_usd: n });
          }}
        />
        <NumberField
          label="Stop after rejections in a row"
          help={BUDGET_TEXT.plateau}
          value={budgets.plateau}
          bounds={bounds.plateau}
          fallback={pin.defaults.plateau}
          onChange={(n) => {
            set({ plateau: n });
          }}
        />
        <SelectField
          label="Writer model"
          help={BUDGET_TEXT.proposer}
          value={budgets.proposer}
          choices={models(options.models.proposer, budgets.proposer)}
          onChange={(v) => {
            set({ proposer: v });
          }}
        />
        <p data-grader-model="" className={styles["muted"]}>
          {`Grader model: ${budgets.eval}. It is part of the pinned grader (it scores every version), so it is set in the loop repo, not here.`}
        </p>
        <p className={styles["muted"]}>
          {`Time limit per loop: ${String(Math.round((options.loop_wall_s / 3600) * 10) / 10)} h (a Hello-approved setting). Cost cap ${moneyText(budgets.cost_cap_usd)}.`}
        </p>
      </div>
      <Buttons
        onBack={onBack}
        onNext={onNext}
        nextText={busy ? "Preparing…" : "Prepare the summary"}
        nextDisabled={busy}
      />
    </>
  );
}
