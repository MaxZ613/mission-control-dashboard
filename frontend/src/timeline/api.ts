import { useQuery } from "@tanstack/react-query";
import { z } from "zod";
import { PROJECT_HASH_RX, signedRequest } from "@/api/agents";
import type { PrivacyLevel } from "@/widgets/privacy";

/*
 * Stage 5.2 U3: the timeline read route (5.2 D1, core/agents/loop_wiring.py `LoopWiring.timeline`), POST {privacy}.
 * Across repos: each loop's versions (newest TIMELINE_VERSIONS, the rest counted), approvals, stops and active line, the
 * spend per UTC day from the versions' costs, and each kept run's whole spend (setup and unnumbered tries are charged to
 * no version). Numbers, hashes and fixed labels only; the loop's goal is free text the collector sends at privacy off only
 * (S-3), the repo's name at off and semi. Signed like the other agents routes. Its own schema here (src/loops is U1's).
 */

export const TIMELINE_PATH = "/api/agents/loops/timeline";
/** How often the timeline is read again (it reads every loop's lineage in the collector, so not at the list's pace). */
export const TIMELINE_INTERVAL_MS = 60_000;
export const TIMELINE_KEY = "loop-timeline";
const SLOW_MS = 15_000;

export const STOP_REASONS = [
  "iterations",
  "plateau",
  "cost_cap",
  "wall",
  "user",
  "crashes",
  "unseen_used_up",
] as const;
export type StopReason = (typeof STOP_REASONS)[number];
export const VERSION_STATES = ["candidate", "rejected", "approved", "shadow", "retired", "active"] as const;

const at = z.number().nonnegative().nullable();
const usd = z.number().nonnegative().nullable();
const number = z.number().int().min(0).max(999_999);
/** lineage's version id: `<commit>:<sha256 of the harness tree | none>` */
const versionId = z.string().regex(/^(?:[0-9a-f]{40}|[0-9a-f]{64}):(?:[0-9a-f]{64}|none)$/);
const runId = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$/);
const repo = z.string().regex(PROJECT_HASH_RX);
const count = z.number().int().nonnegative();

export const timelineVersionSchema = z.object({
  id: versionId,
  number,
  at,
  state: z.enum(VERSION_STATES),
  run_id: runId.nullable(),
  cost_usd: usd,
});
export type TimelineVersion = z.infer<typeof timelineVersionSchema>;

export const timelineLoopSchema = z.object({
  repo,
  /** the loop's declared name: a label (null for a repo with no kept run) */
  name: z.string().max(80).nullable(),
  /** free text: privacy off only (the collector sends null otherwise; the page never shows it at semi or full) */
  goal: z.string().max(200).nullable(),
  /** the repo's name in Settings: off and semi only */
  repo_name: z.string().max(120).nullable(),
  readable: z.boolean(),
  history_incomplete: z.boolean(),
  active: versionId.nullable(),
  versions: z.array(timelineVersionSchema),
  versions_total: count,
  versions_truncated: count,
  approvals: z.array(z.object({ id: versionId, number, run_id: runId, at })),
  stops: z.array(z.object({ at: z.number().nonnegative(), run_id: runId, reason: z.enum(STOP_REASONS) })),
  active_line: z.array(z.object({ id: versionId, number: number.nullable(), at: z.number().nonnegative() })),
});
export type TimelineLoop = z.infer<typeof timelineLoopSchema>;

export const timelineSchema = z.object({
  ok: z.literal(true),
  format: z.literal(1),
  loops: z.array(timelineLoopSchema),
  version_spend_by_day: z.array(z.object({ day: z.string().regex(/^\d{4}-\d{2}-\d{2}$/), usd: z.number() })),
  run_spend: z.array(z.object({ repo, run_id: runId, usd, at })),
  /** 5.2 D2's transfer view: not drawn here */
  transfer: z.array(z.unknown()).optional(),
});
export type Timeline = z.infer<typeof timelineSchema>;

export function fetchTimeline(privacy: PrivacyLevel): Promise<Timeline> {
  return signedRequest("POST", TIMELINE_PATH, timelineSchema, { body: { privacy }, timeoutMs: SLOW_MS });
}

export function useTimeline(privacy: PrivacyLevel, intervalMs: number | false = TIMELINE_INTERVAL_MS) {
  return useQuery({
    queryKey: [TIMELINE_KEY, privacy],
    queryFn: () => fetchTimeline(privacy),
    refetchInterval: intervalMs,
  });
}
