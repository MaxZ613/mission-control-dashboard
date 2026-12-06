import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import { z } from "zod";
import { ApiError, getJson } from "@/api/client";

/** Why the list is empty: a fixed set, the same as the backend's `core/projects_list.py` REASONS (wi-a fix round F1). */
export const PROJECT_REASONS = [
  "agents off",
  "no launch repos",
  "unreadable",
  "unapproved",
  "unverified",
] as const;
export type ProjectReason = (typeof PROJECT_REASONS)[number];

/**
 * `GET /api/projects` (widget improvements P0): the projects the git, test health and stage progress widgets report on,
 * from the launch repos the user approved with Windows Hello.
 *
 * **Privacy:** a project's `name` is `names` data: a widget that shows it wraps it in `<Private level="names">` (masked
 * from `semi` up), like a deadline's name. The id is a salted hash and may be shown. The backend never sends a project's
 * path, and an entry is strict, so a body that ever carried one would fail here instead of reaching the UI.
 */
export const projectsSchema = z.looseObject({
  projects: z.array(z.strictObject({ id: z.string().min(1), name: z.string().min(1) })),
  source: z.literal("launch-repos"),
  available: z.boolean(),
  reason: z.enum(PROJECT_REASONS).nullable(),
});
export type Projects = z.infer<typeof projectsSchema>;
export type Project = Projects["projects"][number];

export const PROJECTS_KEY = ["projects"] as const;
/** The backend caches the list for 30 s, so a faster poll would only repeat it. */
export const PROJECTS_POLL_MS = 30_000;

export type ProjectsResult =
  | { status: "loading"; data: null; stale: false; error: null }
  | { status: "unavailable"; data: null; stale: false; error: string }
  | { status: "ok"; data: Projects; stale: boolean; error: string | null };

function errorText(error: unknown): string {
  return error instanceof ApiError ? (error.error ?? error.message) : "unreachable";
}

/**
 * The projects list, polled every 30 s (paused while the window is hidden, TanStack's default, like the other polls). A
 * failed poll after a good one keeps the last list, marked stale with the reason; before any good answer it is
 * "unavailable". There is no widget yet: batch 2's widgets read it.
 */
export function useProjects(): ProjectsResult {
  const { data, error } = useQuery({
    queryKey: PROJECTS_KEY,
    queryFn: ({ signal }) => getJson("/api/projects", projectsSchema, { signal }),
    refetchInterval: PROJECTS_POLL_MS,
  });
  return useMemo((): ProjectsResult => {
    if (data === undefined) {
      return error === null
        ? { status: "loading", data: null, stale: false, error: null }
        : { status: "unavailable", data: null, stale: false, error: errorText(error) };
    }
    return { status: "ok", data, stale: error !== null, error: error === null ? null : errorText(error) };
  }, [data, error]);
}
