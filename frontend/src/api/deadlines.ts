import type { DeadlineTask } from "@/api/schemas";

/**
 * Seconds until the deadline, counted down on the client from the response's `remaining_seconds` and the time the
 * response arrived (plan §6). Never from the ISO times: across a DST change they differ by an hour from the
 * backend's naive local-time seconds, which are authoritative. Negative once the deadline has passed.
 * @param receivedAt ms since the epoch when the response arrived
 * @param now ms since the epoch
 */
export function deadlineRemaining(
  task: Pick<DeadlineTask, "remaining_seconds">,
  receivedAt: number,
  now: number,
): number {
  return task.remaining_seconds - (now - receivedAt) / 1000;
}

/** The same for the one-hour grace period after the deadline; floored at 0 as the backend floors it. */
export function graceRemaining(
  task: Pick<DeadlineTask, "grace_remaining_seconds">,
  receivedAt: number,
  now: number,
): number {
  return Math.max(0, task.grace_remaining_seconds - (now - receivedAt) / 1000);
}
