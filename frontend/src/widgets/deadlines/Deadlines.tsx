import * as DropdownMenu from "@radix-ui/react-dropdown-menu";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { addTask, editTask, markTask, removeTask, type TaskFields } from "@/api/deadlineActions";
import { deadlineRemaining, graceRemaining } from "@/api/deadlines";
import type { DeadlineTask } from "@/api/schemas";
import { ProgressBar } from "@/charts";
import { countdown, DASH } from "@/lib/format";
import type { Tone } from "@/lib/tone";
import { useSettings } from "@/settings";
import { Button } from "@/ui";
import { useNow } from "../clock";
import { Private, type PrivacyLevel } from "../privacy";
import type { WidgetProps } from "../types";
import styles from "./Deadlines.module.css";
import { addDefaults, fieldsOf } from "./form";
import { RemoveDialog, TaskDialog } from "./TaskDialog";
import { startsIn, whenLabel } from "./when";

type DotTone = "accent" | "amber" | "red" | "muted";

const STATUS: Record<DeadlineTask["status"], { dot: DotTone; bar: Tone; label: string }> = {
  green: { dot: "accent", bar: "accent", label: "On track" },
  yellow: { dot: "amber", bar: "amber", label: "Getting close" },
  red: { dot: "red", bar: "red", label: "Urgent" },
  completed: { dot: "muted", bar: "accent", label: "Done" },
};

/** The status-dot and bar tones of a task's `status` (exported for the tests). */
export const statusTones = (status: DeadlineTask["status"]) => STATUS[status];

export interface LeftText {
  text: string;
  tone: "normal" | "red" | "muted-red";
}

/** The right-hand text of a row and its tone, by state (V1's five display states). */
export function leftText(task: DeadlineTask, receivedAt: number, now: number): LeftText {
  switch (task.state) {
    case "completed":
      return { text: "done", tone: "normal" };
    case "invalid_range":
      return { text: "check dates", tone: "muted-red" };
    case "pending": {
      const seconds = startsIn(task, deadlineRemaining(task, receivedAt, now));
      return { text: `starts in ${Number.isNaN(seconds) ? DASH : countdown(seconds)}`, tone: "normal" };
    }
    case "grace":
      return { text: `overdue · ${countdown(graceRemaining(task, receivedAt, now))} grace`, tone: "red" };
    case "active":
      return { text: countdown(deadlineRemaining(task, receivedAt, now)), tone: "normal" };
  }
}

/**
 * The name column. Off: the name, with the alias muted beside it. Semi: the alias (V1), or, when there is none, the name
 * masked (V1 showed the real name there, which leaked it). Full: the alias and the name masked.
 */
function TaskName({ task, privacy }: { task: DeadlineTask; privacy: PrivacyLevel }) {
  if (privacy === "off")
    return (
      <span className={styles["name"]}>
        {task.name}
        {task.alias !== "" && (
          <>
            {" "}
            <span className={styles["alias"]}>{task.alias}</span>
          </>
        )}
      </span>
    );
  return (
    <span className={styles["name"]}>
      {task.alias === "" ? (
        <Private level="names">{task.name}</Private>
      ) : (
        <Private level="alias">{task.alias}</Private>
      )}
    </span>
  );
}

/** How long the "Task completed · Undo" bar, or an error note, stays. */
export const NOTICE_MS = 6000;

/** The states a task can still be marked complete from (not done, not a broken date range). */
const markable = (task: DeadlineTask): boolean =>
  task.state === "pending" || task.state === "active" || task.state === "grace";

/**
 * What a button says about a task, at the privacy level the row title follows: the name at off, the alias at semi (V1),
 * and a plain "task N" when the title is masked (a screen reader should not read blocks). `position` is 1-based.
 */
export function taskLabel(task: DeadlineTask, privacy: PrivacyLevel, position: number): string {
  if (privacy === "off") return task.name;
  if (privacy === "semi" && task.alias !== "") return task.alias;
  return `task ${String(position)}`;
}

