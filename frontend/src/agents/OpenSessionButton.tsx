import { useState } from "react";
import { Button, IconButton } from "@/ui";
import { useNow } from "@/widgets/clock";
import { kindName } from "@/widgets/agents-status/common";
import styles from "./agents.module.css";
import {
  canOpenSession,
  isUnsupported,
  openSession,
  sessionName,
  useSessionSupport,
  type NamedSession,
} from "./session";

/** The note beside "Copy session name" (the handler is missing, or its exe moved after an app update). */
export const UNSUPPORTED_NOTE =
  "This Claude app can't be opened from here. Copy the name and find the session in Claude.";
export const COPIED = "Copied";
export const NOT_COPIED = "Couldn't copy";
export const NOT_OPENED = "That session can't be opened.";

function OpenIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      aria-hidden="true"
    >
      <path d="M14 4h6v6" strokeLinecap="round" strokeLinejoin="round" />
      <path d="M20 4l-9 9" strokeLinecap="round" />
      <path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5" strokeLinecap="round" />
    </svg>
  );
}

function CopyIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      aria-hidden="true"
    >
      <rect x="8" y="8" width="12" height="12" rx="2" />
      <path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3" strokeLinecap="round" />
    </svg>
  );
}

export interface OpenSessionButtonProps {
  /** The row's desktop id (null for CLI sessions, and at privacy full): no button then, never a guessed link. */
  desktopId: string | null;
  session: NamedSession;
  /** An icon button for a board row; the detail panel shows the labelled button and the note. */
  compact?: boolean;
  /** Called once the session was opened (the opener answered "opened"); never after a failure or a copy. B4 defaults:
   * a "your turn" row marks itself seen with it. */
  onOpened?: (() => void) | undefined;
}

/**
 * B5: "Open in Claude" for a desktop session. A click hands the id to the Rust command; when the app's handler is
 * missing ("unsupported") every such button becomes "Copy session name" for a while, with a short note.
 */
export function OpenSessionButton({ desktopId, session, compact = false, onOpened }: OpenSessionButtonProps) {
  const now = useNow();
  const unsupportedAt = useSessionSupport((s) => s.unsupportedAt);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  if (!canOpenSession(desktopId)) return null;
  const copyMode = isUnsupported(unsupportedAt, now);
  const name = sessionName(session, kindName(session.kind));

  const open = async () => {
    setBusy(true);
    setNote(null);
    let opened = false;
    try {
      const result = await openSession(desktopId);
      opened = result === "opened";
      if (result === "invalid") setNote(NOT_OPENED);
      // (review R4) the icon only changes its label: the hidden status says why, for a screen reader
      else if (result === "unsupported" && compact) setNote(UNSUPPORTED_NOTE);
    } catch {
      // b9b F8: openSession maps every opener failure to a result, so this is only a bug's throw: say it was not
      // opened rather than leave an unhandled rejection behind a click (the error itself is never shown)
      setNote(NOT_OPENED);
    } finally {
      setBusy(false);
    }
    if (opened) onOpened?.(); // last: it may remove this row (and this button) at once
  };
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(name);
      setNote(COPIED);
    } catch {
      setNote(NOT_COPIED);
    }
  };

  const label = copyMode ? "Copy session name" : "Open in Claude";
  const onClick = () => void (copyMode ? copy() : open());
  const status = (
    <span role="status" className={compact ? styles["srOnly"] : styles["note"]}>
      {note ?? (copyMode && !compact ? UNSUPPORTED_NOTE : "")}
    </span>
  );
  if (compact)
    return (
      <span className={styles["openCell"]}>
        <IconButton
          aria-label={label}
          title={copyMode ? `${label}: ${UNSUPPORTED_NOTE}` : label}
          className={styles["openIcon"] ?? ""}
          disabled={busy}
          data-open-session={copyMode ? "copy" : "open"}
          onClick={onClick}
        >
          {copyMode ? <CopyIcon /> : <OpenIcon />}
        </IconButton>
        {status}
      </span>
    );
  return (
    <div className={styles["openBlock"]}>
      <Button disabled={busy} data-open-session={copyMode ? "copy" : "open"} onClick={onClick}>
        {copyMode ? <CopyIcon /> : <OpenIcon />}
        {label}
      </Button>
      {status}
    </div>
  );
}
