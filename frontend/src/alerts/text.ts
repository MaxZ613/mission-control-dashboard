import type { AlertKind } from "@/api/agents";
import type { PrivacyLevel } from "@/widgets/privacy";

/*
 * A4: the only words a toast can carry. Fixed text, plus at most the project as the server named it, and that only at
 * privacy off. Never a title, a tool, a command, a path or a prompt: an alert has none of those to give (it is an id, a
 * kind, a time and the masked project), and this module takes nothing else.
 */

export const TOAST_BODY = "Mission Control · Agents";
export const TEST_TITLE = "Mission Control";
export const TEST_BODY = "Test notification: agent alerts will look like this.";

const PHRASES: Record<AlertKind, string> = {
  approval: "needs approval",
  input: "needs input",
  failed: "failed",
  finished: "finished", // B4: "Orion finished" / "An agent finished"
  stuck: "may be stuck", // B4: "Orion may be stuck" / "An agent may be stuck"
  cost: "is spending fast", // B7: a launched run's cost rate is above the Settings → Launch & approvals threshold
};

/** A project as the server serves it: a user label (A3b's alphabet) or "#" + 6 hex. Anything else is no name. */
const PROJECT_RX = /^(?:#[0-9a-f]{6}|[A-Za-z0-9 _.-]{1,40})$/;

/** The name a toast may show: the project at privacy off only, and only if it has the shape of a label. */
export function toastName(project: string | null, privacy: PrivacyLevel): string | null {
  if (privacy !== "off" || project === null) return null;
  const trimmed = project.trim();
  return trimmed !== "" && PROJECT_RX.test(trimmed) ? trimmed : null;
}

/** "Orion needs approval" at privacy off; "An agent needs approval" at semi and full, or with no usable name. */
export function alertText(kind: AlertKind, project: string | null, privacy: PrivacyLevel): string {
  const name = toastName(project, privacy);
  return `${name ?? "An agent"} ${PHRASES[kind]}`;
}

/** Several alerts in one toast (a group, or the start-up summary): counts, never a name. B4 defaults (user,
 * 2026-11-18): a finished run does not need the user (the badge leaves it out), so it is counted apart:
 * "3 agents need you", "3 agents need you, 2 finished", "2 agents finished". */
export function groupText(kinds: readonly AlertKind[]): string {
  const done = kinds.filter((kind) => kind === "finished").length;
  const need = kinds.length - done;
  const finished = done === 1 ? "An agent finished" : `${String(done)} agents finished`;
  if (need === 0) return finished;
  const needs = need === 1 ? "An agent needs you" : `${String(need)} agents need you`;
  return done === 0 ? needs : `${needs}, ${String(done)} finished`;
}
