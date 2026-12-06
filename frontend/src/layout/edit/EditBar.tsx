import * as Dialog from "@radix-ui/react-dialog";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Button, Tooltip } from "@/ui";
import { fetchLayoutsDocument, LAYOUTS_KEY } from "../api";
import { AddWidget } from "../picker/AddWidget";
import { layoutActionsFor, useLayoutNotice } from "../actions";
import { selectActiveLayout, useLayoutStore } from "../store";
import { useColumnMode } from "../LayoutGrid";
import { COLUMNS, layoutV2Schema } from "../schema";
import { validateLayout } from "../geometry";
import styles from "./edit.module.css";
import { cachedDocument, presetItems, unreadableSavedCount } from "./save";
import { sameItems } from "./moves";
import { selectDirty, useEditStore } from "./store";

/** How long the "removed · Undo" notice stays. */
export const REMOVED_TOAST_MS = 6000;

/** Whether keystrokes belong to the focused element (typing in a field must not trigger a shortcut). */
export function isEditable(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return (
    target.isContentEditable ||
    target.tagName === "INPUT" ||
    target.tagName === "TEXTAREA" ||
    target.tagName === "SELECT"
  );
}

/** A dialog (settings, the confirmation) is open somewhere in the page. */
export const dialogOpen = (): boolean =>
  document.querySelector('[role="dialog"], [role="alertdialog"]') !== null;

/**
 * What Escape does in edit mode, most specific first: a picked-up card goes back; a dialog or a pressed-in tooltip
 * keeps the key for itself; otherwise it asks to leave edit mode (which confirms when there are changes).
 */
export function escapeAction(state: {
  carrying: boolean;
  dialogOpen: boolean;
  handled: boolean;
}): "put-back" | "none" | "cancel" {
  if (state.carrying) return "put-back";
  if (state.dialogOpen || state.handled) return "none";
  return "cancel";
}

const shortcutLabel = (name: string, keys: string) => `${name} (${keys})`;

/** A yes/no question over the page (Radix Dialog: focus is trapped, Escape means no). */
export function ConfirmDialog({
  title,
  text,
  confirmLabel,
  cancelLabel,
  onConfirm,
  onCancel,
}: {
  title: string;
  text: string;
  confirmLabel: string;
  cancelLabel: string;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Dialog.Root
      open
      onOpenChange={(open) => {
        if (!open) onCancel();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={styles["overlay"]} />
        <Dialog.Content className={styles["dialog"]}>
          <Dialog.Title className={styles["dialogTitle"]}>{title}</Dialog.Title>
          <Dialog.Description className={styles["dialogText"]}>{text}</Dialog.Description>
          <div className={styles["dialogButtons"]}>
            <Button onClick={onCancel}>{cancelLabel}</Button>
            <Button variant="primary" onClick={onConfirm}>
              {confirmLabel}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function PencilIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M12 20h9" />
      <path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z" />
    </svg>
  );
}

/** Starts editing the active layout. */
function beginEditing(): void {
  const layout = selectActiveLayout(useLayoutStore.getState());
  useEditStore.getState().begin(layout.id, layout.items);
}

/**
 * The header's "Edit layout" button (and the E key). Editing needs the layout's own 12 columns, so below that width
 * the button is unavailable (`aria-disabled`, so the tooltip that says why can still be reached with the keyboard).
 */
export function EditButton() {
  const wide = useColumnMode() === COLUMNS;
  const ref = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (useEditStore.getState().takeReturnFocus()) ref.current?.focus();
  }, []);

  useEffect(() => {
    if (!wide) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() !== "e" || event.repeat || event.defaultPrevented) return;
      if (event.ctrlKey || event.altKey || event.metaKey || isEditable(event.target) || dialogOpen()) return;
      event.preventDefault();
      beginEditing();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [wide]);

  const button = (
    <Button
      ref={ref}
      aria-disabled={wide ? undefined : true}
      aria-keyshortcuts="E"
      onClick={() => {
        if (wide) beginEditing();
      }}
    >
      <PencilIcon />
      <span>Edit layout</span>
    </Button>
  );
  return wide ? button : <Tooltip content="Widen the window to edit the layout">{button}</Tooltip>;
}

