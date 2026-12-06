import { createContext, useContext, type FocusEvent, type KeyboardEvent, type ReactNode } from "react";
import styles from "./edit.module.css";

/** What a card needs while its layout is being edited: the handle's keyboard behaviour and the remove button. */
export interface EditChrome {
  itemId: string;
  title: string;
  /** Picked up with the keyboard. */
  picked: boolean;
  onHandleKeyDown: (event: KeyboardEvent<HTMLButtonElement>) => void;
  onHandleBlur: (event: FocusEvent<HTMLButtonElement>) => void;
  onRemove: () => void;
}

/** Set around a card by the grid while editing; absent (null) the rest of the time, so no card shows any chrome. */
export const EditChromeContext = createContext<EditChrome | null>(null);

export const useEditChrome = (): EditChrome | null => useContext(EditChromeContext);

/** The class `react-grid-layout` is told to start a drag from. */
export const DRAG_HANDLE_CLASS = "mc-drag-handle";

function GripIcon() {
  return (
    <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" aria-hidden="true">
      <circle cx="9" cy="6" r="1.7" />
      <circle cx="15" cy="6" r="1.7" />
      <circle cx="9" cy="12" r="1.7" />
      <circle cx="15" cy="12" r="1.7" />
      <circle cx="9" cy="18" r="1.7" />
      <circle cx="15" cy="18" r="1.7" />
    </svg>
  );
}

function CrossIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="2.2"
      strokeLinecap="round"
      aria-hidden="true"
    >
      <path d="M6 6l12 12M18 6L6 18" />
    </svg>
  );
}

/** The grip (drag it with the mouse, or press Enter or Space on it to pick the card up) and the remove button. */
export function EditHandles({ chrome, children }: { chrome: EditChrome; children?: ReactNode }) {
  return (
    <span className={styles["handles"]}>
      {children}
      <button
        type="button"
        className={`${DRAG_HANDLE_CLASS} ${styles["grip"] ?? ""}`}
        aria-label={`Move ${chrome.title}`}
        aria-pressed={chrome.picked}
        aria-keyshortcuts="Enter Space Delete"
        data-handle-for={chrome.itemId}
        onKeyDown={chrome.onHandleKeyDown}
        onBlur={chrome.onHandleBlur}
      >
        <GripIcon />
      </button>
      <button
        type="button"
        className={styles["remove"]}
        aria-label={`Remove ${chrome.title}`}
        onClick={chrome.onRemove}
      >
        <CrossIcon />
      </button>
    </span>
  );
}
