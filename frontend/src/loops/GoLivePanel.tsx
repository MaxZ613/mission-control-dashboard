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
  commitPromotion,
  preparePromotion,
  stopShadow,
  type PreparedPromotion,
  type PromoteAction,
  type Promotion,
} from "./api";
import { HelloStep } from "./HelloStep";
import styles from "./loops.module.css";
import { shadowExplained } from "./trust";

/*
 * 5.2 D3 (docs/briefs/s5-2-d3-states.md): going live, the shadow test and putting a version back, on the loop page. An
 * approved version waits here; making it live, starting its shadow test and putting back an earlier live version each go
 * through Windows Hello under their own purpose (the prepare answer names it). The collector builds every sentence;
 * this panel only lays them out. Nothing is offered while the loop runs or a shadow test runs; ending a shadow test early
 * needs no Hello (it only stops spending, and nothing goes live).
 */

export const GOLIVE_WORDS = {
  heading: "Going live",
  live: (n: number | null) =>
    n === null ? "Live now: a version with no number" : `Live now: version ${String(n)}`,
  none: "No version is live yet.",
  runLive: "Stop the loop first: nothing goes live, or is put back, while it runs.",
  unreadable: "The loop's history could not be read, so nothing can go live or be put back.",
  nothing: "No approved version is waiting to go live.",
  endEarly: "End the shadow test early",
  leftover:
    "A shadow test is still recorded as running, but nothing is scoring it any more. End it to go on.",
  ending: "Ending…",
  revertHeading: "Put back an earlier live version",
} as const;

const ACTION_WORDS: Record<PromoteAction, { button: string; title: string; hello: string; subject: string }> =
  {
    go_live: {
      button: "Make it live",
      title: "Make version",
      hello: "Make it live with Windows Hello",
      subject: "making",
    },
    shadow: {
      button: "Shadow test first",
      title: "Shadow test version",
      hello: "Start with Windows Hello",
      subject: "the shadow test of",
    },
    revert: {
      button: "Put back",
      title: "Put back version",
      hello: "Put back with Windows Hello",
      subject: "putting back",
    },
  };

function versionName(n: number | null): string {
  return n === null ? "this version" : `version ${String(n)}`;
}

function money(usd: number): string {
  return `$${usd.toFixed(2)}`;
}

export function shadowLine(shadow: NonNullable<Promotion["shadow"]>): string {
  const step =
    shadow.step === "candidate"
      ? "the new version"
      : shadow.step === "active"
        ? "the live version"
        : "the result";
  return `Shadow test of ${versionName(shadow.number)}: ${String(shadow.items)} new items, now on ${step}. Spent ${money(shadow.spent_usd)} of its ${money(shadow.cost_cap_usd)} cap.`;
}