function CheckIcon() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">
      <path
        d="M3 8.5l3.2 3.2L13 4.8"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function MoreIcon() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">
      <circle cx="3.5" cy="8" r="1.4" fill="currentColor" />
      <circle cx="8" cy="8" r="1.4" fill="currentColor" />
      <circle cx="12.5" cy="8" r="1.4" fill="currentColor" />
    </svg>
  );
}

/** The Edit or Remove dialog a row's menu opened, and the task it is about. */
type RowDialog = { kind: "edit" | "remove"; task: DeadlineTask };

/** Clicks on a Mark complete button are ignored for this long after a completion: the next row slides under the pointer. */
export const CLICK_GUARD_MS = 500;

type Notice = { kind: "undo"; task: DeadlineTask; position: number } | { kind: "error"; text: string };

export function DeadlinesBody({ source, privacy }: WidgetProps<"deadlines">) {
  const now = useNow();
  const animate = useSettings((s) => s.animateNumbers);
  const queryClient = useQueryClient();
  const { tasks, skipped_lines: skipped, file_found: found } = source.data;

  // wi-b: adding, editing and removing. The Add dialog's trigger is the footer button; Edit and Remove open from a row's
  // menu, so their dialogs put the focus back themselves: on the row's menu button, the edited row's new one, or (after
  // a remove) the next row's, else the Add button.
  const [adding, setAdding] = useState(false);
  const [rowDialog, setRowDialog] = useState<RowDialog | null>(null);
  const [rowDialogOpen, setRowDialogOpen] = useState(false);
  const moreButtons = useRef(new Map<string, HTMLButtonElement>());
  const addButton = useRef<HTMLButtonElement>(null);
  const menuOpenedDialog = useRef(false);
  /** Where the focus goes when the row dialog closes: a task id (its menu button), or null for the Add button. */
  const focusOnClose = useRef<string | null>(null);
  /** A task id whose row was not drawn yet when its dialog closed (the answer's list lands a moment later). */
  const pendingFocus = useRef<string | null>(null);
  useLayoutEffect(() => {
    const id = pendingFocus.current;
    if (id === null) return;
    pendingFocus.current = null;
    moreButtons.current.get(id)?.focus();
  }, [source.data]);
  const openRowDialog = (kind: RowDialog["kind"], task: DeadlineTask) => {
    menuOpenedDialog.current = true;
    focusOnClose.current = task.id;
    setRowDialog({ kind, task });
    setRowDialogOpen(true);
  };
  const rowDialogClosed = (event: Event) => {
    event.preventDefault();
    const id = focusOnClose.current;
    const target = id === null ? undefined : moreButtons.current.get(id);
    if (target !== undefined) target.focus();
    else {
      addButton.current?.focus();
      pendingFocus.current = id;
    }
  };
  const saveAdd = async (fields: TaskFields): Promise<void> => {
    await addTask(queryClient, fields);
  };
  const saveEdit = async (task: DeadlineTask, fields: TaskFields): Promise<void> => {
    const body = await editTask(queryClient, task.id, fields);
    focusOnClose.current = body.id ?? null;
  };

  // A task marked complete leaves the list at once (before the answer): `hidden` holds those ids until Undo or a failure.
  const [hidden, setHidden] = useState<ReadonlySet<string>>(() => new Set());
  const [notice, setNotice] = useState<Notice | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const buttons = useRef(new Map<string, HTMLButtonElement>());
  const undoButton = useRef<HTMLButtonElement>(null);
  /** After a click: the id of the row whose button takes focus, null for "the Undo button", undefined for no move. */
  const focusAfter = useRef<string | null | undefined>(undefined);
  useEffect(
    () => () => {
      window.clearTimeout(timer.current);
    },
    [],
  );
  const show = (next: Notice | null) => {
    window.clearTimeout(timer.current);
    setNotice(next);
    if (next !== null)
      timer.current = window.setTimeout(() => {
        setNotice(null);
      }, NOTICE_MS);
  };
  const setHiding = (id: string, on: boolean) => {
    setHidden((current) => {
      const next = new Set(current);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  };

  const visible = tasks.filter((task) => task.state !== "completed" && !hidden.has(task.id));

  const confirmRemove = async (task: DeadlineTask): Promise<void> => {
    const at = visible.findIndex((t) => t.id === task.id);
    const next = visible[at + 1] ?? visible[at - 1];
    await removeTask(queryClient, task.id);
    focusOnClose.current = next?.id ?? null;
  };

  // One request at a time per task: an Undo must not overtake the completion it undoes.
  const chains = useRef(new Map<string, Promise<unknown>>());
  const lastCompleted = useRef(Number.NEGATIVE_INFINITY);
  const send = (id: string, completed: boolean) => {
    const next = (chains.current.get(id) ?? Promise.resolve())
      .catch(() => undefined)
      .then(() => markTask(queryClient, id, completed));
    chains.current.set(id, next);
    return next;
  };

  const complete = (task: DeadlineTask, position: number, clickedAt: number) => {
    if (clickedAt - lastCompleted.current < CLICK_GUARD_MS) return;
    lastCompleted.current = clickedAt;
    const at = visible.findIndex((t) => t.id === task.id);
    // The next row that has a button, else the nearest one before; with none, the Undo button.
    const others = visible.filter(markable);
    const next = visible.slice(at + 1).find(markable) ?? visible.slice(0, at).findLast(markable);
    focusAfter.current = others.length > 1 && next !== undefined ? next.id : null;
    setHiding(task.id, true);
    show({ kind: "undo", task, position });
    send(task.id, true).catch(() => {
      setHiding(task.id, false);
      show({ kind: "error", text: "Couldn't mark it complete. Try again." });
    });
  };
  const undo = (task: DeadlineTask) => {
    // (A8) Undo is a deliberate click in the bar, away from the list: it ends the guard, so a task marked right after an
    // Undo is not silently ignored
    lastCompleted.current = Number.NEGATIVE_INFINITY;
    setHiding(task.id, false);
    show(null);
    send(task.id, false).catch(() => {
      setHiding(task.id, true);
      show({ kind: "error", text: "Couldn't undo. The task is still complete." });
    });
  };

  // The clicked button is gone: keep keyboard focus in the card, on the next row's button (or the Undo button).
  useLayoutEffect(() => {
    const target = focusAfter.current;
    if (target === undefined) return;
    focusAfter.current = undefined;
    (target === null ? undoButton.current : buttons.current.get(target))?.focus();
  });

  const skippedNote = skipped > 0 && (
    <p className={styles["note"]}>{`${String(skipped)} ${skipped === 1 ? "line" : "lines"} skipped`}</p>
  );
  const noticeBar = (
    <div className={styles["notice"]} role="status">
      {notice?.kind === "undo" && (
        <div className={styles["bar"]}>
          <span className={styles["barText"]}>
            Task completed
            <span className={styles["barName"]}>
              <TaskName task={notice.task} privacy={privacy} />
            </span>
          </span>
          <button
            type="button"
            ref={undoButton}
            className={styles["undo"]}
            aria-label={`Undo completing ${taskLabel(notice.task, privacy, notice.position)}`}
            onClick={() => {
              undo(notice.task);
            }}
          >
            Undo
          </button>
        </div>
      )}
      {notice?.kind === "error" && (
        <p className={styles["error"]} role="alert">
          {notice.text}
        </p>
      )}
    </div>
  );

  const footer = (
    // keyed: the same element in every branch below, so the first add to a missing file keeps the dialog (and focus)
    <div key="footer" className={styles["footer"]}>
      <TaskDialog
        mode="add"
        open={adding}
        onOpenChange={setAdding}
        initial={addDefaults(now)}
        privacy={privacy}
        now={now}
        onSave={saveAdd}
        trigger={
          <Button ref={addButton} className={styles["add"]}>
            Add deadline
          </Button>
        }
      />
      {rowDialog !== null && (
        <>
          <TaskDialog
            key={`edit-${rowDialog.task.id}`}
            mode="edit"
            open={rowDialogOpen && rowDialog.kind === "edit"}
            onOpenChange={setRowDialogOpen}
            initial={fieldsOf(rowDialog.task)}
            privacy={privacy}
            now={now}
            onSave={(fields) => saveEdit(rowDialog.task, fields)}
            onCloseAutoFocus={rowDialogClosed}
          />
          <RemoveDialog
            key={`remove-${rowDialog.task.id}`}
            open={rowDialogOpen && rowDialog.kind === "remove"}
            onOpenChange={setRowDialogOpen}
            label={<TaskName task={rowDialog.task} privacy={privacy} />}
            onRemove={() => confirmRemove(rowDialog.task)}
            onCloseAutoFocus={rowDialogClosed}
          />
        </>
      )}
    </div>
  );

  if (!found)
    return (
      <>
        <p className={styles["note"]}>No deadlines.txt found</p>
        {footer}
      </>
    );
  if (visible.length === 0)
    return (
      <>
        <p className={styles["note"]}>No deadlines</p>
        {skippedNote}
        {noticeBar}
        {footer}
      </>
    );

  return (
    <>
      <ul className={styles["list"]} aria-label="Deadlines">
        {visible.map((task, index) => {
          const tones = STATUS[task.status];
          const left = leftText(task, source.receivedAt ?? now, now);
          return (
            <li key={task.id} className={styles["task"]}>
              <div className={styles["top"]}>
                <span role="img" aria-label={tones.label} className={styles["dot"]} data-tone={tones.dot} />
                <TaskName task={task} privacy={privacy} />
                {markable(task) && (
                  <button
                    type="button"
                    className={styles["check"]}
                    aria-label={`Mark ${taskLabel(task, privacy, index + 1)} complete`}
                    ref={(element) => {
                      if (element === null) buttons.current.delete(task.id);
                      else buttons.current.set(task.id, element);
                    }}
                    onClick={(event) => {
                      complete(task, index + 1, event.timeStamp);
                    }}
                  >
                    <CheckIcon />
                  </button>
                )}
                <DropdownMenu.Root modal={false}>
                  <DropdownMenu.Trigger asChild>
                    <button
                      type="button"
                      className={styles["check"]}
                      aria-label={`More actions for ${taskLabel(task, privacy, index + 1)}`}
                      ref={(element) => {
                        if (element === null) moreButtons.current.delete(task.id);
                        else moreButtons.current.set(task.id, element);
                      }}
                    >
                      <MoreIcon />
                    </button>
                  </DropdownMenu.Trigger>
                  <DropdownMenu.Portal>
                    <DropdownMenu.Content
                      className={styles["menu"]}
                      align="end"
                      sideOffset={6}
                      onCloseAutoFocus={(event) => {
                        // An item opened a dialog: it takes the focus, and gives it back when it closes.
                        if (menuOpenedDialog.current) event.preventDefault();
                        menuOpenedDialog.current = false;
                      }}
                    >
                      <DropdownMenu.Item
                        className={styles["menuItem"]}
                        onSelect={() => {
                          openRowDialog("edit", task);
                        }}
                      >
                        Edit
                      </DropdownMenu.Item>
                      <DropdownMenu.Item
                        className={`${styles["menuItem"] ?? ""} ${styles["danger"] ?? ""}`}
                        onSelect={() => {
                          openRowDialog("remove", task);
                        }}
                      >
                        Remove
                      </DropdownMenu.Item>
                    </DropdownMenu.Content>
                  </DropdownMenu.Portal>
                </DropdownMenu.Root>
              </div>
              <div className={styles["times"]}>
                <span className="mono">{whenLabel(task.deadline, now)}</span>
                <span className={`${styles["left"] ?? ""} mono`} data-tone={left.tone}>
                  {left.text}
                </span>
              </div>
              <ProgressBar
                value={task.progress * 100}
                aria-label={`Time left, task ${String(index + 1)}`}
                height={4}
                tone={tones.bar}
                animate={animate}
              />
            </li>
          );
        })}
      </ul>
      {skippedNote}
      {noticeBar}
      {footer}
    </>
  );
}
