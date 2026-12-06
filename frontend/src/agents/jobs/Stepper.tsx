import { useState, type KeyboardEvent } from "react";
import styles from "./jobs.module.css";

/*
 * C1b, reworked in wi-h1: a whole-number stepper (the WAI-ARIA spinbutton pattern) drawn as one grouped control: − and +
 * joined to a numeric field, with quieter −10 / +10 text buttons beside the group for a wide range.
 *
 * - The field is a real <input> (inputMode numeric) with the spinbutton role. Typing is allowed; on blur or Enter the
 *   typed text is read: a whole number is clamped to min..max, anything else (empty, letters, a fraction) goes back to
 *   the last good value. Only a clamped whole number ever reaches onChange, so no free text leaves the control. Enter
 *   never submits the surrounding form (an input method's composing Enter is left alone). While text is typed,
 *   aria-valuetext is that text and aria-valuenow the clamped number it reads as (else the value), so what a screen
 *   reader says matches what is shown; a value or range changed from outside drops the draft.
 * - Arrow Up/Down step by 1, Page Up/Down by 10, Home and End go to the bounds (the WAI-ARIA keys). Arrow Left/Right
 *   are the text field's own: they move the caret and never step (planner, wi-h1 second review).
 * - A button at its bound is aria-disabled (it stays focusable and does nothing), so a keyboard user's focus isn't
 *   dropped. When the whole control is disabled, every part is inert.
 */

const clamp = (value: number, min: number, max: number) => Math.min(max, Math.max(min, value));

/**
 * The typed text as a whole number, or null when it isn't one ("", "abc", "4.5", "1e3"). Full-width digits and signs
 * (a Japanese or Chinese keyboard's ０–９, ＋, －) and the minus sign U+2212 read as their ASCII forms; a leading "+" is
 * allowed.
 */
function parseWhole(text: string): number | null {
  const ascii = text
    .trim()
    .replace(/[０-９]/g, (digit) => String(digit.charCodeAt(0) - 0xff10))
    .replace(/^[−－]/, "-")
    .replace(/^＋/, "+");
  return /^[+-]?\d{1,9}$/.test(ascii) ? Number(ascii) : null;
}

export function Stepper({
  value,
  min,
  max,
  labelId,
  label,
  disabled = false,
  onChange,
}: {
  value: number;
  min: number;
  max: number;
  /** the id of the element naming it (its field label) */
  labelId: string;
  /** its field's words, for the buttons' names ("Minutes: one less") */
  label: string;
  disabled?: boolean;
  onChange: (value: number) => void;
}) {
  /** what the user has typed and not yet committed; null while the field shows the value itself */
  const [draft, setDraft] = useState<string | null>(null);
  // a new value or range from outside drops an uncommitted draft, so the field never shows a stale number
  const [seen, setSeen] = useState({ value, min, max });
  if (seen.value !== value || seen.min !== min || seen.max !== max) {
    setSeen({ value, min, max });
    setDraft(null);
  }
  const big = max - min >= 20; // a wide range also gets ten-at-a-time buttons
  const set = (next: number) => {
    setDraft(null);
    const bounded = clamp(Math.round(next), min, max);
    if (bounded !== value) onChange(bounded);
  };
  /** the number a key steps from: the typed one when it reads as a number, else the value */
  const base = () => {
    const typed = draft === null ? null : parseWhole(draft);
    return typed === null ? value : clamp(typed, min, max);
  };
  const commit = () => {
    if (draft === null) return;
    const typed = parseWhole(draft);
    if (typed === null)
      setDraft(null); // not a number: back to the last good value
    else set(typed);
  };
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (disabled) return;
    if (event.key === "Enter") {
      if (event.nativeEvent.isComposing) return; // an input method's Enter confirms its text: not a commit
      event.preventDefault(); // commit only: never submit the dialog's form
      commit();
      return;
    }
    const step: Record<string, (from: number) => number> = {
      ArrowUp: (from) => from + 1,
      ArrowDown: (from) => from - 1,
      PageUp: (from) => from + 10,
      PageDown: (from) => from - 10,
      Home: () => min,
      End: () => max,
    };
    const next = step[event.key];
    if (next === undefined) return;
    event.preventDefault();
    set(next(base()));
  };
  const atMin = value <= min || undefined;
  const atMax = value >= max || undefined;
  return (
    <span className={styles["stepper"]} data-disabled={disabled || undefined}>
      {big && (
        <button
          type="button"
          className={styles["stepTen"]}
          aria-label={`${label}: −10`}
          disabled={disabled}
          aria-disabled={atMin}
          onClick={() => {
            set(value - 10);
          }}
        >
          −10
        </button>
      )}
      <span className={styles["stepGroup"]}>
        <button
          type="button"
          className={styles["stepButton"]}
          aria-label={`${label}: one less`}
          disabled={disabled}
          aria-disabled={atMin}
          onClick={() => {
            set(value - 1);
          }}
        >
          −
        </button>
        <input
          type="text"
          inputMode="numeric"
          role="spinbutton"
          autoComplete="off"
          spellCheck={false}
          maxLength={10}
          tabIndex={disabled ? -1 : 0}
          className={`mono ${styles["stepValue"] ?? ""}`}
          aria-labelledby={labelId}
          aria-valuenow={base()}
          aria-valuetext={draft ?? undefined}
          aria-valuemin={min}
          aria-valuemax={max}
          aria-disabled={disabled || undefined}
          disabled={disabled}
          value={draft ?? String(value)}
          onChange={(event) => {
            setDraft(event.target.value);
          }}
          onBlur={commit}
          onKeyDown={onKeyDown}
        />
        <button
          type="button"
          className={styles["stepButton"]}
          aria-label={`${label}: one more`}
          disabled={disabled}
          aria-disabled={atMax}
          onClick={() => {
            set(value + 1);
          }}
        >
          +
        </button>
      </span>
      {big && (
        <button
          type="button"
          className={styles["stepTen"]}
          aria-label={`${label}: +10`}
          disabled={disabled}
          aria-disabled={atMax}
          onClick={() => {
            set(value + 10);
          }}
        >
          +10
        </button>
      )}
    </span>
  );
}