export function GoLivePanel({
  promotion,
  runId,
  privacy,
  labelledBy,
  nounPlural = "items",
}: {
  promotion: Promotion;
  runId: string;
  privacy: PrivacyLevel;
  /** 5.2 UV: inside the trust fold, named by the fold's own name (no heading or card frame of its own) */
  labelledBy?: string;
  /** the loop's own plural noun ("days"), for the shadow test's one-line explanation (D9 P-4/P-6) */
  nounPlural?: string;
}) {
  const client = useQueryClient();
  const headingId = useId();
  const [busy, setBusy] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [prepared, setPrepared] = useState<{ number: number | null; answer: PreparedPromotion } | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const refresh = () => client.invalidateQueries({ predicate: afterLoopChange(runId) });
  const blocked = promotion.blocked !== null;

  const start = async (action: PromoteAction, target: string, number: number | null) => {
    setBusy(`${action}:${target}`);
    setProblem(null);
    setDone(null);
    try {
      const answer = await preparePromotion(promotion.repo, action, target, privacy);
      setPrepared({ number, answer });
    } catch (error: unknown) {
      setProblem(launchProblem(error, "That could not be prepared. Nothing was changed."));
    } finally {
      setBusy(null);
    }
  };
  const endEarly = async () => {
    setBusy("end");
    setProblem(null);
    try {
      await stopShadow(promotion.repo);
      setDone("The shadow test was ended early. Nothing went live.");
      void refresh();
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The shadow test could not be ended. Try again."));
    } finally {
      setBusy(null);
    }
  };

  return (
    <section
      className={labelledBy === undefined ? styles["card"] : styles["partBody"]}
      aria-labelledby={labelledBy ?? headingId}
      data-golive=""
    >
      {labelledBy === undefined && (
        <h3 id={headingId} className={styles["question"]}>
          {GOLIVE_WORDS.heading}
        </h3>
      )}
      <p className={styles["muted"]} data-golive-active="">
        {promotion.active === null ? GOLIVE_WORDS.none : GOLIVE_WORDS.live(promotion.active.number)}
      </p>
      {/* D9 P-6: the shadow test explained once, where it first shows (a test running or left over, or offered) */}
      {(promotion.shadow !== null ||
        promotion.blocked === "shadow_running" ||
        promotion.candidates.some((c) => c.shadow_possible || c.result !== null)) && (
        <p className={styles["muted"]} data-shadow-explained="">
          {shadowExplained(nounPlural)}
        </p>
      )}
      {promotion.blocked === "run_live" && <p className={styles["notice"]}>{GOLIVE_WORDS.runLive}</p>}
      {promotion.worn !== null && promotion.candidates.length > 0 && (
        <p className={styles["notice"]} data-golive-worn="">
          {promotion.worn}
        </p>
      )}
      {promotion.blocked === "history_unreadable" && (
        <p className={styles["notice"]}>{GOLIVE_WORDS.unreadable}</p>
      )}
      {(promotion.shadow !== null || promotion.blocked === "shadow_running") && (
        <div data-golive-shadow="">
          <p role="status">
            {promotion.shadow !== null ? shadowLine(promotion.shadow) : GOLIVE_WORDS.leftover}
          </p>
          <Button disabled={busy !== null} onClick={() => void endEarly()}>
            {busy === "end" ? GOLIVE_WORDS.ending : GOLIVE_WORDS.endEarly}
          </Button>
        </div>
      )}
      {promotion.readable && promotion.candidates.length === 0 && promotion.shadow === null && (
        <p className={styles["muted"]}>{GOLIVE_WORDS.nothing}</p>
      )}
      {promotion.candidates.map((c) => (
        <div key={c.id} data-golive-candidate={c.number ?? ""}>
          <p>{c.question}</p>
          {c.state === "approved" && (
            <div
              className={styles["actions"]}
              role="group"
              aria-label={`Going live: ${versionName(c.number)}`}
            >
              {c.shadow_possible && (
                <Button
                  variant={c.recommend === "shadow" ? "primary" : "default"}
                  disabled={blocked || busy !== null}
                  onClick={() => void start("shadow", c.id, c.number)}
                >
                  {busy === `shadow:${c.id}` ? "Preparing…" : ACTION_WORDS.shadow.button}
                </Button>
              )}
              <Button
                variant={c.recommend === "go_live" ? "primary" : "default"}
                disabled={blocked || busy !== null}
                onClick={() => void start("go_live", c.id, c.number)}
              >
                {busy === `go_live:${c.id}` ? "Preparing…" : ACTION_WORDS.go_live.button}
              </Button>
            </div>
          )}
        </div>
      ))}
      {promotion.reverts.length > 0 && (
        <>
          <p className={styles["subhead"]}>{GOLIVE_WORDS.revertHeading}</p>
          <ul className={styles["list"]} aria-label={GOLIVE_WORDS.revertHeading}>
            {promotion.reverts.map((r) => (
              <li key={r.id} data-golive-revert={r.number ?? ""}>
                <Button
                  disabled={blocked || busy !== null}
                  onClick={() => void start("revert", r.id, r.number)}
                >
                  {busy === `revert:${r.id}`
                    ? "Preparing…"
                    : `${ACTION_WORDS.revert.button} ${versionName(r.number)}`}
                </Button>
              </li>
            ))}
          </ul>
        </>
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
        <PromotionDialog
          number={prepared.number}
          prepared={prepared.answer}
          onClose={() => {
            setPrepared(null);
          }}
          onDone={() => {
            const a = prepared.answer.action;
            const name = versionName(prepared.number);
            setDone(
              a === "go_live"
                ? `${name[0]?.toUpperCase() ?? ""}${name.slice(1)} is live.`
                : a === "revert"
                  ? `${name[0]?.toUpperCase() ?? ""}${name.slice(1)} is live again.`
                  : `The shadow test of ${name} started.`,
            );
            setPrepared(null);
            void refresh();
          }}
        />
      )}
    </section>
  );
}

function PromotionDialog({
  number,
  prepared,
  onClose,
  onDone,
}: {
  number: number | null;
  prepared: PreparedPromotion;
  onClose: () => void;
  onDone: () => void;
}) {
  const closeFocus = useCloseFocus();
  const words = ACTION_WORDS[prepared.action];
  const name = number === null ? "" : ` ${String(number)}`;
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
          <Dialog.Title className={dialogStyles["dialogTitle"]}>
            {prepared.action === "go_live" ? `${words.title}${name} live?` : `${words.title}${name}?`}
          </Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>
            This is exactly what Windows Hello is asked to approve. Nothing has changed yet.
          </Dialog.Description>
          <HelloStep
            id={prepared.prepare_id}
            nonce={prepared.nonce}
            summary={prepared.summary}
            presence={prepared.presence}
            purpose={prepared.purpose}
            summaryLabel="Summary"
            approveText={words.hello}
            subject={`${words.subject} ${versionName(number)}${prepared.action === "go_live" ? " live" : ""}`}
            refusedText="Nothing was changed."
            failedText="Nothing was changed."
            commit={commitPromotion}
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
