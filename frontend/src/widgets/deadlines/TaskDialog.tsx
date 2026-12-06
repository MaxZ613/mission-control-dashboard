import * as Dialog from "@radix-ui/react-dialog";
import { useId, useState, type ReactNode, type SyntheticEvent } from "react";
import { ApiError } from "@/api/client";
import type { TaskFields } from "@/api/deadlineActions";
import { Button } from "@/ui";
import type { PrivacyLevel } from "../privacy";
import styles from "../settings/settings.module.css";
import { ALIAS_MAX, NAME_MAX, normalized, sameFields, validate, type TaskField } from "./form";

/** The sentence for a failed save or remove: the backend's own words (they never hold a value), or why it failed. */
export function changeErrorText(error: unknown, verb: "save" | "remove"): string {
  const what = `Couldn't ${verb} the deadline`;
  if (!(error instanceof ApiError)) return `${what}.`;
  if (error.status === 0) return `${what}: ${error.message}`;
  // The task's line is not UTF-8 (a hand edit in another encoding): the backend refuses to rewrite it.
  if (error.status === 409 && error.error === "encoding")
    return "This task can't be edited here; edit it in deadlines.txt.";
  if (error.status === 422)
    return `The deadline was refused${error.error === null ? "" : ` (${error.error})`}.`;
  return `${what}: ${error.message}${error.error === null ? "" : ` (${error.error})`}.`;
}

interface FieldProps {
  label: string;
  type: "text" | "datetime-local";
  value: string;
  error: string | undefined;
  showError: boolean;
  disabled: boolean;
  hint?: string;
  placeholder?: string;
  maxLength?: number;
  onChange: (value: string) => void;
  onBlur: () => void;
}

/** One labelled box, with its error (when shown) linked by `aria-describedby` and flagged by `aria-invalid`. */
function Field({
  label,
  type,
  value,
  error,
  showError,
  disabled,
  hint,
  placeholder,
  maxLength,
  onChange,
  onBlur,
}: FieldProps) {
  const id = useId();
  const visibleError = showError ? error : undefined;
  const described = [
    hint === undefined ? null : `${id}-hint`,
    visibleError === undefined ? null : `${id}-error`,
  ]
    .filter((part) => part !== null)
    .join(" ");
  return (
    <div className={styles["field"]}>
      <label htmlFor={id} className={styles["legend"]}>
        {label}
      </label>
      {hint !== undefined && (
        <p id={`${id}-hint`} className={styles["hint"]}>
          {hint}
        </p>
      )}
      <input
        id={id}
        className={`${styles["input"] ?? ""}${type === "text" ? "" : " mono"}`}
        type={type}
        value={value}
        disabled={disabled}
        aria-invalid={visibleError === undefined ? undefined : true}
        {...(described === "" ? {} : { "aria-describedby": described })}
        {...(placeholder === undefined ? {} : { placeholder })}
        {...(maxLength === undefined ? {} : { maxLength })}
        onChange={(event) => {
          onChange(event.target.value);
        }}
        onBlur={onBlur}
      />
      {visibleError !== undefined && (
        <p id={`${id}-error`} className={`${styles["hint"] ?? ""} ${styles["error"] ?? ""}`}>
          {visibleError}
        </p>
      )}
    </div>
  );
}

const NO_FLAGS: Record<TaskField, boolean> = { name: false, alias: false, start: false, deadline: false };

interface FormProps {
  mode: "add" | "edit";
  initial: TaskFields;
  privacy: PrivacyLevel;
  now: number;
  pending: boolean;
  error: string | null;
  onSave: (fields: TaskFields) => void;
  onCancel: () => void;
}

/**
 * The add / edit form. Save is disabled while a field breaks the backend's rules or nothing changed. In an edit at
 * privacy `semi` and `full`, the current name and short name are hidden until "Show values" (the widget settings
 * rule); what the user types is their own input and is shown.
 */
function TaskForm({ mode, initial, privacy, now, pending, error, onSave, onCancel }: FormProps) {
  const [draft, setDraft] = useState<TaskFields>(initial);
  const [edited, setEdited] = useState(NO_FLAGS);
  const [blurred, setBlurred] = useState(NO_FLAGS);
  const [revealed, setRevealed] = useState(false);
  const needsMask = mode === "edit" && privacy !== "off";
  const masked = needsMask && !revealed;
  const errors = validate(draft, now);
  const valid = Object.keys(errors).length === 0;
  const changed = mode === "add" || !sameFields(draft, initial);

  const submit = (event: SyntheticEvent): void => {
    event.preventDefault();
    if (valid && changed && !pending) onSave(normalized(draft));
  };
  const field = (key: TaskField) => ({
    error: errors[key],
    showError: edited[key] || blurred[key],
    disabled: pending,
    onChange: (value: string) => {
      setDraft((previous) => ({ ...previous, [key]: value }));
      setEdited((previous) => ({ ...previous, [key]: true }));
    },
    onBlur: () => {
      setBlurred((previous) => ({ ...previous, [key]: true }));
    },
  });
  /** A current name the user has not retyped is hidden while masked: the box is empty and says so. */
  const hidden = (key: "name" | "alias") => masked && !edited[key];

  return (
    <form onSubmit={submit} className={styles["form"]} noValidate>
      {needsMask && (
        <div className={styles["reveal"]}>
          <span className={styles["revealText"]}>
            {masked ? "Current names are hidden." : "Current names are showing."}
          </span>
          <Button
            onClick={() => {
              setRevealed(!revealed);
            }}
          >
            {masked ? "Show values" : "Hide values"}
          </Button>
        </div>
      )}
      <Field
        label="Name"
        type="text"
        value={hidden("name") ? "" : draft.name}
        maxLength={NAME_MAX + 50}
        {...(hidden("name") ? { placeholder: "Hidden (type to replace it)" } : {})}
        {...field("name")}
      />
      <Field
        label="Short name"
        type="text"
        hint="Shown instead of the name when privacy is on. Optional."
        value={hidden("alias") ? "" : draft.alias}
        maxLength={ALIAS_MAX + 20}
        {...(hidden("alias") ? { placeholder: "Hidden (type to replace it)" } : {})}
        {...field("alias")}
      />
      <Field label="Start" type="datetime-local" value={draft.start} {...field("start")} />
      <Field label="Deadline" type="datetime-local" value={draft.deadline} {...field("deadline")} />
      {error !== null && (
        <p role="alert" className={styles["saveError"]}>
          {error}
        </p>
      )}
      <div className={styles["buttons"]}>
        <Button disabled={pending} onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" variant="primary" disabled={!valid || !changed || pending}>
          {pending ? "Saving…" : "Save"}
        </Button>
      </div>
    </form>
  );
}

