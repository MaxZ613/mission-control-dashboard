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
  commitCard,
  prepareCard,
  type Decision,
  type LoopCard,
  type LoopDetail,
  type LoopPatch,
  type PreparedCard,
} from "./api";
import { HelloStep } from "./HelloStep";
import styles from "./loops.module.css";
import { cardQuestion, needText, NOISE_WORDS, signedText, supersededBy } from "./words";

/*
 * Plan §8.2: the promotion card, in Needs you and on the loop page. One question with the view model's numbers; Approve
 * and Turn down both go through Windows Hello (C5b: no route moves the active version, or drops a candidate, without
 * the proof); Open loop. The details fold holds what deserves a second look: the diff stats, the changed rules (S5
 * item 2: the harness diff itself, folded away, and only with privacy off), the gate lines, the grader pin and how often
 * the unseen items have been looked at. A superseded card says which version replaced it.
 */

const DECISION_WORDS: Record<Decision, { title: string; button: string; done: string }> = {
  // 5.2 D3: approving keeps the version as the one the loop builds on; making it live is its own step (Going live)
  approve: { title: "Approve version", button: "Approve with Windows Hello", done: "approved" },
  turn_down: { title: "Turn down version", button: "Turn down with Windows Hello", done: "turned down" },
};

export function PromotionCard({
  detail,
  card,
  privacy,
  onOpenLoop,
  headingLevel = 3,
  loopLine,
}: {
  detail: LoopDetail;
  card: LoopCard;
  privacy: PrivacyLevel;
  /** shown where the card is not on its loop's page (Needs you) */
  onOpenLoop?: (() => void) | undefined;
  headingLevel?: 3 | 4;
  /** C9 U-2: which loop the card is from, above the question, where the card is away from its loop's page */
  loopLine?: string | undefined;
}) {
  const client = useQueryClient();
  const questionId = useId();
  const [preparing, setPreparing] = useState<Decision | null>(null);
  // the dialog and the "You approved" line use what was prepared (a snapshot), never the card as it is now: a poll can
  // replace the card while Hello is up (review M-a; the callers also key the card by its id)
  const [prepared, setPrepared] = useState<{
    decision: Decision;
    version: number;
    answer: PreparedCard;
  } | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [done, setDone] = useState<{ decision: Decision; version: number } | null>(null);
  const superseded = card.status === "superseded";
  const Heading = headingLevel === 3 ? "h3" : "h4";

  const start = async (decision: Decision) => {
    setPreparing(decision);
    setProblem(null);
    const version = card.version;
    try {
      const answer = await prepareCard(detail.run_id, card.id, decision, privacy);
      setPrepared({ decision, version, answer });
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The decision could not be prepared. Nothing was changed."));
    } finally {
      setPreparing(null);
    }
  };
  const refresh = () => client.invalidateQueries({ predicate: afterLoopChange(detail.run_id) });

  if (superseded) {
    const by = supersededBy(card, detail);
    return (
      <section className={styles["card"]} data-status="superseded" aria-labelledby={questionId}>
        <Heading id={questionId} className={styles["question"]}>
          {`Version ${String(card.version)}: superseded by version ${by === null ? "a later one" : String(by)}`}
        </Heading>
        <CardDetails detail={detail} card={card} privacy={privacy} />
      </section>
    );
  }

  return (
    <section className={styles["card"]} data-status={card.status} aria-labelledby={questionId}>
      {loopLine !== undefined && (
        <p className={styles["rowMeta"]} data-card-loop="">
          {loopLine}
        </p>
      )}
      <Heading id={questionId} className={styles["question"]}>
        {cardQuestion(card, detail.labels)}
      </Heading>
      {done !== null ? (
        <p role="status" className={styles["muted"]}>
          {`You ${DECISION_WORDS[done.decision].done} version ${String(done.version)}.`}
        </p>
      ) : (
        <div
          className={styles["actions"]}
          role="group"
          aria-label={`Your decision on version ${String(card.version)}`}
        >
          <Button variant="primary" disabled={preparing !== null} onClick={() => void start("approve")}>
            {preparing === "approve" ? "Preparing…" : "Approve"}
          </Button>
          <Button disabled={preparing !== null} onClick={() => void start("turn_down")}>
            {preparing === "turn_down" ? "Preparing…" : "Turn down"}
          </Button>
          {onOpenLoop !== undefined && <Button onClick={onOpenLoop}>Open loop</Button>}
        </div>
      )}
      {problem !== null && (
        <p role="alert" className={styles["problem"]}>
          {problem}
        </p>
      )}
      <CardDetails detail={detail} card={card} privacy={privacy} />
      {prepared !== null && (
        <DecisionDialog
          version={prepared.version}
          decision={prepared.decision}
          prepared={prepared.answer}
          onClose={() => {
            setPrepared(null);
          }}
          onDone={() => {
            setDone({ decision: prepared.decision, version: prepared.version });
            setPrepared(null);
            void refresh();
          }}
        />
      )}
    </section>
  );
}

