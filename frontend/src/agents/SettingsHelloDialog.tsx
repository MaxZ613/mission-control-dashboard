import * as Dialog from "@radix-ui/react-dialog";
import { useState } from "react";
import { commitSettingsChange, type PreparedSettings } from "@/api/agents";
import { isHelloGateDigest } from "@/security/helloGate";
import { asPresenceError, getPresenceSigner } from "@/security/presenceSigner";
import { Button } from "@/ui";
import dialogStyles from "@/layout/edit/edit.module.css";
import launchStyles from "@/shell/launch.module.css";
import shellStyles from "@/shell/shell.module.css";
import { HELLO_MISMATCH_TEXT, HELLO_UNAVAILABLE_TEXT, launchProblem, NO_PRESENCE_TEXT } from "./LaunchDialog";
import { SETTINGS_PURPOSE, settingsMessage } from "./launchMessage";
import { SummaryView } from "./SummaryView";

/*
 * B8a H2: a launch-settings change that needs Windows Hello (the template ref, adding or renaming a repo, a looser
 * limit, approving settings edited outside the app). The collector prepared it: this shows its summary (old -> new, the
 * new approval's digest last), signs `change_id \0 nonce \0 doc_sha256` (mc-settings-v1) and commits. Nothing is saved
 * before the commit, and the collector checks the proof again.
 */
export const SETTINGS_HELLO_REFUSED_TEXT = "Windows Hello did not approve the change. Nothing was saved.";
export const DIGEST_MISMATCH_TEXT =
  "The summary does not end with the digest Windows Hello would sign, so it cannot be approved. Nothing was saved.";

export const GATE_DIGEST_TEXT =
  "This approval is not a settings change, so it cannot be approved here. Nothing was saved.";

/** Review M4: the digest the signature covers must be the one the user reads, as the summary's last line. */
export function digestShown(prepared: PreparedSettings): boolean {
  return prepared.summary.split("\n").at(-1) === `Settings digest: ${prepared.doc_sha256}`;
}

function settingsHelloProblem(error: unknown): string {
  const code = asPresenceError(error).code;
  if (code === "mismatch") return HELLO_MISMATCH_TEXT.replace("Nothing was started.", "Nothing was saved.");
  if (code === "not_supported" || code === "not_enrolled")
    return HELLO_UNAVAILABLE_TEXT.replace("Nothing was started.", "Nothing was saved.");
  return SETTINGS_HELLO_REFUSED_TEXT;
}

export function SettingsHelloDialog({
  prepared,
  onClose,
  onSaved,
}: {
  prepared: PreparedSettings;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const digestOk = digestShown(prepared);
  const approve = async () => {
    if (!digestOk) return;
    setBusy(true);
    setProblem(null);
    if (await isHelloGateDigest(prepared.doc_sha256)) {
      // 5.2 AS: the same purpose signs the wipe, autostart-off and pairing approvals; never one of those from here
      setProblem(GATE_DIGEST_TEXT);
      setBusy(false);
      return;
    }
    let signature: string;
    try {
      signature = await getPresenceSigner().sign(
        SETTINGS_PURPOSE,
        settingsMessage(prepared.change_id, prepared.nonce, prepared.doc_sha256),
      );
    } catch (error: unknown) {
      setProblem(settingsHelloProblem(error));
      setBusy(false);
      return;
    }
    try {
      await commitSettingsChange(prepared.change_id, prepared.nonce, signature);
      onSaved();
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The change was not saved."));
      setBusy(false);
    }
  };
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
          <Dialog.Title className={dialogStyles["dialogTitle"]}>Approve this settings change?</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>
            This is exactly what Windows Hello is asked to approve. Nothing is saved yet.
          </Dialog.Description>
          <SummaryView summary={prepared.summary} label="Settings change summary" />
          {!prepared.presence && <p className={shellStyles["row-note"]}>{NO_PRESENCE_TEXT}</p>}
          {!digestOk && (
            <p role="alert" className={shellStyles["agents-problem"]}>
              {DIGEST_MISMATCH_TEXT}
            </p>
          )}
          {problem !== null && (
            <p role="alert" className={shellStyles["agents-problem"]}>
              {problem}
            </p>
          )}
          <div className={dialogStyles["dialogButtons"]}>
            <Button onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button
              variant="primary"
              onClick={() => void approve()}
              disabled={busy || !prepared.presence || !digestOk}
            >
              {busy ? "Waiting for Windows Hello…" : "Approve with Windows Hello"}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
