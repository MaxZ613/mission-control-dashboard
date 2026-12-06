import path from "node:path";

/**
 * Where a spec saves its review screenshots for a step (`fe1-ws`, `stage-1`, ...).
 *
 * By default: `frontend/test-results/shots/<step>/`, which is untracked and rewritten by every run, so a full e2e run
 * never touches the tracked pictures of finished steps under `docs/briefs/`. Only with `SHOTS_TO_DOCS=1` does it write to
 * `docs/briefs/<step>-shots/`: use that for the shots of the step you are working on.
 */
export function shotsDir(step: string): string {
  if (process.env.SHOTS_TO_DOCS === "1") return path.join("..", "docs", "briefs", `${step}-shots`);
  return path.join("test-results", "shots", step);
}
