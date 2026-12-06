import { useEffect, type RefObject } from "react";
import type { Notifier } from "./notifier";
import { TOAST_IDS } from "./toastIds";

/*
 * 5.2 RW (RP2): a quicker confirm for a desk reply, without moving the trust line (deskReply.ts).
 *
 * - The notification: when the card appears (a reply is waiting), one OS notification with fixed words only. Never the
 *   reply's text, never the session's name: a notification can be read on the lock screen and stays in the action
 *   centre. One per reply; none for a reply that lapsed or was cancelled before the card showed, none while the window
 *   is already in front (the card is on screen), none with notifications off, the permission refused, or focus mode's
 *   "hold everything" on (a reply is a "needs you" item: plain focus mode holds only "your turn").
 * - A click on it: the Rust side (src-tauri/src/lib.rs, the plugin's `tap`) shows, unminimizes and focuses the window,
 *   as for every toast; the webview's toast listener leaves this id alone (no page change: the card is the shell's).
 * - The focus rule: "Copy and open" becomes the focused element only when the window GAINS focus (the window's own
 *   `focus` event: the user's Alt-Tab, a click on the window or on the notification) while the card waits, and only
 *   when nothing else in the page holds the focus then (`mayTakeFocus`). Never when
 *   the reply arrives, never while another window has focus, and the app never raises its own window. Enter on the
 *   focused button is the ordinary click: the same tap, with the same re-check of the reply in the collector.
 */

/** The reply notification's fixed id (every fixed id is in toastIds.ts). */
export const REPLY_TOAST_ID = TOAST_IDS.reply;
/** The only words the reply notification carries. */
export const REPLY_TOAST_TITLE = "A reply is waiting: open Mission Control";
export const REPLY_TOAST_BODY = "Mission Control · Desk";

export type ReplyNoticeStep = "show" | "skip" | "wait";

export interface ReplyNoticeFacts {
  /** The attention answer still carries this reply's marker. */
  live: boolean;
  /** The reply's deadline (ISO) and the clock now (ms). */
  until: string;
  now: number;
  /** The window is in front (visible and focused). */
  focused: boolean;
  /** Settings → Notifications is on. */
  enabled: boolean;
  /** The OS permission: null while it is not known yet. */
  granted: boolean | null;
  /** Focus mode holds "needs you" items ("hold everything"). */
  held: boolean;
}

/** What to do, once, for a reply the card just showed: show the notification, skip it for good, or wait (only for the
 * permission to be known). */
export function planReplyNotice(facts: ReplyNoticeFacts): ReplyNoticeStep {
  const until = Date.parse(facts.until);
  if (!facts.live || Number.isNaN(until) || until <= facts.now) return "skip"; // lapsed or cancelled first
  if (facts.focused) return "skip"; // the card is in front of the user already
  if (!facts.enabled || facts.held) return "skip";
  if (facts.granted === null) return "wait";
  return facts.granted ? "show" : "skip";
}

const MAX_DECIDED = 50;
/** The reply ids already decided (shown or skipped): one notification per reply, even if the card is mounted again. */
const decided = new Set<string>();

/** Tests: forget the decided replies. */
export function resetReplyNotices(): void {
  decided.clear();
}

/** Sends the reply notification once for `id`, when `planReplyNotice` says so. */
export function useReplyNotice(id: string, facts: ReplyNoticeFacts, notifier: Notifier): void {
  const { live, until, now, focused, enabled, granted, held } = facts;
  useEffect(() => {
    if (decided.has(id)) return;
    const step = planReplyNotice({ live, until, now, focused, enabled, granted, held });
    if (step === "wait") return;
    decided.add(id);
    if (decided.size > MAX_DECIDED) {
      const oldest = decided.values().next().value;
      if (oldest !== undefined) decided.delete(oldest);
    }
    if (step === "show")
      notifier.show({ id: REPLY_TOAST_ID, title: REPLY_TOAST_TITLE, body: REPLY_TOAST_BODY });
    // (`now` is read, not watched: a reply is decided when the card shows or when the permission becomes known)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, live, until, focused, enabled, granted, held, notifier]);
}

/** A field the user types into: the focus rule never takes the focus from one. */
/**
 * Whether the focus rule may move the focus away from `element` (what holds it once the window is back): only from
 * nothing (the page itself) or from somewhere inside the card. Never from another control or field: the user was there
 * (a dialog's button, a Snooze choice, a field they type into), and Enter or Space there must stay theirs (fix round:
 * the window also comes back after other toasts' clicks or a Windows Hello prompt, which are not about the reply).
 */
export function mayTakeFocus(element: Element | null, card: HTMLElement | null): boolean {
  if (element === null || element === document.body || element === document.documentElement) return true;
  return card !== null && card.contains(element);
}

/**
 * Focuses `target` each time the window gains focus while `active`. Only the window's own `focus` event counts (a
 * control inside the page getting focus is not the window gaining it). It runs just after the event, once the browser
 * has given the focus back to whatever had it, and leaves it there unless `mayTakeFocus` says otherwise, or when the
 * window has lost the focus again meanwhile.
 */
export function useFocusOnActivate(
  target: RefObject<HTMLElement | null>,
  card: RefObject<HTMLElement | null>,
  active: boolean,
): void {
  useEffect(() => {
    if (!active) return undefined;
    const timers = new Set<ReturnType<typeof setTimeout>>();
    const onFocus = (event: FocusEvent) => {
      // (the window's own event: its target is the window, never a node in the page; compared by kind, as a test DOM
      // may hand the listener another wrapper of the same window)
      if (event.target instanceof Node) return;
      const timer = setTimeout(() => {
        timers.delete(timer);
        if (!document.hasFocus() || !mayTakeFocus(document.activeElement, card.current)) return;
        target.current?.focus();
      }, 0);
      timers.add(timer);
    };
    window.addEventListener("focus", onFocus);
    return () => {
      window.removeEventListener("focus", onFocus);
      for (const timer of timers) clearTimeout(timer);
    };
  }, [target, card, active]);
}
