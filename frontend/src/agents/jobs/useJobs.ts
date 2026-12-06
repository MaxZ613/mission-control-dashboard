import { useQueries, useQuery } from "@tanstack/react-query";
import { useSettings } from "@/settings";
import type { PrivacyLevel } from "@/widgets/privacy";
import {
  fetchJobOptions,
  JOB_OPTIONS_KEY,
  jobFactsOf,
  launchesQuery,
  type Job,
  type JobLaunch,
  type JobRequest,
} from "./api";

/** The saved jobs and where they run: the first launch repo whose options list any (the dashboard's own: others get
 * none). Reused by the quick launch pad (C8). */
export interface JobsState {
  jobs: Job[];
  /** the launch repo the jobs run in, or null while none listed any */
  repo: string | null;
  templateCommit: string | null;
  pending: boolean;
  /** no repo listed jobs and at least one repo's options failed: the first failure (for its sentence), so a failed
   * dashboard repo isn't hidden behind another repo's empty answer */
  error: unknown;
}

export function useJobs(repos: readonly string[], privacy?: PrivacyLevel): JobsState {
  const fallback = useSettings((s) => s.privacy);
  const level = privacy ?? fallback;
  const answers = useQueries({
    queries: repos.slice(0, 20).map((repo) => ({
      queryKey: [JOB_OPTIONS_KEY, repo, level],
      queryFn: () => fetchJobOptions(repo, level),
      retry: false,
      staleTime: 30_000,
    })),
  });
  const index = answers.findIndex((a) => (a.data?.jobs.length ?? 0) > 0);
  const found = index < 0 ? undefined : answers[index];
  const failed = answers.find((a) => a.isError);
  const pending = found === undefined && answers.some((a) => a.isPending);
  return {
    jobs: found?.data?.jobs ?? [],
    repo: index < 0 ? null : (repos[index] ?? null),
    templateCommit: found?.data?.template_commit ?? null,
    pending,
    error: found === undefined && !pending && failed !== undefined ? failed.error : null,
  };
}

/** The job facts of the served launches and the open job requests: a `select` over the shared launches query (no poll
 * of its own; it refreshes whenever the Launched card, the request poll or a change notice reads the launches). */
export function useJobLaunches(enabled = true) {
  const privacy = useSettings((s) => s.privacy);
  return useQuery({
    ...launchesQuery(privacy),
    refetchInterval: false,
    retry: false,
    enabled,
    select: jobFactsOf,
  });
}

/** One launch's job facts, or null (not a job, or not among the served launches). */
export function useJobLaunch(launchId: string | null): JobLaunch | null {
  const query = useJobLaunches(launchId !== null);
  return query.data?.launches.find((l) => l.launch_id === launchId) ?? null;
}

/** Whether an open request is a job request, and its job and params:
 * - "reading": the facts aren't read yet (its Review waits);
 * - "plain": not a job request (the usual launch review);
 * - "job": a job request, its values read;
 * - "unreadable": a job request whose values couldn't be read, or the job facts couldn't be read at all (never the
 *   plain review: it says so in a sentence). */
export type JobRequestRead =
  { state: "reading" | "plain" | "unreadable"; request: null } | { state: "job"; request: JobRequest };

export function useJobRequest(requestId: string): JobRequestRead {
  const query = useJobLaunches();
  const facts = query.data;
  if (facts === undefined) return { state: query.isError ? "unreadable" : "reading", request: null };
  const request = facts.requests.find((r) => r.request_id === requestId);
  if (request !== undefined) return { state: "job", request };
  if (!facts.ok || facts.jobRequestIds.includes(requestId)) return { state: "unreadable", request: null };
  return { state: "plain", request: null };
}
