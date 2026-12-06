import * as Dialog from "@radix-ui/react-dialog";
import { useRef, useState, type ReactNode } from "react";
import { commitLaunch, type Prepared } from "@/api/agents";
import { ApiError } from "@/api/client";
import { asPresenceError, getPresenceSigner } from "@/security/presenceSigner";
import { settingsPath } from "@/shell/settingsLink";
import { LAUNCH_PURPOSE, launchMessage } from "./launchMessage";
import { SummaryView } from "./SummaryView";
import { Button } from "@/ui";
import dialogStyles from "@/layout/edit/edit.module.css";
import launchStyles from "@/shell/launch.module.css";
import shellStyles from "@/shell/shell.module.css";

/*
 * B7: the one approval step every launch goes through (the smoke test in Settings → Launch, a resume on the Agents page;
 * B8's launch dialog later). It shows the summary prepare built, exactly what Windows Hello is asked to approve, signs
 * `launch_id \0 nonce \0 sha256(summary)` with the presence signer and commits. Nothing starts before the commit.
 */

/** b9b F7, review R10: a dialog's `onCloseAutoFocus` and `acted()`. A cancel puts the focus back on the control that
 * opened it (Radix), or on `fallbackFocus()` when that control is gone. After the action (`acted()`: stopped, started),
 * the focus always goes to `fallbackFocus()`: the action changes the row under its opener (a stopped run has no Stop
 * button, a started step no Next step), and whether the new answer has reached the page when the dialog closes is a
 * race, so "is the opener still there" can't be read at that moment. */
export function useCloseFocus(fallbackFocus?: () => HTMLElement | null) {
  const [opener] = useState(() => document.activeElement);
  const done = useRef(false);
  const onCloseAutoFocus = (event: Event) => {
    if (!done.current && opener instanceof HTMLElement && opener.isConnected) return; // (Radix puts it back there)
    const target = fallbackFocus?.() ?? null;
    if (target === null) return;
    event.preventDefault();
    target.focus();
  };
  const acted = () => {
    done.current = true;
  };
  return { onCloseAutoFocus, acted };
}

/** The launcher's own refusals carry a fixed sentence (server.py re-checks its shape): shown as is. */
const LAUNCHER_ERRORS = /^[a-z][a-z ]{0,39}$/;

export function launchProblem(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    if (error.error === "collector down") return "The collector is not running. Start it and try again.";
    if (error.error === "timeout") return "The collector did not answer in time. Try again.";
    if (error.error === "no signer" || error.error === "agents unavailable")
      return "Agents data needs the app secret: start the collector once, then restart the app.";
    if (
      error.error !== null &&
      LAUNCHER_ERRORS.test(error.error) &&
      [400, 403, 404, 409, 503].includes(error.status) &&
      error.error !== "collector unverified" &&
      error.error !== "unverified answer"
    )
      return error.message;
  }
  return fallback;
}

// s4-ui: Security is in Settings → Launch & approvals
export const NO_PRESENCE_TEXT = `Windows Hello is not on for launches (${settingsPath("launch")}), so a launch can be prepared and reviewed but not started.`;
export const HELLO_REFUSED_TEXT = "Windows Hello did not approve the launch. Nothing was started.";
export const HELLO_MISMATCH_TEXT = `This device's Hello key is not the one the collector trusts (${settingsPath("launch")}). Nothing was started.`;
export const HELLO_UNAVAILABLE_TEXT = `Windows Hello is not available here (${settingsPath("launch")}). Nothing was started.`;

/** B1's signer errors, in words (a no, a mismatch before any dialog, no Hello at all). */
export function helloProblem(error: unknown): string {
  const code = asPresenceError(error).code;
  if (code === "mismatch") return HELLO_MISMATCH_TEXT;
  if (code === "not_supported" || code === "not_enrolled") return HELLO_UNAVAILABLE_TEXT;
  return HELLO_REFUSED_TEXT;
}

export function LaunchDialog({
  title,
  prepared,
  presence,
  onClose,
  onStarted,
  note,
  fallbackFocus,
}: {
  title: string;
  prepared: Prepared;
  presence: boolean;
  onClose: () => void;
  onStarted: () => void;
  /** where the focus goes on close when the control that opened it is gone (useCloseFocus) */
  fallbackFocus?: () => HTMLElement | null;
  /** B8c: what the dialog says beside the signed summary (a launch request's claimed asker; never part of what Hello signs) */
  note?: ReactNode;
}) {
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const closeFocus = useCloseFocus(fallbackFocus);
  const approve = async () => {
    setBusy(true);
    setProblem(null);
    let signature: string;
    try {
      const message = await launchMessage(prepared.launch_id, prepared.nonce, prepared.summary);
      signature = await getPresenceSigner().sign(LAUNCH_PURPOSE, message);
    } catch (error: unknown) {
      setProblem(helloProblem(error));
      setBusy(false);
      return;
    }
    try {
      await commitLaunch(prepared.launch_id, prepared.nonce, signature);
      closeFocus.acted();
      onStarted();
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The launch did not start."));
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
        <Dialog.Content
          className={`${dialogStyles["dialog"] ?? ""} ${launchStyles["wideDialog"] ?? ""}`}
          onCloseAutoFocus={closeFocus.onCloseAutoFocus}
        >
          <Dialog.Title className={dialogStyles["dialogTitle"]}>{title}</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>
            This is exactly what Windows Hello is asked to approve. Nothing has started yet.
          </Dialog.Description>
          {note}
          {/* B8a: the same lines, grouped; Hello signs the summary string as prepare sent it */}
          <SummaryView
            summary={prepared.summary}
            mayRunCommands={prepared.may_run_commands}
            label="Launch summary"
          />
          {!presence && <p className={shellStyles["row-note"]}>{NO_PRESENCE_TEXT}</p>}
          {problem !== null && (
            <p role="alert" className={shellStyles["agents-problem"]}>
              {problem}
            </p>
          )}
          <div className={dialogStyles["dialogButtons"]}>
            <Button onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button variant="primary" onClick={() => void approve()} disabled={busy || !presence}>
              {busy ? "Waiting for Windows Hello…" : "Approve with Windows Hello"}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
