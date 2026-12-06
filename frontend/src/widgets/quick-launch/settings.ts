import { z } from "zod";
import type { Job } from "@/agents/jobs";
import { jobTitle } from "@/agents/jobs/model";
import type { FieldSpec, SelectOption } from "../types";

/*
 * C8: the quick launch pad's per-card settings: up to six buttons, each one saved job (by its id) or none. They live in
 * the layout's card (`items[].settings`), never in a backend setting. The generic settings dialog draws six selects; their
 * options are the saved jobs the pad last read (the jobs come from the launcher at run time, so a fixed list can't name
 * them): `options` is a getter over `offeredJobs`, which the pad's body keeps up to date.
 */

/** The most buttons a pad holds (plan §9, brief C8 item 1). */
export const MAX_BUTTONS = 6;

/** A job id as the launcher serves it (src/agents/jobs/api.ts JOB_ID_RX), or "" for an empty button. */
const SLOT_RX = /^(|[a-z0-9][a-z0-9-]{0,39})$/;

export const SLOT_KEYS = ["job1", "job2", "job3", "job4", "job5", "job6"] as const;

const slot = z.string().regex(SLOT_RX).default("");

export const quickLaunchSettingsSchema = z
  .object({ job1: slot, job2: slot, job3: slot, job4: slot, job5: slot, job6: slot })
  .default({ job1: "", job2: "", job3: "", job4: "", job5: "", job6: "" });

export type QuickLaunchSettings = z.infer<typeof quickLaunchSettingsSchema>;

export const NONE_LABEL = "None";

let offered: readonly SelectOption[] = [];

/** The pad's body calls this with the saved jobs it read, so the settings dialog offers them. */
export function setOfferedJobs(jobs: readonly Job[]): void {
  offered = jobs.map((job) => ({ value: job.id, label: jobTitle(job) }));
}

/** Tests: forget the jobs read so far. */
export function resetOfferedJobs(): void {
  offered = [];
}

/** "None", then each saved job the pad last read (only "None" before it has read any). */
export function jobOptions(): SelectOption[] {
  return [{ value: "", label: NONE_LABEL }, ...offered];
}

function slotField(n: number): FieldSpec {
  return {
    kind: "select",
    key: `job${String(n)}`,
    label: `Button ${String(n)}`,
    get options() {
      return jobOptions();
    },
  };
}

export const quickLaunchFields: readonly FieldSpec[] = SLOT_KEYS.map((_, index) => slotField(index + 1));

/** The picked job ids in button order: empty buttons left out, a job picked twice kept once. */
export function pickedJobs(settings: Record<string, unknown> | null): string[] {
  if (settings === null) return [];
  const ids: string[] = [];
  for (const key of SLOT_KEYS) {
    const value = settings[key];
    if (typeof value === "string" && value !== "" && SLOT_RX.test(value) && !ids.includes(value))
      ids.push(value);
  }
  return ids.slice(0, MAX_BUTTONS);
}
