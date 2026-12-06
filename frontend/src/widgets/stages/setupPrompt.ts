/**
 * The paste-ready prompt that sets a repo up for the dashboard, built from section 3 of `docs/dashboard-conventions.md`:
 * its four ```text blocks (the opening, the stage progress part, the test runs part, the closing), embedded at build
 * time so nothing is read or fetched at runtime (brief wi-f). It names no repo and no project, so it is the same at
 * every privacy level; the path in it is the conventions doc's own in this checkout (`CONVENTIONS_DOC`, set at build
 * time), not one account's folder.
 *
 * Brief wi-j1 (R-F3): it asks only for what the repo is missing, never for a file that is there. Brief wi-k: each card
 * also reads the other card's source, so when the other source confirms the same project is missing its file too, the
 * card's button asks for "both" (one paste); otherwise its own file only (`ProjectSetupPrompt`, `setupMissing.ts`).
 *
 * `setupPrompt.test.ts` compares the blocks with the doc: when the doc's blocks change, copy the new ones here.
 */
export const CONVENTIONS_DOC: string = __MC_CONVENTIONS_DOC__;

export const PROMPT_OPENING = [
  "Set this repo up for my Mission Control dashboard, following",
  `${CONVENTIONS_DOC} (read it first; don't edit it).`,
  "Add only what is asked below, and leave alone any of it that is already there.",
].join("\n");

export const PROMPT_PROGRESS = [
  "Stage progress: add docs/progress.md (section 1), filled in from where this project stands, and add to this repo's",
  'CLAUDE.md: "When a step starts, moves to review, finishes or is blocked, update the block in docs/progress.md."',
].join("\n");

export const PROMPT_RECORD = [
  "Test runs: add the pytest test-run record (section 2), with .mc/ in .gitignore and one test for the recorder. If this",
  "repo has no pytest suite, say so and skip this part. Give me one pytest run's counts.",
].join("\n");

export const PROMPT_CLOSING = [
  "Work on a new branch, don't add dependencies or change anything else, and don't touch uncommitted work. Tell me what",
  "you added and the branch.",
].join("\n");

/** Which file the repo is missing: `docs/progress.md`, the test-run record, or both. */
export type SetupMissing = "progress" | "record" | "both";

/** The prompt for what is missing: the opening, the part(s) in the doc's order, then the closing, a line break apart. */
export function setupPrompt(missing: SetupMissing): string {
  const parts = [PROMPT_OPENING];
  if (missing !== "record") parts.push(PROMPT_PROGRESS);
  if (missing !== "progress") parts.push(PROMPT_RECORD);
  parts.push(PROMPT_CLOSING);
  return parts.join("\n");
}
