import type { DeadlineTask } from "@/api/schemas";
import { DASH } from "@/lib/format";

const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"] as const;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"] as const;
const pad = (n: number): string => String(n).padStart(2, "0");
/** The local calendar date as a day number (DST-safe: it counts dates, not 24 h blocks). */
const dayNumber = (d: Date): number => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) / 86_400_000;

/**
 * A deadline as the card shows it, in the viewer's local time: `Today 23:59` for today, `Sat 12:00` for the next six
 * days, otherwise `Nov 20` (also for any earlier day). An unparseable time gives DASH.
 * @param deadline ISO-8601 with an offset (the backend's `deadline`)
 * @param now ms since the epoch
 */
export function whenLabel(deadline: string, now: number): string {
  const at = new Date(deadline);
  if (Number.isNaN(at.getTime())) return DASH;
  const clock = `${pad(at.getHours())}:${pad(at.getMinutes())}`;
  const ahead = dayNumber(at) - dayNumber(new Date(now));
  if (ahead === 0) return `Today ${clock}`;
  if (ahead >= 1 && ahead <= 6) return `${WEEKDAYS[at.getDay()] ?? ""} ${clock}`;
  return `${MONTHS[at.getMonth()] ?? ""} ${String(at.getDate())}`;
}

/**
 * Seconds until a pending task starts: the authoritative seconds to the deadline minus the task's length. The length
 * comes from the two ISO times, which can be an hour off across a DST change (the same caveat as the backend plan's
 * §5); NaN when either time is unparseable.
 */
export function startsIn(
  task: Pick<DeadlineTask, "start" | "deadline">,
  remainingToDeadline: number,
): number {
  const length = (Date.parse(task.deadline) - Date.parse(task.start)) / 1000;
  return remainingToDeadline - length;
}
