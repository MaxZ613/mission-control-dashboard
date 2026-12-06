import { type KeyboardEvent, useEffect, useId, useRef, useState } from "react";
import type { SnoozedItem } from "@/api/agents";
import { Button } from "@/ui";
import agentStyles from "@/widgets/agents-status/Agents.module.css";
import { AgentIcon } from "@/widgets/agents-status/common";
import { RunNames } from "@/widgets/agents-status/naming";
import { useNow } from "@/widgets/clock";
import { clockText, focusActive, useQuiet, useQuietChange } from "./quiet";
import styles from "./alerts.module.css";

/*
 * 5.2 SN and FO: the app's buttons for snooze and focus mode. Each is a signed settings change the collector applies by
 * its one set of rules (core/agents/quiet.py); what they show comes back on the attention answer, so a snooze or a
 * focus made anywhere else (later: by the desk's command tool) shows here at once and can be undone here.
 */

/** The snooze lengths a row offers (the collector's quiet.SNOOZE_MINUTES). */
export const SNOOZE_CHOICES = [
  { minutes: 15, label: "15 min" },
  { minutes: 60, label: "1 h" },
] as const;

/** The focus lengths (the collector's quiet.FOCUS_MINUTES; null: until turned off). */
export const FOCUS_CHOICES = [
  { minutes: 30, label: "30 min" },
  { minutes: 60, label: "1 h" },
  { minutes: null, label: "Until I turn it off" },
] as const;

export const FOCUS_NOTE =
  "Holds your-turn sounds and pop-ups; needs-you still chimes unless you hold everything. The taskbar dot still shows.";

/** The choices take the keyboard focus when they open, and the button that opened them gets it back when they close
 * (never at mount). */
function useChoiceFocus(open: boolean) {
  const opener = useRef<HTMLButtonElement>(null);
  const first = useRef<HTMLButtonElement>(null);
  const was = useRef(open);
  useEffect(() => {
    if (was.current === open) return;
    was.current = open;
    (open ? first : opener).current?.focus();
  }, [open]);
  return { opener, first };
}

/** Escape closes a group of choices, as Cancel does (the opener then gets the keyboard back). */
function closeOnEscape(setOpen: (open: boolean) => void) {
  return (event: KeyboardEvent<HTMLElement>) => {
    if (event.key !== "Escape") return;
    event.stopPropagation();
    setOpen(false);
  };
}

/** SN: a row's "Snooze", which opens its two lengths in place. `describedBy`: the id of the row's names. */
export function SnoozeButton({ runId, describedBy }: { runId: string; describedBy?: string | undefined }) {
  const [open, setOpen] = useState(false);
  const { run, busy, problem } = useQuietChange();
  const { opener, first } = useChoiceFocus(open);
  const escape = closeOnEscape(setOpen);
  return (
    <span className={styles["snooze"]}>
      {open ? (
        <span role="group" aria-label="Snooze for" className={styles["choices"]}>
          {SNOOZE_CHOICES.map(({ minutes, label }, n) => (
            <Button
              key={minutes}
              ref={n === 0 ? first : undefined}
              className={styles["small"] ?? ""}
              onKeyDown={escape}
              aria-describedby={describedBy}
              disabled={busy}
              onClick={(event) => {
                const card = event.currentTarget.closest("[data-attention-body]");
                void run({ snooze: runId, minutes }).then((done) => {
                  if (!done) setOpen(false);
                  // done: the row left the list with this button; the keyboard goes to the Snoozed fold, not <body>
                  else card?.querySelector<HTMLButtonElement>("[data-snoozed] > button")?.focus();
                });
              }}
            >
              {label}
            </Button>
          ))}
          <button
            type="button"
            className={styles["link"]}
            onKeyDown={escape}
            onClick={() => {
              setOpen(false);
            }}
          >
            Cancel
          </button>
        </span>
      ) : (
        <Button
          ref={opener}
          className={styles["small"] ?? ""}
          title="Hide it for a while; it comes back, and chimes, if it still needs you"
          aria-describedby={describedBy}
          onClick={() => {
            setOpen(true);
          }}
        >
          Snooze
        </Button>
      )}
      {problem !== null && (
        <span role="alert" className={styles["problem"]}>
          {problem}
        </span>
      )}
    </span>
  );
}

