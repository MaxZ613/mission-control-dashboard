import { BRIEF_STATES, STAGE_STATES, type StageProject, type StageStrip } from "@/api/schemas";
import { Private, isMasked, maskName, usePrivacy, type PrivacyLevel } from "../privacy";
import type { WidgetProps } from "../types";
import { ProjectSetupPrompt } from "./CopySetupPrompt";
import { progressMissing } from "./setupMissing";
import styles from "./Stages.module.css";

/** The chip's colour per state: accent building, amber reviewing (and a built step waiting for review), green done
 * (and reviewed), red blocked, muted planned and any other value. */
export type StateTone = "accent" | "amber" | "green" | "red" | "muted";

const TONES: Readonly<Record<string, StateTone>> = {
  building: "accent",
  reviewing: "amber",
  built: "amber",
  done: "green",
  reviewed: "green",
  blocked: "red",
  planned: "muted",
};

export function stateTone(state: string): StateTone {
  return Object.hasOwn(TONES, state) ? (TONES[state] ?? "muted") : "muted";
}

/** "brief written, report written, review not yet": the strip's accessible name. */
export function stripLabel(strip: StageStrip): string {
  const part = (name: string, done: boolean) => `${name} ${done ? "written" : "not yet"}`;
  return [part("brief", strip.brief), part("report", strip.report), part("review", strip.review)].join(", ");
}

/* The file's values are free text. Only what looks like a stage number, a known state or a date is shown at every
 * privacy level; anything else is the planner's own words and is masked from semi up like the step (review R3). */
const STAGE_NUMBER = /^[0-9][0-9.]{0,9}[a-z]?$/i; // (R-G4) one trailing letter: "2a"
/* (R-G4) a kind word and a number, as written ("Stage 2", "phase 3", "Sprint 4", "Step 7"): plain, the number mono. Any
 * other words make it the planner's own text again ("Step 7 — README" stays masked). */
const KIND_NUMBER = /^(stage|step|phase|milestone|sprint)(\s*)(\d[\d.]*[a-z]?)$/i;
const DATE = /^\d{4}-\d{2}-\d{2}$/;
const KNOWN_STATES: readonly string[] = [...STAGE_STATES, ...BRIEF_STATES];

/** Shown as is when it matches `plain`, else as `names` data. */
function Shown({ text, plain }: { text: string; plain: (text: string) => boolean }) {
  return plain(text) ? <>{text}</> : <Private level="names">{text}</Private>;
}

const isStageNumber = (text: string) => STAGE_NUMBER.test(text);
const isKnownState = (text: string) => KNOWN_STATES.includes(text);
const isDate = (text: string) => DATE.test(text);

/**
 * One piece of the stage line. `plain` parts (the fixed words, number-shaped values and a kind word with a number) show at
 * every privacy level; the others are the planner's own words, `names` data. `mono` marks a number (every number is mono);
 * `sub` marks the sub-stage's parts, after the " · " (R-G6).
 */
export interface StagePart {
  text: string;
  plain: boolean;
  mono: boolean;
  sub: boolean;
}

const SEPARATOR = " · ";
const fixed = (text: string, sub = false): StagePart => ({ text, plain: true, mono: false, sub });
/** A stage or sub-stage value as its parts: a number, a kind word and its number, or words. */
function value(text: string, sub: boolean): StagePart[] {
  if (isStageNumber(text)) return [{ text, plain: true, mono: true, sub }];
  const kind = KIND_NUMBER.exec(text);
  if (kind !== null) {
    const [, word = "", space = "", number = ""] = kind;
    return [fixed(word + space, sub), { text: number, plain: true, mono: true, sub }];
  }
  return [{ text, plain: false, mono: false, sub }];
}
/** Trimmed, with format characters (zero-width spaces, joiners, marks) removed (R-G5); blank counts as not given. */
const given = (text: string | null): string | null => {
  const trimmed = (text ?? "").replace(/\p{Cf}/gu, "").trim();
  return trimmed === "" ? null : trimmed;
};

/**
 * The stage line as parts (wi-g): "Stage 5 · 5.1", "Stage 5 · held-out results in", "Sub-stage 5.1", or "Stage —" when the
 * project names neither. The "Stage " (or "Sub-stage ") prefix goes only in front of a bare number: any other value is
 * shown as written, never "Stage Step 7".
 */
export function stageLabel(stage: string | null, subStage: string | null): StagePart[] {
  const [main, sub] = [given(stage), given(subStage)];
  if (main === null && sub === null) return [fixed("Stage —")];
  const lead = main ?? sub ?? "";
  const leadIsSub = main === null;
  const parts: StagePart[] = [];
  if (isStageNumber(lead)) parts.push(fixed(leadIsSub ? "Sub-stage " : "Stage ", leadIsSub));
  parts.push(...value(lead, leadIsSub));
  if (main !== null && sub !== null) parts.push(fixed(SEPARATOR), ...value(sub, true));
  return parts;
}

/** The whole line as one string for a tooltip: word parts masked at this level, or null when nothing would be readable. */
function tooltip(parts: readonly StagePart[], privacy: PrivacyLevel): string | null {
  if (!isMasked("names", privacy)) return parts.map((part) => part.text).join("");
  if (parts.every((part) => !part.plain || part.text === SEPARATOR)) return null;
  return parts.map((part) => (part.plain ? part.text : maskName(part.text, privacy))).join("");
}

