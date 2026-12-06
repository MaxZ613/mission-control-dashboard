import * as Dialog from "@radix-ui/react-dialog";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { AGENTS_KEYS, changeAgentsSettings } from "@/api/agents";
import { useSource } from "@/api/useSource";
import { approveWithHello, HELLO_GATE_NOTE, helloGateProblem } from "@/security/helloGate";
import { Button, Card, Row } from "@/ui";
import dialogStyles from "@/layout/edit/edit.module.css";
import shellStyles from "@/shell/shell.module.css";
import { commandText, resultText, sourceText } from "./desk";
import { clockText, quietProblem } from "./quiet";
import styles from "./alerts.module.css";

/*
 * 5.2 CM: Settings → Notifications → Desk. Pairing makes the desk key in the collector's private folder (a new pairing
 * makes a new key, which ends the old one); Unpair removes it. The key never reaches the app. Below, the desk's recent
 * commands as the collector logged them: time, how it was given, what it was, and what came of it (never a run's name).
 */

export const DESK_TITLE = "Desk";
export const DESK_NOTE =
  "The desk can mark seen, snooze or open finished turns, and turn focus on or off. It never touches anything " +
  "waiting on you. A reply you say to it waits here for you to copy, paste and send yourself.";
export const PAIRED_TEXT = "Paired. Pairing again makes a new key and ends the old one.";
export const UNPAIRED_TEXT = "Not paired: the desk's commands are refused.";
export const NO_COMMANDS_TEXT = "No desk commands yet.";

/** 5.2 AS: pairing and unpairing ask Windows Hello first (an agent can no longer do either through the dashboard in your
 * name; with your file rights it can still write or delete the desk-key file). */
export const DESK_HELLO = {
  pair: {
    title: "Pair the desk?",
    text: "The collector makes a new desk key. A desk paired before stops working until it gets the new key.",
    button: "Pair with Windows Hello",
    refused: "Windows Hello did not approve the pairing. Nothing was changed.",
  },
  unpair: {
    title: "Unpair the desk?",
    text: "The desk key is removed, and the desk's commands are refused until you pair it again.",
    button: "Unpair with Windows Hello",
    refused: "Windows Hello did not approve unpairing. The desk is still paired.",
  },
} as const;

function DeskHelloDialog({
  to,
  onDone,
  onCancel,
}: {
  to: "pair" | "unpair";
  onDone: () => Promise<void>;
  onCancel: () => void;
}) {
  const words = DESK_HELLO[to];
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const approve = async () => {
    setBusy(true);
    setProblem(null);
    try {
      const hello = await approveWithHello(to === "pair" ? "desk_pair" : "desk_unpair");
      await changeAgentsSettings({ desk: to, hello });
      await onDone();
    } catch (error: unknown) {
      setProblem(helloGateProblem(error, words.refused) ?? quietProblem(error));
      setBusy(false);
    }
  };
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open && !busy) onCancel();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={dialogStyles["overlay"]} />
        <Dialog.Content className={dialogStyles["dialog"]}>
          <Dialog.Title className={dialogStyles["dialogTitle"]}>{words.title}</Dialog.Title>
          <Dialog.Description className={dialogStyles["dialogText"]}>{words.text}</Dialog.Description>
          <p className={shellStyles["row-note"]}>{HELLO_GATE_NOTE}</p>
          {problem !== null && (
            <p role="alert" className={shellStyles["agents-problem"]}>
              {problem}
            </p>
          )}
          <div className={dialogStyles["dialogButtons"]}>
            <Button onClick={onCancel} disabled={busy}>
              Cancel
            </Button>
            <Button variant="primary" onClick={() => void approve()} disabled={busy}>
              {busy ? "Waiting for Windows Hello…" : words.button}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export function DeskSettings() {
  const desk = useSource("agents-attention", { raw: true }).data?.desk ?? null;
  const client = useQueryClient();
  const [asking, setAsking] = useState<"pair" | "unpair" | null>(null);
  const busy = asking !== null;
  const change = (to: "pair" | "unpair") => {
    setAsking(to);
  };
  const done = async () => {
    setAsking(null);
    await client.invalidateQueries({
      predicate: (query) => (AGENTS_KEYS as readonly unknown[]).includes(query.queryKey[0]),
    });
  };
  const paired = desk?.paired === true;
  const recent = desk?.recent ?? [];
  return (
    <Card header={{ title: DESK_TITLE }} className={shellStyles["settings-card"] ?? ""}>
      <Row>
        <div>
          <span>Pair the desk</span>
          <div className={shellStyles["row-note"]}>{DESK_NOTE}</div>
          <div className={shellStyles["row-note"]}>
            {desk === null ? "" : paired ? PAIRED_TEXT : UNPAIRED_TEXT}
          </div>
        </div>
        <span className={styles["controls"]}>
          <Button
            disabled={busy || desk === null}
            onClick={() => {
              change("pair");
            }}
          >
            {paired ? "Pair again" : "Pair the desk"}
          </Button>
          {paired && (
            <Button
              disabled={busy}
              onClick={() => {
                change("unpair");
              }}
            >
              Unpair
            </Button>
          )}
        </span>
      </Row>
      {asking !== null && (
        <DeskHelloDialog
          to={asking}
          onDone={done}
          onCancel={() => {
            setAsking(null);
          }}
        />
      )}
      {desk !== null && (paired || recent.length > 0) && (
        <>
          <h3 className={styles["deskHeading"]}>Recent desk commands</h3>
          {recent.length === 0 ? (
            <p className={styles["note"]}>{NO_COMMANDS_TEXT}</p>
          ) : (
            <ul aria-label="Recent desk commands, newest first" className={styles["deskLog"]}>
              {recent.map((entry, n) => (
                <li key={`${entry.id ?? "x"}-${String(n)}`} className={styles["deskRow"]}>
                  <span className={styles["when"]}>{clockText(entry.at)}</span>
                  <span>{commandText(entry)}</span>
                  <span className={styles["when"]}>{sourceText(entry)}</span>
                  <span className={entry.result === "refused" ? styles["problem"] : styles["when"]}>
                    {resultText(entry)}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </Card>
  );
}
