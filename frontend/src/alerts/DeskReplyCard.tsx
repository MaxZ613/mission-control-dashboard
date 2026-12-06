import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { AGENTS_KEYS, deskReply, type DeskReply, type Focus, type YourTurnItem } from "@/api/agents";
import { useSource } from "@/api/useSource";
import { useSettings } from "@/settings";
import { canOpenSession, openSession } from "@/agents/session";
import { Button } from "@/ui";
import { useNow } from "@/widgets/clock";
import {
  afterTap,
  canReadBack,
  CARD_TITLE,
  CHANGED_TEXT,
  CLEAR_YOURSELF,
  copyReply,
  GATE_NOTE,
  GONE_TEXT,
  markerToShow,
  PROBLEM_TEXT,
  replyTarget,
  clearLater,
  sameAsShown,
  timeLeft,
  USE_NOTE,
  type ReplyClipboard,
} from "./deskReply";
import { getNotifier, type Notifier } from "./notifier";
import { usePermission } from "./permission";
import { focusActive, heldLevels } from "./quiet";
import { useFocusOnActivate, useReplyNotice } from "./replyNotice";
import { useWindowFocused } from "./useAlertToasts";
import styles from "./alerts.module.css";

/*
 * 5.2 RP: the confirm card for a desk reply (mounted once, by the shell). It shows the reply's full text and the
 * session it is for; "Copy and open" re-checks that session in the collector, copies the text and opens the session in
 * the Claude app, where the user pastes it and presses Enter (the real confirm: see deskReply.ts). "Cancel" drops it.
 * 5.2 RW (RP2): one notification with fixed words when the card appears, and "Copy and open" focused when the user
 * brings the window forward (replyNotice.ts). Enter on it is the same tap.
 */

function clipboardNow(): ReplyClipboard | undefined {
  return typeof navigator === "undefined" ? undefined : navigator.clipboard;
}

export interface DeskReplyCardProps {
  /** The clipboard (tests pass a fake). */
  clipboard?: () => ReplyClipboard | undefined;
  /** The OS notifications (tests pass a recorder). */
  notifier?: Notifier;
}

export function DeskReplyCard({ clipboard = clipboardNow, notifier }: DeskReplyCardProps) {
  const source = useSource("agents-attention", { raw: true });
  const attention = source.data;
  const receivedAt = source.receivedAt; // (each answer: a lost view is asked again on the next one)
  const marker = attention?.desk.reply ?? null;
  const markerId = marker?.id ?? null;
  const markerUntil = marker?.until ?? null;
  const handled = useRef(new Set<string>());
  const asking = useRef<string | null>(null);
  const mounted = useRef(true);
  const [reply, setReply] = useState<DeskReply | null>(null);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    const next =
      markerId === null || markerUntil === null
        ? null
        : markerToShow({ id: markerId, until: markerUntil }, handled.current, Date.now());
    if (next === null || asking.current === next.id) return;
    asking.current = next.id;
    void deskReply("view", next.id)
      .then((answer) => {
        handled.current.add(next.id); // a definite answer: never asked again
        if (mounted.current && answer.result === "waiting" && answer.reply !== null) setReply(answer.reply);
      })
      .catch(() => undefined) // (a lost view: asked again on the next poll while the marker is still there)
      .finally(() => {
        if (asking.current === next.id) asking.current = null;
      });
  }, [markerId, markerUntil, receivedAt]);

  if (reply === null) return null;
  return (
    <ReplyCardView
      key={reply.id}
      reply={reply}
      live={markerId === reply.id}
      yourTurn={attention?.your_turn ?? []}
      clipboard={clipboard}
      notifier={notifier ?? getNotifier()}
      hold={attention?.hold ?? null}
      holdAll={attention?.hold_all ?? false}
      onClose={() => {
        setReply(null);
      }}
    />
  );
}

interface ViewProps {
  reply: DeskReply;
  /** The attention answer still carries this reply's marker (false: cancelled, undone or used up elsewhere). */
  live: boolean;
  yourTurn: readonly YourTurnItem[];
  clipboard: () => ReplyClipboard | undefined;
  notifier: Notifier;
  /** 5.2 FO: focus mode and "hold everything" (with both on, "needs you" items are held: no notification). */
  hold: Focus | null;
  holdAll: boolean;
  onClose: () => void;
}