export interface TaskDialogProps {
  mode: "add" | "edit";
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The fields the form starts from (read when the dialog opens; each opening starts fresh). */
  initial: TaskFields;
  privacy: PrivacyLevel;
  now: number;
  /** Sends the change; resolves when it is saved (the dialog then closes), rejects with the reason (shown inline). */
  onSave: (fields: TaskFields) => Promise<void>;
  /** The Add button, wrapped as the dialog's trigger (focus returns to it); none for an edit opened from a menu. */
  trigger?: ReactNode;
  onCloseAutoFocus?: (event: Event) => void;
}

/**
 * "Add deadline" / "Edit deadline": a Radix Dialog following `WidgetSettingsDialog`'s rules. Focus is trapped and
 * returns to the trigger, Esc and Cancel discard the draft, and nothing closes it while a save is in flight.
 */
export function TaskDialog({
  mode,
  open,
  onOpenChange,
  initial,
  privacy,
  now,
  onSave,
  trigger,
  onCloseAutoFocus,
}: TaskDialogProps) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const close = (): void => {
    setError(null);
    onOpenChange(false);
  };
  const save = async (fields: TaskFields): Promise<void> => {
    setPending(true);
    setError(null);
    try {
      await onSave(fields);
    } catch (failure: unknown) {
      setError(changeErrorText(failure, "save"));
      setPending(false);
      return;
    }
    setPending(false);
    close();
  };
  const title = mode === "add" ? "Add deadline" : "Edit deadline";
  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => {
        if (next) onOpenChange(true);
        else if (!pending) close();
      }}
    >
      {trigger !== undefined && <Dialog.Trigger asChild>{trigger}</Dialog.Trigger>}
      <Dialog.Portal>
        <Dialog.Overlay className={styles["overlay"]} />
        <Dialog.Content
          className={styles["content"]}
          {...(onCloseAutoFocus === undefined ? {} : { onCloseAutoFocus })}
        >
          <Dialog.Title className={styles["title"]}>{title}</Dialog.Title>
          <Dialog.Description className={styles["description"]}>
            Saved to deadlines.txt on this computer, which the old dashboard reads too.
          </Dialog.Description>
          <TaskForm
            mode={mode}
            initial={initial}
            privacy={privacy}
            now={now}
            pending={pending}
            error={error}
            onSave={(fields) => {
              void save(fields);
            }}
            onCancel={close}
          />
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export interface RemoveDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The task as the row shows it at this privacy level (a masked name stays masked). */
  label: ReactNode;
  onRemove: () => Promise<void>;
  onCloseAutoFocus: (event: Event) => void;
}

/** "Remove this deadline?": asks first, since a removed line is not archived (the backend keeps a backup file). */
export function RemoveDialog({ open, onOpenChange, label, onRemove, onCloseAutoFocus }: RemoveDialogProps) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const close = (): void => {
    setError(null);
    onOpenChange(false);
  };
  const remove = async (): Promise<void> => {
    setPending(true);
    setError(null);
    try {
      await onRemove();
    } catch (failure: unknown) {
      setError(changeErrorText(failure, "remove"));
      setPending(false);
      return;
    }
    setPending(false);
    close();
  };
  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => {
        if (!next && !pending) close();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className={styles["overlay"]} />
        <Dialog.Content className={styles["content"]} onCloseAutoFocus={onCloseAutoFocus}>
          <Dialog.Title className={styles["title"]}>Remove this deadline?</Dialog.Title>
          <Dialog.Description className={styles["description"]}>
            It isn&apos;t archived; a backup of the file is kept.
          </Dialog.Description>
          <p className={styles["current"]}>{label}</p>
          {error !== null && (
            <p role="alert" className={styles["saveError"]}>
              {error}
            </p>
          )}
          <div className={styles["buttons"]}>
            <Button disabled={pending} onClick={close}>
              Cancel
            </Button>
            <Button
              variant="primary"
              disabled={pending}
              onClick={() => {
                void remove();
              }}
            >
              {pending ? "Removing…" : "Remove"}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
