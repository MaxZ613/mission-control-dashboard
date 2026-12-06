import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";
import {
  enrolPresence,
  fetchPresence,
  LAUNCHES_KEY,
  presenceChallenge,
  removePresence,
  type PresenceAlertKind,
  type PresenceState,
} from "@/api/agents";
import { ApiError } from "@/api/client";
import { Button, Card, Row, StatusPill } from "@/ui";
import shellStyles from "@/shell/shell.module.css";
import {
  asPresenceError,
  getPresenceSigner,
  keyFingerprint,
  presenceMessage,
  type HelloStatus,
  type PresenceErrorCode,
  type PresenceSigner,
} from "./presenceSigner";
import styles from "./security.module.css";

/*
 * B1: Settings → Security. Two views of the one key: this device's Windows Hello (the Rust side, or the demo stand-in)
 * and the collector's enrolled key. They must be the same key (`matches`); if not, the dashboard's key is not this
 * device's Hello key, launches stay off and the user is told how to start over. Enrol, re-confirm (after the collector
 * saw its key file change: signed by this device's key, which the collector checks against the last key it accepted)
 * and remove all go through Hello; nothing here ever holds a private key.
 */

/** Second review item 1: what B1 is, plainly. Detection, not prevention, and the one thing it can't see. */
export const SCOPE_TEXT =
  "Hello detects tampering, it doesn't prevent it. A change to the collector's key file, or to its state file alone, is caught. An agent you " +
  "allowed to run any command can still stop the collector and replace both of its files; only this page notices " +
  "that, as a key mismatch.";
export const UNSUPPORTED_TEXT =
  "Set up Windows Hello (a PIN is enough) in Windows Settings → Accounts → Sign-in options.";
export const NOT_ENROLLED_TEXT =
  "No Hello key yet. Enrol one so launches can prove they come from you (Hello asks every time).";
export const MISMATCH_TEXT =
  "The dashboard's key is not this device's Hello key, so launches stay off. If you didn't change it, an agent may have.";
export const CHANGED_TEXT =
  "The Hello key changed outside the dashboard: re-confirm in Settings. Launches stay off until you do.";
export const UNREADABLE_TEXT = "The enrolled key file can't be read, so launches stay off.";
export const DEMO_KEY_TEXT = "The enrolled key is the demo key, which is refused here, so launches stay off.";
export const COLLECTOR_DOWN_TEXT = "The collector isn't running, so the Hello key can't be checked.";
export const HELLO_FAILED_TEXT = "Windows Hello couldn't be checked. Try again.";
/** The way out when no Hello key the collector accepted can sign (a lost key, a planted one): both files, by hand. */
export const HAND_DELETE_TEXT =
  "To start over, stop the collector, delete presence-key.json and presence-state.json in " +
  "%LOCALAPPDATA%\\MissionControl\\agents, then enrol again.";
export const RESET_TEXT = "The collector has no Hello key it accepted that could confirm this one.";
export const DEMO_SIGNER_TEXT =
  "Demo presence key: this browser build signs with a fixed test key instead of Windows Hello.";

export const ALERT_TEXT: Record<PresenceAlertKind, string> = {
  enrolled: "A Hello key was enrolled",
  changed: "The Hello key changed outside the dashboard",
  removed: "The Hello key was removed",
};

const ACTION_ERRORS: Record<PresenceErrorCode, string> = {
  cancelled: "Windows Hello was cancelled. Nothing changed.",
  not_supported: UNSUPPORTED_TEXT,
  not_enrolled: "This device's Hello holds no key for the dashboard.",
  mismatch: MISMATCH_TEXT,
  failed: "That didn't work. Nothing changed.",
};

function actionError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.error === "proof refused") return "The collector refused the Hello signature. Nothing changed.";
    if (error.error === "collector down") return COLLECTOR_DOWN_TEXT;
    // no key the collector accepted can confirm this one (or a key appeared meanwhile): only the hand reset helps
    if (error.error === "key exists" || error.error === "reset needed")
      return `${RESET_TEXT} ${HAND_DELETE_TEXT}`;
    return ACTION_ERRORS.failed;
  }
  return ACTION_ERRORS[asPresenceError(error).code];
}

interface Loaded {
  collector: PresenceState | "down";
  hello: HelloStatus | PresenceErrorCode;
}

