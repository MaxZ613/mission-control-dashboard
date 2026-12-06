import {
  PROJECT_HASH_RX,
  type DeskReply,
  type DeskReplyMarker,
  type DeskReplyResult,
  type YourTurnItem,
} from "@/api/agents";
import { clockTime } from "@/lib/format";
import type { PrivacyLevel } from "@/widgets/privacy";

/*
 * 5.2 RP: a reply the desk heard, waiting for the user (core/agents/desk_reply.py).
 *
 * Nothing in the app or the collector types into a session. The card shows the full text and its target; "Copy and
 * open" asks the collector to re-check that session (it must still be in "your turn", unchanged since the desk heard
 * the user), puts the text on the clipboard and opens the session in the Claude app. The user pastes it into that
 * session's box and presses Enter: THAT keypress is the confirm.
 *
 * The tap is not a security gate, and is not meant to be one (the user's decision, 2026-12-01): an agent can reach the
 * app's key, but forging the tap only copies text and opens a session, which any agent can already do. What protects
 * the user is that the words sit visible in the Claude app's own box until they press Enter there.
 *
 * Clipboard hygiene: about a minute after the copy, the clipboard is cleared, but only when it still holds this reply
 * (a newer copy of the user's own is never touched). The words never go into a URL, a log or local storage.
 */

/** How long after the copy the clipboard is cleared (only if it still holds the reply). */
export const CLEAR_AFTER_MS = 60_000;

export const CARD_TITLE = "Reply from the desk";
export const GATE_NOTE =
  "Copy and open puts it on the clipboard and opens the session. Nothing is sent until you paste it there and press Enter.";
export const OPENED_DESKTOP = "Copied. Paste it into the session's box (Ctrl+V) and press Enter to send it.";
export const OPENED_NO_DESKTOP =
  "Copied. This session can't be opened from here: paste it into its window yourself (Ctrl+V) and press Enter.";
export const NOT_COPIED = "The clipboard could not be written. Type the reply into the session yourself.";
export const CHANGED_TEXT = "That session changed since the desk heard you, so nothing was copied.";
export const GONE_TEXT = "That reply is no longer waiting.";
export const PROBLEM_TEXT = "That did not work. Try again in a moment.";
/** The card cannot know the words are the user's own: it says so (fix round). */
export const USE_NOTE = "Only use this if you just said it to the desk.";
/** When the app can't read the clipboard back, it can't clear it later either (WebView2 may deny reads). */
export const CLEAR_YOURSELF = "Clear your clipboard yourself if you need to.";

/** No usable target to name (an empty label at privacy off, or no board row for the reply's run at semi and full). */
export const NO_TARGET = "a session";

/**
 * D9 RT way 2 (the user, 2026-12-02): who the reply is for, never by the label at semi or full (the collector's `view`
 * answer can't know the level). At privacy off, the session's label. At semi and full, from the your-turn row of the
 * reply's run: the board's "#" + 6 hex project tag when the row carries the project hash; the collector serves it at
 * privacy off only (core/agents/api.py _names), so at semi and full the row is named by when its turn ended ("the
 * session whose turn ended at 12:54"; the board shows the same row's age, "2m", at every level, so no new fact shows).
 * Two rows that ended in the same minute get the seconds too ("12:54:07"), so the confirm still tells them apart.
 * The reply's words show at every level (only on the user's own screen: the card exists so they are read first).
 */
export function replyTarget(
  reply: Pick<DeskReply, "label" | "run_id">,
  yourTurn: readonly Pick<YourTurnItem, "run_id" | "project_hash" | "ended_at">[],
  privacy: PrivacyLevel,
): string {
  if (privacy === "off") return reply.label === "" ? NO_TARGET : reply.label;
  const row = yourTurn.find((item) => item.run_id === reply.run_id);
  const hash = row?.project_hash ?? null;
  if (hash !== null && PROJECT_HASH_RX.test(hash)) return `#${hash.slice(2, 8)}`;
  const ended = row?.ended_at == null ? Number.NaN : Date.parse(row.ended_at);
  if (Number.isNaN(ended)) return NO_TARGET;
  const minute = clockTime(ended / 1000);
  const twin = yourTurn.some(
    (item) =>
      item.run_id !== reply.run_id &&
      item.ended_at != null &&
      clockTime(Date.parse(item.ended_at) / 1000) === minute,
  );
  const seconds = String(new Date(ended).getSeconds()).padStart(2, "0");
  return `the session whose turn ended at ${twin ? `${minute}:${seconds}` : minute}`;
}

