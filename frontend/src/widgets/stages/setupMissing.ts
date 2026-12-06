import type { StageProject, TestHealthProject } from "@/api/schemas";
import type { Source } from "@/api/useSource";

/**
 * wi-k: which file a project is missing, as each card decides "Not set up", so the other card can tell whether one paste
 * may ask for both files. Both answers name a project by its `id`: the projects list's salted project hash
 * (`core/projects_list.py` `Project.id`), which `/api/stage-progress` and `/api/test-health` both copy as is. Never by
 * the name, which the user may give two repos alike.
 */

/** Stage progress's "Not set up": no `docs/progress.md` and no briefs (no docs folder, or a docs folder with neither). */
export function progressMissing(project: StageProject): boolean {
  return project.source === "none" && (project.error === null || project.error === "no docs");
}

/**
 * What the Build and test health card asks before it adds the progress part to its prompt: Stage progress's "Not set up",
 * and the backend not saying progress.md is there in some form (review: a future state with `source: "none"` and a
 * progress file must never get a request for a file the repo has).
 */
export function progressFileMissing(project: StageProject): boolean {
  return progressMissing(project) && (project.progress_file === "missing" || project.progress_file === null);
}

/**
 * Build and test health's "Not set up": no `.mc/test-runs.jsonl` at all. The same branch `Tests.tsx` reaches last: not a
 * missing folder or an unreadable record, no file present (an empty one is "Recorder set up"), no refused lines and no
 * suites.
 */
export function recordMissing(project: TestHealthProject): boolean {
  const { pytest, vitest, playwright } = project.suites;
  return (
    project.error === null &&
    !project.present &&
    project.bad_lines === 0 &&
    pytest === null &&
    vitest === null &&
    playwright === null
  );
}

/**
 * True only when the other card's source confirms that the project `id` is missing that card's file too. The safe
 * answer, false, whenever it cannot be sure: the source is loading, unavailable, stale (its last poll failed), or does
 * not list the project. A paste must never ask for a file the repo already has.
 */
export function alsoMissing<P extends { id: string }>(
  other: Source<{ projects: readonly P[] }>,
  id: string,
  missing: (project: P) => boolean,
): boolean {
  if (other.status !== "ok" || other.stale || other.data === null) return false;
  const project = other.data.projects.find((p) => p.id === id);
  return project !== undefined && missing(project);
}