/** "3d613af5 69529b78 ...": eight groups of eight, easier to compare by eye. */
export function groupFingerprint(fingerprint: string): string {
  return (fingerprint.match(/.{1,8}/g) ?? []).join(" ");
}

function when(value: string | null): string {
  if (value === null) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString();
}

type View =
  | { kind: "down" }
  | { kind: "hello-failed" }
  | { kind: "unsupported" }
  | { kind: "mismatch" }
  | { kind: "off"; text: string }
  | { kind: "not-enrolled" }
  | { kind: "enrolled" };

export function viewOf({ collector, hello }: Loaded): View {
  if (collector === "down") return { kind: "down" };
  if (hello === "mismatch") return { kind: "mismatch" }; // Rust refused the collector's key (the demo key)
  if (typeof hello === "string") return { kind: "hello-failed" };
  if (!hello.supported) return { kind: "unsupported" };
  // Off (second review item 1): whatever the key file holds now (another key, none, garbage), re-confirming signs with
  // THIS device's key, and the collector accepts it only if that is the last key it accepted. So off comes first, even
  // before a mismatch (a swapped-in key), and always offers Re-confirm plus the hand reset if that is refused.
  if (collector.off_reason === "changed") return { kind: "off", text: CHANGED_TEXT };
  if (collector.off_reason === "unreadable") return { kind: "off", text: UNREADABLE_TEXT };
  if (collector.off_reason === "demo_key") return { kind: "off", text: DEMO_KEY_TEXT };
  if (collector.fingerprint !== null && !hello.matches) return { kind: "mismatch" };
  return collector.fingerprint === null ? { kind: "not-enrolled" } : { kind: "enrolled" };
}

async function load(signer: PresenceSigner): Promise<Loaded> {
  const [collector, hello] = await Promise.allSettled([fetchPresence(), signer.status()]);
  return {
    collector: collector.status === "fulfilled" ? collector.value : "down",
    hello: hello.status === "fulfilled" ? hello.value : asPresenceError(hello.reason).code,
  };
}

/** Enrol this device's key: the first key as it is (never enrolled, or removed), else re-confirmed with this key's own
 * signature over a challenge (`proof`: presence is off; the collector checks it with the last key it accepted). */
async function enrol(signer: PresenceSigner, proof: boolean): Promise<void> {
  const key = await signer.enroll();
  if (!proof) {
    await enrolPresence(key);
    return;
  }
  const fingerprint = await keyFingerprint(key.public_key_spki_der_b64);
  const nonce = await presenceChallenge("mc-enrol-v1", fingerprint);
  const signature = await signer.sign("mc-enrol-v1", presenceMessage(nonce, fingerprint));
  await enrolPresence({ ...key, nonce, signature });
}

async function remove(signer: PresenceSigner, current: string): Promise<void> {
  const nonce = await presenceChallenge("mc-remove-v1", current);
  const signature = await signer.sign("mc-remove-v1", presenceMessage(nonce, current));
  await removePresence(nonce, signature);
}

/** `active` (b9b F5): the tab is the one shown. The key's state (a signed collector read and a Hello status call) is
 * loaded the first time the tab shows, not while it is hidden behind another one. */
