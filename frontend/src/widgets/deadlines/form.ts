import type { TaskFields } from "@/api/deadlineActions";

/**
 * The add / edit form's rules, mirroring the backend's (`core/deadlines.py` `validate_task`), which stays the
 * authority: a refusal it still makes is shown as the server's error. Messages name the problem, never the value.
 */
export const NAME_MAX = 200;
export const ALIAS_MAX = 60;
const YEAR_MIN = 1900;
const YEAR_MAX = 9999;
const GRACE_MS = 3_600_000;
const DAY_MS = 86_400_000;

export type TaskField = keyof TaskFields;
export type FieldErrors = Partial<Record<TaskField, string>>;

const pad = (n: number, width = 2): string => String(n).padStart(width, "0");

/** A time as an `<input type="datetime-local">` value in local time: `YYYY-MM-DDTHH:MM` (seconds dropped). */
export function toLocalInput(ms: number): string {
  const d = new Date(ms);
  return `${pad(d.getFullYear(), 4)}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const LOCAL_INPUT = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})$/;

/**
 * The wall-clock time a form value names, as naive "ms" (the fields read as if they were UTC, never shifted by a time
 * zone or a DST change: the backend compares naive local times too), or NaN if it is not a real `YYYY-MM-DDTHH:MM`.
 * A time inside a spring-forward gap is a real wall-clock value here, as it is for the backend.
 */
export function parseLocalInput(value: string): number {
  const match = LOCAL_INPUT.exec(value);
  if (match === null) return Number.NaN;
  const [year, month, day, hour, minute] = match.slice(1).map(Number) as [
    number,
    number,
    number,
    number,
    number,
  ];
  if (year < YEAR_MIN || year > YEAR_MAX || hour > 23 || minute > 59) return Number.NaN;
  const wall = Date.UTC(year, month - 1, day, hour, minute);
  const d = new Date(wall);
  const real = d.getUTCFullYear() === year && d.getUTCMonth() === month - 1 && d.getUTCDate() === day;
  return real ? wall : Number.NaN;
}

/** `now` (ms since the epoch) as the same naive wall-clock "ms" in local time. */
function wallNow(now: number): number {
  const d = new Date(now);
  return Date.UTC(d.getFullYear(), d.getMonth(), d.getDate(), d.getHours(), d.getMinutes(), d.getSeconds());
}

/**
 * Length in code points (the backend's `len`), not UTF-16 units, so the two limits agree: an emoji counts once. Not
 * graphemes either (a flag is two): the backend's count is the rule.
 */
function codePoints(text: string): number {
  return Array.from(text).length; // a string iterates by code point
}

/** What the Add dialog starts with: no name, the start now (seconds dropped) and the deadline a day later. */
export function addDefaults(now: number): TaskFields {
  const start = Math.floor(now / 60_000) * 60_000;
  return { name: "", alias: "", start: toLocalInput(start), deadline: toLocalInput(start + DAY_MS) };
}

/** What the Edit dialog starts with: the task's fields, its ISO times shown in local time. */
export function fieldsOf(task: { name: string; alias: string; start: string; deadline: string }): TaskFields {
  return {
    name: task.name,
    alias: task.alias,
    start: toLocalInput(Date.parse(task.start)),
    deadline: toLocalInput(Date.parse(task.deadline)),
  };
}

// A line break, any other control character (C0, DEL, C1), a line or paragraph separator, a BOM, or a lone surrogate
// (with the `u` flag a surrogate range matches only an unpaired one: a pair is read as one code point).
// eslint-disable-next-line no-control-regex -- control characters are exactly what this refuses
const FORBIDDEN = /[\u0000-\u001f\u007f-\u009f\u2028\u2029\ufeff\ud800-\udfff]/u;

/** The backend's text rule, for the name (`min` 1) and the short name (`min` 0); null when the text is fine. */
function textError(value: string, label: string, min: number, max: number): string | null {
  const text = value.trim();
  if (text.length < min) return `Enter a ${label.toLowerCase()}.`;
  if (codePoints(text) > max) return `${label} can be at most ${String(max)} characters.`;
  if (text.includes("|")) return `${label} can't contain "|".`;
  if (text.startsWith("#")) return `${label} can't start with "#".`;
  if (FORBIDDEN.test(text)) return `${label} can't contain line breaks or control characters.`;
  return null;
}

/** Each field's problem, by the backend's rules (`now`: ms since the epoch, for "the deadline has already passed"). */
export function validate(fields: TaskFields, now: number): FieldErrors {
  const errors: FieldErrors = {};
  const name = textError(fields.name, "Name", 1, NAME_MAX);
  if (name !== null) errors.name = name;
  const alias = textError(fields.alias, "Short name", 0, ALIAS_MAX);
  if (alias !== null) errors.alias = alias;
  const start = parseLocalInput(fields.start);
  const deadline = parseLocalInput(fields.deadline);
  if (Number.isNaN(start)) errors.start = "Enter a start date and time.";
  if (Number.isNaN(deadline)) errors.deadline = "Enter a deadline date and time.";
  else if (!Number.isNaN(start) && deadline <= start)
    errors.deadline = "The deadline must be after the start.";
  else if (deadline + GRACE_MS < wallNow(now))
    errors.deadline = "That deadline passed more than an hour ago.";
  return errors;
}

/** The fields as the backend stores them (names stripped), for sending and for "has anything changed". */
export function normalized(fields: TaskFields): TaskFields {
  return { ...fields, name: fields.name.trim(), alias: fields.alias.trim() };
}

export function sameFields(a: TaskFields, b: TaskFields): boolean {
  const x = normalized(a);
  const y = normalized(b);
  return x.name === y.name && x.alias === y.alias && x.start === y.start && x.deadline === y.deadline;
}