function StageLine({ stage, subStage }: { stage: string | null; subStage: string | null }) {
  const privacy = usePrivacy();
  const parts = stageLabel(stage, subStage);
  const title = tooltip(parts, privacy);
  // the sub-stage is a weight lighter (review R5), so a stage and a sub-stage in words read as two parts; a word part's
  // redaction bar is capped through `.words` (R-G6)
  const classOf = (part: StagePart) =>
    [part.mono ? "mono" : "", part.sub ? styles["sub"] : "", part.plain ? "" : styles["words"]]
      .filter(Boolean)
      .join(" ") || undefined;
  return (
    <p className={styles["stage"]} {...(title === null ? {} : { title })}>
      {parts.map((part, i) => (
        <span key={i} className={classOf(part)}>
          {part.plain ? part.text : <Private level="names">{part.text}</Private>}
        </span>
      ))}
    </p>
  );
}
/** The step, clamped to two lines; its full text in the tooltip, at privacy off only (from semi up it is masked). */
function StepText({ step }: { step: string }) {
  const privacy = usePrivacy();
  return (
    <span className={styles["step"]} {...(isMasked("names", privacy) ? {} : { title: step })}>
      <Private level="names">{step}</Private>
    </span>
  );
}

/** Why the projects list is empty, as fixed sentences (they name nothing private, so they show at every level). */
const REASONS: Readonly<Record<string, string>> = {
  "agents off": "The agents are off here, so there is no projects list.",
  "no launch repos": "No launch repos yet: add one on the Agents page.",
  unreadable: "The launch repos could not be read.",
  unapproved: "The launch repos are waiting for your approval.",
  unverified: "The collector could not confirm the launch repos.",
};

function Strip({ strip }: { strip: StageStrip }) {
  const dots: readonly [string, boolean][] = [
    ["brief", strip.brief],
    ["report", strip.report],
    ["review", strip.review],
  ];
  return (
    <span role="img" aria-label={stripLabel(strip)} className={styles["strip"]}>
      {dots.map(([name, done]) => (
        <span key={name} className={styles["dotItem"]} aria-hidden="true">
          <span className={styles["dot"]} data-done={done} />
          {name}
        </span>
      ))}
    </span>
  );
}

type BrokenError = Exclude<NonNullable<StageProject["error"]>, "no docs">;

/** wi-j1: each broken case's plain sentence (fixed words: they name nothing private, so they show at every level), and
 * a short hint of the fix where one helps. Only a true "not set up" gets "Not set up" and the setup prompt. */
export const BROKEN: Readonly<Record<BrokenError, { text: string; hint?: string }>> = {
  unreadable: { text: "This project's docs could not be read." },
  "no project": { text: "Project folder not found." },
  "docs refused": { text: "docs is not a plain folder." },
  "no block": { text: "progress.md has no progress block.", hint: "Add a progress block to it." },
  "progress refused": { text: "progress.md is not a plain file." },
};

/** wi-j1: what is wrong with progress.md when the briefs stand in for it (null when nothing is). */
export function fileNote(progressFile: StageProject["progress_file"]): string | null {
  if (progressFile === "no block") return "progress.md has no progress block: add one.";
  if (progressFile === "refused") return "progress.md is not a plain file.";
  return null;
}

/** "Not set up": no docs at all, or a docs folder with neither progress.md nor a brief (wi-f; wi-j1 narrowed it; wi-k
 * moved it to `setupMissing.ts`, where the Build and test health card reads it too). */
const isUnset = progressMissing;

/** The broken case's words, or null when the entry is not broken (it has a source, or it is not set up). */
function brokenOf(project: StageProject): { text: string; hint?: string } | null {
  if (project.source !== "none" || project.error === null || project.error === "no docs") return null;
  return BROKEN[project.error];
}

function ProjectEntry({ project }: { project: StageProject }) {
  const broken = brokenOf(project);
  const note = fileNote(project.progress_file);
  return (
    <li className={styles["project"]}>
      <h3 className={styles["name"]}>
        <Private level="names">{project.name}</Private>
      </h3>
      {broken !== null ? (
        <>
          <p className={styles["empty"]}>{broken.text}</p>
          {broken.hint !== undefined && <p className={styles["fileNote"]}>{broken.hint}</p>}
        </>
      ) : isUnset(project) ? (
        <>
          <p className={styles["unset"]}>Not set up</p>
          <p className={styles["empty"]}>No progress file or briefs found.</p>
          <ProjectSetupPrompt own="progress" projectId={project.id} />
        </>
      ) : (
        <>
          <StageLine stage={project.stage} subStage={project.sub_stage} />
          <p className={styles["stepLine"]}>
            {project.step !== null && <StepText step={project.step} />}
            {project.state !== null && (
              <span className={styles["state"]} data-tone={stateTone(project.state)}>
                <Shown text={project.state} plain={isKnownState} />
              </span>
            )}
          </p>
          <p className={styles["meta"]}>
            {project.strip !== null && <Strip strip={project.strip} />}
            {project.source === "briefs" && <span>from the briefs</span>}
            {project.truncated && <span>some briefs not read (over 2000 files)</span>}
            {project.updated !== null && (
              <span>
                updated{" "}
                <span className="mono">
                  <Shown text={project.updated} plain={isDate} />
                </span>
              </span>
            )}
          </p>
          {project.source === "briefs" && note !== null && <p className={styles["fileNote"]}>{note}</p>}
        </>
      )}
    </li>
  );
}

/** The Stage progress body: per project, its stage, step and state, the brief/report/review strip and the date. */
export function StagesBody({ source }: WidgetProps<"stage-progress">) {
  const { projects, reason } = source.data;
  if (projects.length === 0) {
    const sentence = reason === null ? undefined : REASONS[reason];
    return <p className={styles["empty"]}>{sentence ?? "No projects to show."}</p>;
  }
  return (
    <ul className={styles["list"]} aria-label="Projects">
      {projects.map((project) => (
        <ProjectEntry key={project.id} project={project} />
      ))}
    </ul>
  );
}