export function SecuritySettings({
  signer: given,
  active = true,
}: {
  signer?: PresenceSigner;
  active?: boolean;
}) {
  const signer = given ?? getPresenceSigner();
  const [shown, setShown] = useState(active);
  if (active && !shown) setShown(true); // (adjust state on a prop change: once shown, it stays loaded)
  const client = useQueryClient();
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const refresh = useCallback(async () => {
    setLoaded(await load(signer));
  }, [signer]);
  useEffect(() => {
    if (!shown) return undefined;
    let live = true;
    void load(signer).then((next) => {
      if (live) setLoaded(next);
    });
    return () => {
      live = false;
    };
  }, [signer, shown]);
  const act = async (action: () => Promise<void>) => {
    setBusy(true);
    setProblem(null);
    try {
      await action();
    } catch (error: unknown) {
      setProblem(actionError(error));
    } finally {
      await refresh();
      // B9a fix round M1: whether the launch settings are approved depends on the enrolled key, so an enrol or a removal
      // changes the Launch card's answer at once (not at its next poll)
      void client.invalidateQueries({ queryKey: [LAUNCHES_KEY] });
      setBusy(false);
    }
  };
  const view = loaded === null ? null : viewOf(loaded);
  const state = loaded !== null && loaded.collector !== "down" ? loaded.collector : null;
  const fingerprint = state?.fingerprint ?? null;
  const enrolButton = (label: string, proof: boolean) => (
    <Button
      variant="primary"
      disabled={busy}
      onClick={() => {
        void act(() => enrol(signer, proof));
      }}
    >
      {label}
    </Button>
  );
  return (
    <Card header={{ title: "Security" }} className={shellStyles["settings-card"] ?? ""}>
      <Row>
        <div>
          <div>Windows Hello</div>
          <div className={shellStyles["row-note"]}>Proves a launch comes from you, not an agent</div>
        </div>
        {view === null ? (
          <StatusPill tone="muted">Checking</StatusPill>
        ) : view.kind === "enrolled" ? (
          <StatusPill tone="ok">Enrolled</StatusPill>
        ) : view.kind === "not-enrolled" ? (
          <StatusPill tone="muted">Not enrolled</StatusPill>
        ) : view.kind === "unsupported" || view.kind === "down" || view.kind === "hello-failed" ? (
          <StatusPill tone="warn">Unavailable</StatusPill>
        ) : (
          <StatusPill tone="bad">Off</StatusPill>
        )}
      </Row>
      {view?.kind === "down" && <p className={styles["note"]}>{COLLECTOR_DOWN_TEXT}</p>}
      {view?.kind === "hello-failed" && (
        <Row>
          <span className={shellStyles["row-note"]}>{HELLO_FAILED_TEXT}</span>
          <Button
            disabled={busy}
            onClick={() => {
              void refresh();
            }}
          >
            Check again
          </Button>
        </Row>
      )}
      {view?.kind === "unsupported" && <p className={styles["note"]}>{UNSUPPORTED_TEXT}</p>}
      {view?.kind === "mismatch" && (
        <>
          <p role="alert" className={styles["warning"]}>
            {MISMATCH_TEXT}
          </p>
          <p className={styles["note"]}>{HAND_DELETE_TEXT}</p>
        </>
      )}
      {view?.kind === "off" && (
        <>
          <p role="alert" className={styles["warning"]}>
            {view.text}
          </p>
          <Row>{enrolButton("Re-confirm with Hello", true)}</Row>
          {/* if this device's key isn't the one the collector last accepted, only the hand reset helps */}
          <p className={styles["note"]}>{HAND_DELETE_TEXT}</p>
        </>
      )}
      {view?.kind === "not-enrolled" && (
        <Row>
          <span className={shellStyles["row-note"]}>{NOT_ENROLLED_TEXT}</span>
          {enrolButton("Enrol Hello key", false)}
        </Row>
      )}
      {fingerprint !== null && state !== null && view?.kind !== "down" && (
        <Row>
          <div>
            <div>Key fingerprint</div>
            <div data-testid="presence-fingerprint" className={`mono ${styles["fingerprint"] ?? ""}`}>
              {groupFingerprint(fingerprint)}
            </div>
            <div className={shellStyles["row-note"]}>
              Enrolled {when(state.enrolled_at)} · TPM-backed:{" "}
              {state.tpm_backed === null ? "unknown" : state.tpm_backed ? "yes" : "no"}
            </div>
          </div>
          {view?.kind === "enrolled" && (
            <Button
              disabled={busy}
              onClick={() => {
                void act(() => remove(signer, fingerprint));
              }}
            >
              Remove Hello key
            </Button>
          )}
        </Row>
      )}
      {problem !== null && (
        <p role="alert" className={styles["warning"]}>
          {problem}
        </p>
      )}
      {state !== null && state.alerts.length > 0 && (
        <ul className={styles["alerts"]} aria-label="Hello key alerts">
          {[...state.alerts]
            .reverse()
            .slice(0, 5)
            .map((alert) => (
              <li key={alert.alert_id}>
                {ALERT_TEXT[alert.kind]}
                <span className={styles["alert-time"]}>{when(alert.raised_at)}</span>
              </li>
            ))}
        </ul>
      )}
      {signer.demo && <p className={styles["note"]}>{DEMO_SIGNER_TEXT}</p>}
      <p className={styles["note"]}>{SCOPE_TEXT}</p>
    </Card>
  );
}