function ReplyCardView({ reply, live, yourTurn, clipboard, notifier, hold, holdAll, onClose }: ViewProps) {
  const client = useQueryClient();
  const now = useNow();
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const expired = note === null && !busy && (!live || Date.parse(reply.until) <= now);
  // 5.2 RW: the notification (once, fixed words) and the focus rule (only on the user's own window activation)
  const focused = useWindowFocused();
  const enabled = useSettings((s) => s.notifications.enabled);
  const privacy = useSettings((s) => s.privacy); // D9 RT way 2: the target as the board names it at this level
  const permission = usePermission((s) => s.state);
  useReplyNotice(
    reply.id,
    {
      live,
      until: reply.until,
      now,
      focused,
      enabled,
      granted: permission === null ? null : permission === "granted",
      held: heldLevels(focusActive(hold, now), holdAll).needs,
    },
    notifier,
  );
  const confirm = useRef<HTMLButtonElement>(null);
  const card = useRef<HTMLElement>(null);
  const refresh = () =>
    client.invalidateQueries({
      predicate: (query) => (AGENTS_KEYS as readonly unknown[]).includes(query.queryKey[0]),
    });

  const tap = async () => {
    setBusy(true);
    setProblem(null);
    try {
      const answer = await deskReply("open", reply.id);
      if (answer.result === "opened" && !sameAsShown(reply, answer.reply)) {
        setNote(CHANGED_TEXT); // (only ever what the card showed, for the session it named)
        void refresh();
        return;
      }
      let copied = false;
      let opened = false;
      let readable = true;
      if (answer.result === "opened" && answer.reply !== null) {
        const text = reply.text;
        const clip = clipboard();
        copied = await copyReply(text, clip);
        readable = copied && (await canReadBack(text, clip));
        if (readable) clearLater(text, clip); // (about a minute on, only if it still holds the reply)
        const runId = reply.run_id;
        const desktopId = yourTurn.find((item) => item.run_id === runId)?.desktop_id ?? null;
        opened = canOpenSession(desktopId) && (await openSession(desktopId)) === "opened";
      }
      const said = afterTap(answer, copied, opened).text;
      setNote(copied && !readable ? `${said} ${CLEAR_YOURSELF}` : said);
      void refresh();
    } catch {
      setProblem(PROBLEM_TEXT);
    } finally {
      setBusy(false);
    }
  };

  const cancel = async () => {
    setBusy(true);
    setProblem(null);
    try {
      await deskReply("cancel", reply.id);
      void refresh();
      onClose();
    } catch {
      setProblem(PROBLEM_TEXT);
      setBusy(false);
    }
  };

  const open = note === null && !expired;
  useFocusOnActivate(confirm, card, open && !busy);
  return (
    <section ref={card} role="dialog" aria-labelledby="desk-reply-title" className={styles["replyCard"]}>
      <h2 id="desk-reply-title" className={styles["replyTitle"]}>
        {CARD_TITLE}
      </h2>
      <p className={styles["replyTarget"]}>
        For: <strong data-reply-target="">{replyTarget(reply, yourTurn, privacy)}</strong>
      </p>
      <blockquote aria-label="The reply" dir="auto" className={styles["replyText"]}>
        {reply.text}
      </blockquote>
      <p className={styles["note"]}>{USE_NOTE}</p>
      <p role="status" className={styles["note"]}>
        {note ?? (expired ? GONE_TEXT : GATE_NOTE)}
      </p>
      {problem !== null && (
        <p role="alert" className={styles["problem"]}>
          {problem}
        </p>
      )}
      <div className={styles["controls"]}>
        {open ? (
          <>
            <Button
              ref={confirm}
              disabled={busy}
              onClick={() => {
                void tap();
              }}
            >
              Copy and open
            </Button>
            <Button
              disabled={busy}
              onClick={() => {
                void cancel();
              }}
            >
              Cancel
            </Button>
            <span className={styles["value"]} aria-label="Time left to confirm">
              {timeLeft(reply.until, now)}
            </span>
          </>
        ) : (
          <Button onClick={onClose}>Close</Button>
        )}
      </div>
    </section>
  );
}