function DecisionDialog({
  version,
  decision,
  prepared,
  onClose,
  onDone,
}: {
  version: number;
  decision: Decision;
  prepared: PreparedCard;
  onClose: () => void;
  onDone: () => void;
}) {
  const closeFocus = useCloseFocus();
  const words = DECISION_WORDS[decision];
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
          <Dialog.Title
            className={dialogStyles["dialogTitle"]}
          >{`${words.title} ${String(version)}?`}</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>
            This is exactly what Windows Hello is asked to approve. Nothing has changed yet.
          </Dialog.Description>
          <HelloStep
            id={prepared.prepare_id}
            nonce={prepared.nonce}
            summary={prepared.summary}
            presence={prepared.presence}
            summaryLabel="Decision summary"
            approveText={words.button}
            subject={`${decision === "approve" ? "approving" : "turning down"} version ${String(version)}`}
            refusedText="Nothing was changed."
            failedText="The decision was not saved. Nothing was changed."
            commit={commitCard}
            purpose={prepared.purpose}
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

/** The card's details fold: ids, commits and gate codes live only here. */
function CardDetails({
  detail,
  card,
  privacy,
}: {
  detail: LoopDetail;
  card: LoopCard;
  privacy: PrivacyLevel;
}) {
  const unseen = detail.labels.unseen;
  // review L3/L4: the improvement carries its word, "the active version" only while it still is, and the rules'
  // heading says "passed" only when every rule did
  const verdict =
    card.improvement > card.bar
      ? NOISE_WORDS.better
      : card.improvement < -card.bar
        ? NOISE_WORDS.worse
        : NOISE_WORDS.within_noise;
  const stillActive = card.status === "pending" && card.against === detail.story.active.version;
  const allPassed = card.gates.every((g) => g.passed);
  return (
    <details className={styles["details"]} data-fold="card-details">
      <summary>Details</summary>
      <dl className={styles["kv"]}>
        <dt>Change</dt>
        <dd>
          {card.diff === null
            ? "Diff stats are not available yet."
            : `${String(card.diff.files)} ${card.diff.files === 1 ? "file" : "files"}, ${String(card.diff.added)} lines added, ${String(card.diff.removed)} removed`}
        </dd>
        {card.status === "pending" && (
          <>
            <dt>Changed rules</dt>
            <dd>
              <ChangedRules card={card} privacy={privacy} />
            </dd>
          </>
        )}
        <dt>Compared with</dt>
        <dd>{`Version ${String(card.against)} (${stillActive ? "the active version" : "the active version when the card was made"}), on ${String(card.unseen_items)} ${unseen}`}</dd>
        {/* 5.2 FX2 (after FX3's one-line glance): a superseding card's parent, which the glance no longer names (C9
            E-8: it was judged against the active version, not the version it builds on); shown only when they differ */}
        {card.replaces !== null && card.parent !== null && card.parent !== card.against && (
          <>
            <dt>Builds on</dt>
            <dd>{`Version ${String(card.parent)}`}</dd>
          </>
        )}
        <dt>Improvement</dt>
        <dd>{`${signedText(card.improvement)} (${needText(card.bar)}): ${verdict}`}</dd>
        <dt>Unseen looks</dt>
        <dd>{`The ${unseen} have been looked at ${String(card.unseen_looks)} ${card.unseen_looks === 1 ? "time" : "times"} with this grader`}</dd>
        <dt>Grader pin</dt>
        <dd className="mono">{detail.meta.pin_commit ?? "not given"}</dd>
        <dt>Version&apos;s commit</dt>
        <dd className="mono">{card.commit}</dd>
        <dt>Card id</dt>
        <dd className="mono">{card.id}</dd>
      </dl>
      <p className={styles["subhead"]}>{allPassed ? "Rules it passed" : "Rules checked"}</p>
      <ul className={styles["gateList"]} aria-label={`Rules for version ${String(card.version)}`}>
        {card.gates.map((g, i) => (
          <li key={`${String(i)}:${g.gate}`} data-passed={g.passed}>
            {g.passed ? "" : "Failed: "}
            {g.reason} <span className="mono">{`(${g.gate}: ${g.code})`}</span>
          </li>
        ))}
      </ul>
    </details>
  );
}

export const PATCH_WORDS = {
  hidden: "Hidden while privacy is on.",
  missing: "The changed rules could not be read.",
  empty: "No change in harness/.",
  show: "Show the changed rules",
  hide: "Hide the changed rules",
  cut: "Cut: the change is longer than 400 lines or 32 KB, so only its start is shown.",
} as const;

type PatchLineKind = "add" | "del" | "hunk" | "meta" | "ctx";

/** The diff's lines (git's last newline ends the last line; it starts no empty one). */
function patchLines(text: string): string[] {
  return (text.endsWith("\n") ? text.slice(0, -1) : text).split("\n");
}

/**
 * Each line's kind. Header lines (`diff --git`, `index`, `--- a/`, `+++ b/`, mode lines...) count only between a file's
 * `diff --git` line and its first `@@`: inside a hunk, a removed rule starting "--" is a removed line and an added one
 * starting "++" an added line.
 */
function lineKinds(lines: readonly string[]): PatchLineKind[] {
  let header = false;
  return lines.map((line) => {
    if (line.startsWith("diff --git ")) {
      header = true;
      return "meta";
    }
    if (line.startsWith("@@")) {
      header = false;
      return "hunk";
    }
    if (header) return "meta";
    if (line.startsWith("+")) return "add";
    if (line.startsWith("-")) return "del";
    return "ctx";
  });
}

function withKinds(text: string): [string, PatchLineKind][] {
  const lines = patchLines(text);
  const kinds = lineKinds(lines);
  return lines.map((line, i) => [line, kinds[i] ?? "ctx"]);
}

/** S5 item 2: the harness diff against the active version, collapsed by default; read-only, served with privacy off. */
function ChangedRules({ card, privacy }: { card: LoopCard; privacy: PrivacyLevel }) {
  const [open, setOpen] = useState(false);
  const blockId = useId();
  if (privacy !== "off") return <>{PATCH_WORDS.hidden}</>;
  const patch: LoopPatch | null = card.patch;
  if (patch === null) return <>{PATCH_WORDS.missing}</>;
  const moved = patch.against_version !== card.parent;
  return (
    <div className={styles["patchFold"]}>
      {moved && (
        <p
          className={styles["patchNote"]}
        >{`Changes against the active version ${String(patch.against_version)}`}</p>
      )}
      {patch.text === "" ? (
        <p className={styles["patchNote"]}>{PATCH_WORDS.empty}</p>
      ) : (
        <>
          <Button
            aria-expanded={open}
            aria-controls={open ? blockId : undefined}
            onClick={() => {
              setOpen((was) => !was);
            }}
          >
            {open ? PATCH_WORDS.hide : PATCH_WORDS.show}
          </Button>
          {open && (
            <>
              <pre
                id={blockId}
                role="region"
                className={`mono ${styles["patch"] ?? ""}`}
                aria-label={`Changed rules of version ${String(card.version)}`}
              >
                {withKinds(patch.text).map(([line, kind], i) => (
                  <span key={i} className={styles["patchLine"]} data-kind={kind}>
                    {line}
                    {"\n"}
                  </span>
                ))}
              </pre>
              {patch.cut && <p className={styles["patchNote"]}>{PATCH_WORDS.cut}</p>}
            </>
          )}
        </>
      )}
    </div>
  );
}
