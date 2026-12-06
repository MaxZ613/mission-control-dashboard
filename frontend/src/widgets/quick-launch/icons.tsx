import { isRestartJob, type Job } from "@/agents/jobs/api";

/*
 * wi-h2: a quick launch tile's icon. The kind comes from what the job is (its special kind, else its id), never from any
 * text a user wrote: the collector restart gets "restart", a soak, check or test job "check", anything else "play".
 */

export type JobIconKind = "restart" | "check" | "play";

/** A job id naming a soak, a check or a test as one of its dash-separated words ("soak", "full-tests", "release-checks"). */
const CHECK_RX = /(^|-)(soak|checks?|tests?|verify|smoke|lint)(-|$)/;

export function jobIconKind(job: Pick<Job, "id" | "special">): JobIconKind {
  if (isRestartJob(job)) return "restart";
  return CHECK_RX.test(job.id) ? "check" : "play";
}

/** Inline SVG in the text colour (the tile gives it its tone); decorative, so hidden from screen readers. */
export function JobIcon({ kind, className }: { kind: JobIconKind; className?: string }) {
  return (
    <svg
      aria-hidden="true"
      focusable="false"
      data-icon={kind}
      className={className}
      viewBox="0 0 24 24"
      width="18"
      height="18"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      {kind === "restart" && (
        <>
          <path d="M20 12a8 8 0 1 1-2.34-5.66" />
          <path d="M20 4v4.5h-4.5" />
        </>
      )}
      {kind === "check" && (
        <>
          <circle cx="12" cy="12" r="8.5" />
          <path d="M8.2 12.4l2.6 2.6 5-5.4" />
        </>
      )}
      {kind === "play" && <path d="M8.5 5.5v13l10-6.5z" fill="currentColor" />}
    </svg>
  );
}