/** The "removed · Undo" notice. It goes by itself after six seconds. */
function RemovedToast() {
  const removed = useEditStore((s) => s.removed);
  const undo = useEditStore((s) => s.undo);
  const clear = useEditStore((s) => s.clearRemoved);
  useEffect(() => {
    if (removed === null) return;
    const timer = window.setTimeout(clear, REMOVED_TOAST_MS);
    return () => {
      window.clearTimeout(timer);
    };
  }, [removed, clear]);
  if (removed === null) return null;
  return (
    <span className={styles["toast"]}>
      <span>{removed.title} removed</span>
      <Button aria-label={`Undo removing ${removed.title}`} onClick={undo}>
        Undo
      </Button>
    </span>
  );
}

type Confirming = "discard" | "overwrite" | null;

/**
 * The edit bar (it replaces the header's controls while a layout is edited): Add widget (the picker), Reset to
 * default for a preset, Undo and Redo, Cancel and Done. Done saves through `PUT /api/layouts` and stays in edit mode,
 * with the error, when that fails; Cancel asks before throwing changes away.
 */
export function EditBar() {
  const client = useQueryClient();
  const layout = useLayoutStore(selectActiveLayout);
  const wide = useColumnMode() === COLUMNS;
  const draft = useEditStore((s) => s.draft);
  const layoutId = useEditStore((s) => s.layoutId);
  const canUndo = useEditStore((s) => s.past.length > 0);
  const canRedo = useEditStore((s) => s.future.length > 0);
  const carrying = useEditStore((s) => s.carry !== null);
  const saving = useEditStore((s) => s.saving);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<Confirming>(null);

  // Another layout became the active one (the sidebar): the edit session belonged to the old one, so it ends.
  useEffect(() => {
    if (layoutId !== null && layout.id !== layoutId) useEditStore.getState().end();
  }, [layout.id, layoutId]);

  const shipped = layout.builtin === undefined ? null : presetItems(layout);
  const atShipped = shipped !== null && sameItems(draft, shipped);
  const busy = saving || carrying;

  const leave = () => {
    useEditStore.getState().end();
    setConfirming(null);
  };
  const requestCancel = () => {
    if (useEditStore.getState().saving) return;
    if (selectDirty(useEditStore.getState())) setConfirming("discard");
    else leave();
  };

  const save = async (confirmedOverwrite: boolean) => {
    const edit = useEditStore.getState();
    const id = edit.layoutId;
    if (id === null || edit.saving) return;
    if (!selectDirty(edit)) {
      leave();
      return;
    }
    const candidate = { ...layout, items: [...edit.draft] };
    if (!layoutV2Schema.safeParse(candidate).success || validateLayout(candidate).length > 0) {
      setError("This layout can't be saved: a card is outside the grid or overlaps another.");
      return;
    }
    // Never save over a document that was not read: without it a failed load would wipe the saved layouts.
    let known = cachedDocument(client);
    if (known === undefined) {
      try {
        known = await fetchLayoutsDocument();
        client.setQueryData(LAYOUTS_KEY, known);
        useLayoutStore.getState().applyDocument(known);
      } catch {
        setError("Couldn't check the saved layouts first, so nothing was saved. Try again in a moment.");
        return;
      }
    }
    if (!confirmedOverwrite && unreadableSavedCount(known, id) > 0) {
      setConfirming("overwrite");
      return;
    }
    setError(null);
    setConfirming(null);
    edit.setSaving(true);
    // Through the layout queue (G4), so a later failed layout operation cannot roll back past this edit.
    const result = await layoutActionsFor(client).commit(candidate);
    if (result.ok) {
      useEditStore.getState().end();
      useEditStore.getState().announce("Layout saved");
    } else {
      useEditStore.getState().setSaving(false);
      useLayoutNotice.getState().setError(null); // the bar shows it; the sidebar need not repeat it
      setError(result.error);
    }
  };

  // Closing or reloading the page with unsaved changes asks first.
  const changed = useEditStore(selectDirty);
  useEffect(() => {
    if (!changed) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
    };
    window.addEventListener("beforeunload", warn);
    return () => {
      window.removeEventListener("beforeunload", warn);
    };
  }, [changed]);

  // Keys that belong to edit mode as a whole.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        const state = useEditStore.getState();
        const action = escapeAction({
          carrying: state.carry !== null,
          dialogOpen: dialogOpen(),
          handled: event.defaultPrevented,
        });
        if (action === "put-back") state.cancelCarry();
        else if (action === "cancel") requestCancel();
        return;
      }
      if (event.defaultPrevented || isEditable(event.target) || dialogOpen()) return;
      const key = event.key.toLowerCase();
      if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
      if (key === "z" && !event.shiftKey) useEditStore.getState().undo();
      else if ((key === "z" && event.shiftKey) || key === "y") useEditStore.getState().redo();
      else return;
      event.preventDefault();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
    };
  });

  return (
    <div className={styles["bar"]} role="group" aria-label="Edit layout">
      <AddWidget disabled={busy} />
      {layout.builtin !== undefined && (
        <Button
          disabled={busy || atShipped || layoutId === null}
          onClick={() => {
            if (shipped !== null) useEditStore.getState().replace(shipped);
            useEditStore.getState().announce("Reset to the default layout. Undo brings your layout back.");
          }}
        >
          Reset to default
        </Button>
      )}
      <span className={styles["sep"]} aria-hidden="true" />
      <RemovedToast />
      <Button
        disabled={busy || !canUndo}
        data-edit-undo=""
        aria-keyshortcuts="Control+Z"
        title={shortcutLabel("Undo", "Ctrl+Z")}
        onClick={() => {
          useEditStore.getState().undo();
        }}
      >
        Undo
      </Button>
      <Button
        disabled={busy || !canRedo}
        aria-keyshortcuts="Control+Shift+Z Control+Y"
        title={shortcutLabel("Redo", "Ctrl+Shift+Z")}
        onClick={() => {
          useEditStore.getState().redo();
        }}
      >
        Redo
      </Button>
      <span className={styles["sep"]} aria-hidden="true" />
      <Button disabled={saving} onClick={requestCancel}>
        Cancel
      </Button>
      <Button
        variant="primary"
        disabled={saving || carrying}
        onClick={() => {
          void save(false);
        }}
      >
        {saving ? "Saving…" : "Done"}
      </Button>
      {!wide && (
        <p role="status" className={styles["notice"]}>
          Widen the window to keep editing. Your changes are kept until then.
        </p>
      )}
      {error !== null && (
        <p role="alert" className={styles["error"]}>
          {error}
        </p>
      )}
      {confirming === "discard" && (
        <ConfirmDialog
          title="Discard your changes?"
          text="The layout goes back to how it was before you started editing."
          confirmLabel="Discard changes"
          cancelLabel="Keep editing"
          onConfirm={() => {
            leave();
            useEditStore.getState().announce("Changes discarded");
          }}
          onCancel={() => {
            setConfirming(null);
          }}
        />
      )}
      {confirming === "overwrite" && (
        <ConfirmDialog
          title="Replace the saved copy that can't be read?"
          text="A saved copy of this layout couldn't be read, so it isn't shown. Saving replaces it with what you see now."
          confirmLabel="Save anyway"
          cancelLabel="Keep editing"
          onConfirm={() => {
            void save(true);
          }}
          onCancel={() => {
            setConfirming(null);
          }}
        />
      )}
    </div>
  );
}