/** SN: "Snoozed (N)": the rows snoozed now, each with when it comes back and "Wake now" (the snooze's undo). Collapsed
 * at first; nothing at all when nothing is snoozed. */
export function SnoozedFold({ items }: { items: readonly SnoozedItem[] }) {
  const [open, setOpen] = useState(false);
  const listId = useId();
  const toggle = useRef<HTMLButtonElement>(null);
  const { run, busy, problem } = useQuietChange();
  if (items.length === 0) return null;
  return (
    <div className={agentStyles["older"]} data-snoozed="">
      <button
        type="button"
        ref={toggle}
        className={agentStyles["olderToggle"]}
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        onClick={() => {
          setOpen(!open);
        }}
      >
        <span aria-hidden="true">{open ? "▾" : "▸"}</span> Snoozed ({String(items.length)})
      </button>
      {open && (
        <div id={listId} className={agentStyles["hiddenBody"]}>
          <ul className={agentStyles["list"]} aria-label="Snoozed rows">
            {items.map((item) => (
              <li key={item.run_id} className={styles["snoozedRow"]}>
                <AgentIcon kind={item.kind} />
                <div id={`${listId}-${item.run_id}`} className={agentStyles["who"]}>
                  <RunNames run={item} second={item.level === "needs" ? "Needs you" : "Your turn"} />
                </div>
                <span className={`mono ${styles["when"] ?? ""}`}>back at {clockText(item.until)}</span>
                <button
                  type="button"
                  className={agentStyles["showAgain"]}
                  aria-describedby={`${listId}-${item.run_id}`}
                  disabled={busy}
                  onClick={() => {
                    void run({ wake: item.run_id }).then(() => toggle.current?.focus());
                  }}
                >
                  Wake now
                </button>
              </li>
            ))}
          </ul>
          {problem !== null && (
            <p role="alert" className={agentStyles["sub"]}>
              {problem}
            </p>
          )}
        </div>
      )}
    </div>
  );
}

/** FO: one switch, on the Agents page header and in Settings → Notifications. Off: "Focus", which opens its three
 * lengths. On: "Focus on until 14:30" (or "until you turn it off") and "Turn off". */
export function FocusControl({ place }: { place: "header" | "settings" }) {
  const { focus } = useQuiet();
  const { run, busy, problem } = useQuietChange();
  const [open, setOpen] = useState(false);
  const on = focusActive(focus, useNow()); // (the shared clock: the switch turns itself off at the end time)
  const { opener, first } = useChoiceFocus(open && !on);
  const escape = closeOnEscape(setOpen);
  return (
    <span className={styles["focus"]} data-focus={on ? "on" : "off"}>
      {on && focus !== null ? (
        <>
          <span role="status" className={styles["focusOn"]}>
            Focus on {focus.until === null ? "until you turn it off" : `until ${clockText(focus.until)}`}
          </span>
          <Button
            className={styles["small"] ?? ""}
            disabled={busy}
            onClick={() => {
              void run({ focus: "off" }).then(() => {
                setOpen(false);
              });
            }}
          >
            Turn off focus
          </Button>
        </>
      ) : open ? (
        <span role="group" aria-label="Focus for" className={styles["choices"]}>
          {FOCUS_CHOICES.map(({ minutes, label }, n) => (
            <Button
              key={label}
              ref={n === 0 ? first : undefined}
              className={styles["small"] ?? ""}
              onKeyDown={escape}
              disabled={busy}
              onClick={() => {
                void run({ focus: "on", minutes }).then((done) => {
                  if (done) setOpen(false);
                });
              }}
            >
              {label}
            </Button>
          ))}
          <button
            type="button"
            className={styles["link"]}
            onKeyDown={escape}
            onClick={() => {
              setOpen(false);
            }}
          >
            Cancel
          </button>
        </span>
      ) : (
        <Button
          ref={opener}
          className={place === "header" ? "" : (styles["small"] ?? "")}
          title={FOCUS_NOTE}
          onClick={() => {
            setOpen(true);
          }}
        >
          {place === "header" ? "Focus mode" : "Turn focus on"}
        </Button>
      )}
      {problem !== null && (
        <span role="alert" className={styles["problem"]}>
          {problem}
        </span>
      )}
    </span>
  );
}
