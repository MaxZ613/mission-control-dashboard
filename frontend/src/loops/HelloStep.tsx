import { useState } from "react";
import { getPresenceSigner, type PresencePurpose } from "@/security/presenceSigner";
import { HELLO_REFUSED_TEXT, helloProblem, launchProblem, NO_PRESENCE_TEXT } from "@/agents/LaunchDialog";
import { launchMessage } from "@/agents/launchMessage";
import { SummaryView } from "@/agents/SummaryView";
import { Button } from "@/ui";
import dialogStyles from "@/layout/edit/edit.module.css";
import shellStyles from "@/shell/shell.module.css";

/*
 * The Hello step every loop action that needs it goes through (a loop launch, approving or turning down a promotion):
 * the summary the collector prepared, exactly what Windows Hello is asked to approve, then a signature over
 * `id \0 nonce \0 sha256(summary)` under the purpose the collector issued the nonce for (a launch: mc-launch-v1; 5.2 D3:
 * a card mc-card-v1, a go-live, revert or shadow its own) and the commit. Nothing changes before the commit, which the collector
 * checks again. Hello signs the summary string as prepared, never this rendering.
 */

export interface HelloStepProps {
  /** the prepare's id and nonce (a launch id, or a promotion's prepare id) */
  id: string;
  nonce: string;
  summary: string;
  presence: boolean;
  mayRunCommands?: boolean;
  summaryLabel: string;
  /** the approve button's own words ("Approve with Windows Hello", "Turn down with Windows Hello") */
  approveText: string;
  /** what Hello was asked to approve, in words ("the loop", "turning down version 3") */
  subject: string;
  /** what a Hello no leaves as it was ("Nothing was changed.") */
  refusedText: string;
  failedText: string;
  commit: (id: string, nonce: string, signature: string) => Promise<unknown>;
  onDone: () => void;
  onCancel: () => void;
  cancelText?: string;
  /** 5.2 D3: the purpose the collector issued the nonce under (its prepare answer says it). 5.2 FX2 (review): required,
   * with no default, so no caller can fall back to the launch purpose by leaving it out */
  purpose: PresencePurpose;
}

/** 5.2 D3: the fixed first lines a promotion's summary opens with (bound into the signed hash; shown in the summary
 * view, never as the headline) */
const FIXED_LINE_RX = /^(Target|Active commit|Against|Split): /; // (5.2 D5: an A/B's two more)

function summaryLead(summary: string): string {
  return summary.split("\n").find((line) => !FIXED_LINE_RX.test(line)) ?? "";
}

export function HelloStep({
  id,
  nonce,
  summary,
  presence,
  mayRunCommands = false,
  summaryLabel,
  approveText,
  subject,
  refusedText,
  failedText,
  commit,
  onDone,
  onCancel,
  cancelText = "Cancel",
  purpose,
}: HelloStepProps) {
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const approve = async () => {
    setBusy(true);
    setProblem(null);
    let signature: string;
    try {
      signature = await getPresenceSigner().sign(purpose, await launchMessage(id, nonce, summary));
    } catch (error: unknown) {
      // the launch dialog's words, made this flow's own (review L1: a card decision is not "the launch")
      const text = helloProblem(error);
      setProblem(
        text === HELLO_REFUSED_TEXT
          ? `Windows Hello did not approve ${subject}. ${refusedText}`
          : text.replace("Nothing was started.", refusedText),
      );
      setBusy(false);
      return;
    }
    try {
      await commit(id, nonce, signature);
      onDone();
    } catch (error: unknown) {
      setProblem(launchProblem(error, failedText));
      setBusy(false);
    }
  };
  // the summary's first line leads (the loop launch's says what the setup costs); the grouped view below may file it
  // under "Other", so it is also shown here, as the collector wrote it
  const lead = summaryLead(summary);
  return (
    <>
      {lead !== "" && (
        <p className={dialogStyles["dialogText"]} data-summary-lead="">
          <strong>{lead}</strong>
        </p>
      )}
      <SummaryView summary={summary} mayRunCommands={mayRunCommands} label={summaryLabel} />
      {!presence && <p className={shellStyles["row-note"]}>{NO_PRESENCE_TEXT}</p>}
      {problem !== null && (
        <p role="alert" className={shellStyles["agents-problem"]}>
          {problem}
        </p>
      )}
      <div className={dialogStyles["dialogButtons"]}>
        <Button onClick={onCancel} disabled={busy}>
          {cancelText}
        </Button>
        <Button variant="primary" onClick={() => void approve()} disabled={busy || !presence}>
          {busy ? "Waiting for Windows Hello…" : approveText}
        </Button>
      </div>
    </>
  );
}