/** The tap copies only what the card showed: the same words for the same session (else the card says it changed). */
export function sameAsShown(shown: DeskReply, handed: DeskReply | null): handed is DeskReply {
  return handed !== null && handed.text === shown.text && handed.run_id === shown.run_id;
}

/** True when the app may read the clipboard back (and so clear it later): it reads back exactly the reply. */
export async function canReadBack(text: string, clipboard: ReplyClipboard | undefined): Promise<boolean> {
  if (clipboard?.readText === undefined) return false;
  try {
    return (await clipboard.readText()) === text;
  } catch {
    return false;
  }
}

/** The marker to fetch now, or null: a marker not handled yet, still in time. */
export function markerToShow(
  marker: DeskReplyMarker | null,
  handled: ReadonlySet<string>,
  now: number,
): DeskReplyMarker | null {
  if (marker === null || handled.has(marker.id)) return null;
  const until = Date.parse(marker.until);
  return Number.isNaN(until) || until <= now ? null : marker;
}

/** "1:45" left, or "0:00". */
export function timeLeft(until: string, now: number): string {
  const ms = Math.max(0, Date.parse(until) - now);
  const s = Number.isNaN(ms) ? 0 : Math.ceil(ms / 1000);
  return `${String(Math.floor(s / 60))}:${String(s % 60).padStart(2, "0")}`;
}

/** The minimal clipboard the card uses (navigator.clipboard; tests pass a fake). */
export interface ReplyClipboard {
  writeText(text: string): Promise<void>;
  readText?: () => Promise<string>;
}

/** Puts the reply on the clipboard (false: it could not be written). */
export async function copyReply(text: string, clipboard: ReplyClipboard | undefined): Promise<boolean> {
  if (clipboard === undefined) return false;
  try {
    await clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

/** After `ms`, clears the clipboard only if it still holds `text` (a read that fails clears nothing: the clipboard may
 * hold something of the user's). Returns a function that cancels the timer. */
export function scheduleClear(
  text: string,
  clipboard: ReplyClipboard | undefined,
  ms: number = CLEAR_AFTER_MS,
): () => void {
  // (the globals themselves, called plainly: a browser refuses setTimeout called as another object's method)
  const id = setTimeout(() => {
    void (async () => {
      if (clipboard?.readText === undefined) return;
      try {
        if ((await clipboard.readText()) === text) await clipboard.writeText("");
      } catch {
        // (no permission to read: leave it as it is)
      }
    })();
  }, ms);
  return () => {
    clearTimeout(id);
  };
}

let pendingClear: (() => void) | null = null;

/** The card's one clipboard timer: a newer copy cancels the older timer. It lives outside the card, so closing the card
 * still clears the clipboard a minute after the copy. */
export function clearLater(
  text: string,
  clipboard: ReplyClipboard | undefined,
  ms: number = CLEAR_AFTER_MS,
): void {
  pendingClear?.();
  pendingClear = scheduleClear(text, clipboard, ms);
}

/** What the card says after the tap, from the collector's answer and what the app could do. */
export function afterTap(
  answer: DeskReplyResult,
  copied: boolean,
  opened: boolean,
): { text: string; done: boolean } {
  if (answer.result === "changed") return { text: CHANGED_TEXT, done: true };
  if (answer.result !== "opened" || answer.reply === null) return { text: GONE_TEXT, done: true };
  if (!copied) return { text: NOT_COPIED, done: true };
  return { text: opened ? OPENED_DESKTOP : OPENED_NO_DESKTOP, done: true };
}

export type { DeskReply };
